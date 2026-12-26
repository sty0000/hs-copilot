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
from .prompt import PromptBudgetExceeded, gate3_json_schema, render_gate3_prompt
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


def candidate_coverage(
    state: GameState, route: Route, risk: SolverAnchor | RiskAnchors | None,
    tier3_card_ids: frozenset[str], compiled_card_ids: frozenset[str],
) -> CardCoverage:
    """Bound all gates, prompts and the public summary by the same evidence."""
    evidence = {c.coverage for c in [*state.hand, *state.board, *state.opponent_board]}
    evidence.add(route.coverage)
    if CardCoverage.OPAQUE in evidence:
        return CardCoverage.OPAQUE
    legacy = route.coverage is None and route.damage_basis == "unknown" and route.simulated_damage is None
    if (state.secrets or CardCoverage.PARTIAL_PROXY in evidence
            or (not legacy and route.damage_basis != "exact")
            or (risk is not None and risk.has_uncompiled_tier3_cards)
            or any(a.card_id in tier3_card_ids and a.card_id not in compiled_card_ids for a in route.actions)):
        return CardCoverage.PARTIAL_PROXY
    return CardCoverage.EXACT


MAX_GATE3_RESPONSE_CHARS = 4096


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate response field")
    return result


async def gate_and_rerank(
    state: GameState,
    routes: list[Route],
    router: Any,
    endpoint: str,
    *,
    risk_by_line: Mapping[int, SolverAnchor | RiskAnchors] | None = None,
    risk_anchor_source: str = "solver",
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
    if type(top_k) is not int or not 3 <= top_k <= 5 or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("top_k must be in [3, 5] and timeout must be positive")

    def uncompiled(route: Route) -> bool:
        return any(
            action.card_id in tier3_card_ids
            and action.card_id not in compiled_card_ids
            for action in route.actions
        )

    def anchor(index: int, route: Route) -> tuple[RiskAnchors | SolverAnchor, str]:
        if risk_by_line is not None and index in risk_by_line:
            return risk_by_line[index], risk_anchor_source
        return (
            default_risk_evaluator(
                route,
                has_uncompiled_tier3_cards=uncompiled(route),
            ),
            "route_score_fallback",
        )

    def checked_line(index: int, risk: SolverAnchor | RiskAnchors, route: Route | None) -> CandidateLine:
        if not isinstance(risk.has_uncompiled_tier3_cards, bool):
            raise ValueError("has_uncompiled_tier3_cards must be a boolean")
        return CandidateLine(
            line_id=index,
            label=route.display_label() if route else "unused anchor",
            actions=tuple(action.description for action in route.actions) if route else (),
            j_risk=risk.j_risk,
            cvar=risk.cvar,
            mean_value=risk.mean_value,
            die_next_turn_probability=risk.die_next_turn_probability,
            lethal_probability=risk.lethal_probability,
            card_coverage=candidate_coverage(state, route, risk, tier3_card_ids, compiled_card_ids)
            if route else CardCoverage.OPAQUE,
        )

    anchored = [
        (index, route, *anchor(index, route))
        for index, route in enumerate(routes[:top_k])
    ]
    # A caller may precompute more anchors than the planner returns. Validate
    # the surplus too, without adding those lines to the selectable candidates.
    for index, risk in (risk_by_line or {}).items():
        if type(index) is not int or not 0 <= index < len(anchored):
            checked_line(index, risk, None)
    candidate_lines = [checked_line(index, risk, route) for index, route, risk, _ in anchored]
    lethal = solve_lethal(state)
    # An action description can omit its target. Compare complete ordered
    # Action values, never a route label, an estimated probability or a prefix.
    chosen = None
    if lethal.feasible and lethal.actions:
        chosen = next((
            index for solution in lethal.all_solutions
            for index, route in enumerate(routes[:top_k])
            if solution and route.actions == solution and candidate_lines[index].card_coverage is CardCoverage.EXACT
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
            "risk_anchor_source": anchored[chosen][3],
            "token_usage": None,
        }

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
    best_index, _, _, best_source = by_risk[0]
    alerts = threat_matrix.alerts() if threat_matrix else ()

    all_exact = all(line.card_coverage is CardCoverage.EXACT for line in candidate_lines)
    if len(by_risk) == 1 and all_exact:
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
        all_exact and len(by_risk) > 1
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

    candidates = []
    for line, (_, route, _, source) in zip(candidate_lines, anchored, strict=True):
        candidate = line.to_dict()
        candidate.update(route.metrics(line.card_coverage))
        candidate["card_coverage"] = line.card_coverage.value
        candidate["unknown_card_ids"] = [
            action.card_id
            for action in route.actions
            if action.card_id and line.card_coverage is not CardCoverage.EXACT
        ]
        candidate["solver_anchors"]["risk_anchor_source"] = source
        candidates.append(candidate)

    def fallback(reason: str) -> dict[str, Any]:
        return {
            "chosen_line_id": best_index,
            "choice_id": best_index,
            "reason": "Gate3 fallback: engine Top-1 retained",
            "play_around": False,
            "gate": "fallback",
            "gate_reason": "gate3_failed",
            "fallback_reason": reason,
            "llm_used": False,
            "risk_anchor_source": best_source,
            "threat_alerts": list(alerts),
            "threat_penalty": penalties[best_index],
            "token_usage": None,
        }

    hints = kb_context() if callable(kb_context) else kb_context
    try:
        prompt = render_gate3_prompt(
            candidates,
            unknown_card_texts=unknown_card_texts,
            scene_summary=scene_summary,
            threat_alerts=alerts,
            kb_context=hints,
        )
    except PromptBudgetExceeded:
        return fallback("prompt_too_long")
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
        return fallback("timeout")
    except RuntimeError as exc:
        reason = "budget_exceeded" if str(exc) == "budget_exceeded" else "router_error"
        return fallback(reason)
    except Exception:
        return fallback("router_error")

    if not isinstance(response, dict):
        return fallback("router_error")
    status_code = response.get("status_code", 200)
    if isinstance(status_code, bool) or not isinstance(status_code, int) or not 200 <= status_code < 300:
        return fallback("router_error")
    if response.get("finish_reason") == "length":
        return fallback("truncated")
    if response.get("finish_reason") != "stop":
        return fallback("unfinished")
    text = response.get("text")
    if isinstance(text, str) and len(text) > MAX_GATE3_RESPONSE_CHARS:
        return fallback("response_too_long")
    if not isinstance(text, str) or not text.strip():
        return fallback("invalid_schema")
    try:
        parsed = json.loads(text, object_pairs_hook=_unique_fields)
        # Reject escaped lone surrogates before returning strings to FastAPI.
        if isinstance(parsed, dict) and isinstance(parsed.get("reason"), str):
            parsed["reason"].encode("utf-8")
    except (ValueError, RecursionError):
        return fallback("invalid_schema")
    if not isinstance(parsed, dict) or set(parsed) != {"choice_id", "play_around", "reason"}:
        return fallback("invalid_schema")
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
        return fallback("invalid_schema")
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
