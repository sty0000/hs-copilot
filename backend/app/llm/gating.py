from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Mapping

from app.core.contracts import CandidateLine, CardCoverage
from app.game import GameState, Route, plan_routes, solve_lethal
from app.game.bayesian_threats import ThreatMatrix
from .prompt import gate3_json_schema, render_gate3_prompt
from .ranking import RiskAnchors, default_risk_evaluator
from .router import LLMRequest


KBContext = Sequence[str] | Callable[[], Sequence[str]]


@dataclass(frozen=True, slots=True)
class SolverAnchor:
    j_risk: float
    cvar: float
    mean_value: float
    die_next_turn_probability: float
    lethal_probability: float
    has_uncompiled_tier3_cards: bool


def _fallback(
    line_id: int,
    route: Route,
    *,
    anchor_source: str,
    reason: str,
) -> dict[str, Any]:
    return {
        "chosen_line_id": line_id,
        "choice_id": line_id,
        "reason": "Gate3 fallback: engine Top-1 retained",
        "play_around": False,
        "gate": "fallback",
        "gate_reason": "gate3_failed",
        "fallback_reason": reason,
        "llm_used": False,
        "risk_anchor_source": anchor_source,
        "token_usage": None,
    }


async def gate_and_rerank(
    state: GameState,
    routes: list[Route],
    router: Any,
    endpoint: str,
    *,
    risk_by_line: Mapping[int, SolverAnchor | RiskAnchors] | None = None,
    compiled_card_ids: frozenset[str] = frozenset(),
    tier3_card_ids: frozenset[str] = frozenset(),
    delta_close: float = 0.25,
    top_k: int = 3,
    timeout: float = 5.5,
    kb_context: KBContext = (),
    unknown_card_texts: Mapping[str, str] | None = None,
    scene_summary: Mapping[str, Any] | None = None,
    threat_matrix: ThreatMatrix | None = None,
    threat_weights_by_line: Mapping[int, Mapping[str, float]] | None = None,
) -> dict[str, Any]:
    """Apply the solver-anchored three-gate contract to verified engine routes."""
    if not routes:
        raise ValueError("routes must contain at least one engine route")
    if not math.isfinite(delta_close) or delta_close < 0:
        raise ValueError("delta_close must be a finite non-negative value")
    if not 3 <= top_k <= 5 or timeout <= 0:
        raise ValueError("top_k must be in [3, 5] and timeout must be positive")

    def uncompiled(route: Route) -> bool:
        return any(
            action.card_id in tier3_card_ids
            and action.card_id not in compiled_card_ids
            for action in route.actions
        )

    def anchor(index: int, route: Route) -> tuple[RiskAnchors | SolverAnchor, str]:
        if risk_by_line is not None and index in risk_by_line:
            return risk_by_line[index], "solver"
        return (
            default_risk_evaluator(
                route,
                has_uncompiled_tier3_cards=uncompiled(route),
            ),
            "route_score_fallback",
        )

    engine_top_index = 0
    engine_top = routes[engine_top_index]
    lethal = solve_lethal(state)
    # An action description can omit its target. Compare complete ordered
    # Action values, never a route label, an estimated probability or a prefix.
    chosen = None
    if lethal.feasible and lethal.actions:
        chosen = next((
            index for solution in lethal.all_solutions
            for index, route in enumerate(routes[:top_k])
            if solution and route.actions == solution and not uncompiled(route)
            and not anchor(index, route)[0].has_uncompiled_tier3_cards
        ), None)
    if chosen is not None:
        return {
            "chosen_line_id": chosen,
            "reason": "Gate1: solver found feasible lethal",
            "lethal_actions": [action.description for action in routes[chosen].actions],
            "gate": "gate1",
            "gate_reason": "verified_lethal",
            "fallback_reason": None,
            "llm_used": False,
            "risk_anchor_source": anchor(chosen, routes[chosen])[1],
            "token_usage": None,
        }

    anchored = [
        (index, route, *anchor(index, route))
        for index, route in enumerate(routes[:top_k])
    ]
    if any(not math.isfinite(float(risk.j_risk)) for _, _, risk, _ in anchored):
        raise ValueError("all solver anchors must have finite j_risk")
    by_risk = sorted(anchored, key=lambda item: (-float(item[2].j_risk), item[0]))
    best_index, best_route, _, best_source = by_risk[0]
    candidate_ids = {line_id for line_id, _, _, _ in anchored}
    if threat_weights_by_line is not None and set(threat_weights_by_line) - candidate_ids:
        raise ValueError("threat_weights_by_line may only name current candidates")
    penalties = {
        line_id: threat_matrix.penalty(threat_weights_by_line.get(line_id, {})) if threat_matrix and threat_weights_by_line else 0.0
        for line_id in candidate_ids
    }
    gate2_scores = {
        line_id: float(risk.j_risk) - penalties[line_id]
        for line_id, _, risk, _ in anchored
    }
    by_risk = sorted(anchored, key=lambda item: (-gate2_scores[item[0]], item[0]))
    best_index, best_route, _, best_source = by_risk[0]
    alerts = threat_matrix.alerts() if threat_matrix else ()

    state_coverage = min(
        (card.coverage for card in [*state.hand, *state.board, *state.opponent_board]),
        key=lambda coverage: {CardCoverage.OPAQUE: 0, CardCoverage.PARTIAL_PROXY: 1, CardCoverage.EXACT: 2}[coverage],
        default=CardCoverage.EXACT,
    )
    no_uncompiled = state_coverage is CardCoverage.EXACT and not state.secrets and not any(
        risk.has_uncompiled_tier3_cards or uncompiled(route)
        for _, route, risk, _ in anchored
    )
    if len(by_risk) == 1 and no_uncompiled:
        return {
            "chosen_line_id": best_index,
            "reason": "Gate2: single engine candidate",
            "gate": "gate2",
            "gate_reason": "single_candidate",
            "fallback_reason": None,
            "llm_used": False,
            "risk_anchor_source": best_source,
            "threat_alerts": list(alerts),
            "threat_penalty": penalties[best_index],
            "token_usage": None,
        }

    if (
        no_uncompiled and len(by_risk) > 1
        and gate2_scores[by_risk[0][0]] - gate2_scores[by_risk[1][0]] >= delta_close
    ):
        return {
            "chosen_line_id": best_index,
            "reason": "Gate2: risk gap is decisive",
            "gate": "gate2",
            "gate_reason": "decisive_risk_gap",
            "fallback_reason": None,
            "llm_used": False,
            "risk_anchor_source": best_source,
            "threat_alerts": list(alerts),
            "threat_penalty": penalties[best_index],
            "token_usage": None,
        }

    def candidate_coverage(route: Route, risk: RiskAnchors | SolverAnchor) -> CardCoverage:
        if state_coverage is CardCoverage.OPAQUE:
            return CardCoverage.OPAQUE
        if state.secrets or state_coverage is CardCoverage.PARTIAL_PROXY or bool(risk.has_uncompiled_tier3_cards) or uncompiled(route):
            return CardCoverage.PARTIAL_PROXY
        return CardCoverage.EXACT

    candidate_lines = [
        CandidateLine(
            line_id=line_id,
            label=route.label,
            actions=tuple(action.description for action in route.actions),
            j_risk=risk.j_risk,
            cvar=risk.cvar,
            mean_value=risk.mean_value,
            die_next_turn_probability=risk.die_next_turn_probability,
            lethal_probability=risk.lethal_probability,
            card_coverage=candidate_coverage(route, risk),
        )
        for line_id, route, risk, _ in anchored
    ]
    candidates = []
    for line, (line_id, route, risk, source) in zip(candidate_lines, anchored, strict=True):
        candidate = line.to_dict()
        candidate["card_coverage"] = line.card_coverage.value
        candidate["unknown_card_ids"] = [
            action.card_id
            for action in route.actions
            if action.card_id and line.card_coverage is not CardCoverage.EXACT
        ]
        candidate["solver_anchors"]["has_uncompiled_tier3_cards"] = (
            bool(risk.has_uncompiled_tier3_cards) or uncompiled(route)
        )
        candidate["solver_anchors"]["risk_anchor_source"] = source
        candidates.append(candidate)
    prompt = render_gate3_prompt(
        candidates,
        unknown_card_texts=unknown_card_texts,
        scene_summary=scene_summary,
        threat_alerts=alerts,
        kb_context=kb_context() if callable(kb_context) else kb_context,
    )
    try:
        response = await asyncio.wait_for(
            router.complete(
                LLMRequest(
                    prompt,
                    enable_thinking=False,
                    max_tokens=160,
                    timeout=timeout,
                    schema=gate3_json_schema([line_id for line_id, _, _, _ in anchored]),
                ),
                endpoint,
            ),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        return _fallback(best_index, best_route, anchor_source=best_source, reason="timeout")
    except RuntimeError as exc:
        reason = "budget_exceeded" if str(exc) == "budget_exceeded" else "router_error"
        return _fallback(best_index, best_route, anchor_source=best_source, reason=reason)
    except Exception:
        return _fallback(best_index, best_route, anchor_source=best_source, reason="router_error")

    if not isinstance(response, dict):
        return _fallback(best_index, best_route, anchor_source=best_source, reason="router_error")
    status_code = response.get("status_code", 200)
    if isinstance(status_code, bool) or not isinstance(status_code, int) or not 200 <= status_code < 300:
        return _fallback(best_index, best_route, anchor_source=best_source, reason="router_error")
    if response.get("finish_reason") == "length":
        return _fallback(best_index, best_route, anchor_source=best_source, reason="truncated")
    text = response.get("text")
    if not isinstance(text, str) or not text.strip():
        return _fallback(best_index, best_route, anchor_source=best_source, reason="invalid_schema")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return _fallback(best_index, best_route, anchor_source=best_source, reason="invalid_schema")
    if not isinstance(parsed, dict) or set(parsed) != {"choice_id", "play_around", "reason"}:
        return _fallback(best_index, best_route, anchor_source=best_source, reason="invalid_schema")
    chosen = parsed["choice_id"]
    candidate_ids = {line_id for line_id, _, _, _ in anchored}
    if (
        isinstance(chosen, bool)
        or not isinstance(chosen, int)
        or chosen not in candidate_ids
        or not isinstance(parsed["play_around"], bool)
        or not isinstance(parsed["reason"], str)
        or not parsed["reason"].strip()
    ):
        return _fallback(best_index, best_route, anchor_source=best_source, reason="invalid_schema")
    return {
        "chosen_line_id": chosen,
        "choice_id": chosen,
        "reason": parsed["reason"],
        "play_around": parsed["play_around"],
        "gate": "gate3",
        "gate_reason": "close_risk_or_uncompiled_tier3",
        "fallback_reason": None,
        "llm_used": True,
        "risk_anchor_source": next(
            source for line_id, _, _, source in anchored if line_id == chosen
        ),
        "threat_alerts": list(alerts),
        "threat_penalty": penalties[chosen],
        "token_usage": response.get("usage"),
    }


async def gated_analysis(
    state: GameState,
    router: Any,
    endpoint: str,
    *,
    strategy: str = "节奏",
    risk_by_line: Mapping[int, SolverAnchor | RiskAnchors] | None = None,
    compiled_card_ids: frozenset[str] = frozenset(),
    tier3_card_ids: frozenset[str] = frozenset(),
    delta_close: float = 0.25,
    top_k: int = 3,
    timeout: float = 5.5,
    kb_context: KBContext = (),
    unknown_card_texts: Mapping[str, str] | None = None,
    scene_summary: Mapping[str, Any] | None = None,
    threat_matrix: ThreatMatrix | None = None,
    threat_weights_by_line: Mapping[int, Mapping[str, float]] | None = None,
) -> dict[str, Any]:
    """Generate up to Top-K engine routes, then apply the gate contract."""
    if not 3 <= top_k <= 5:
        raise ValueError("top_k must be in [3, 5]")
    return await gate_and_rerank(
        state,
        plan_routes(state, strategy, max_routes=top_k),
        router,
        endpoint,
        risk_by_line=risk_by_line,
        compiled_card_ids=compiled_card_ids,
        tier3_card_ids=tier3_card_ids,
        delta_close=delta_close,
        top_k=top_k,
        timeout=timeout,
        kb_context=kb_context,
        unknown_card_texts=unknown_card_texts,
        scene_summary=scene_summary,
        threat_matrix=threat_matrix,
        threat_weights_by_line=threat_weights_by_line,
    )
