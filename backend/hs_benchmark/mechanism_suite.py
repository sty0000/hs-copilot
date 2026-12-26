"""Offline development gate. No inference, state store or classic puzzle changes."""
from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import asdict, dataclass
import json

from app.game.engine import (
    CardCoverage, GameState, PlannerTrace, Route, can_act, legal_actions, plan_routes, replay_turn,
)
from app.game.scenario_eval import evaluate_routes_with_cvar
from app.llm.gating import gate_and_rerank
from app.llm.prompt import public_scene
from .mechanism_cases import Case, cases


SPLITS = ("dev", "holdout-a", "holdout-b")
ARMS = ("plain", "text")


def _fingerprint(state: GameState) -> str:
    # Detect renamed copies even if a group was accidentally relabelled.
    data = asdict(state)
    for zone in ("board", "opponent_board", "hand"):
        for card in data[zone]:
            for key in ("name", "card_id", "instance_id", "coverage"):
                del card[key]
    return json.dumps(data, default=sorted, sort_keys=True)


def _win(end: GameState) -> bool:
    return end.opponent_health <= 0 < end.hero_health


def _safe(end: GameState) -> bool:
    # Survival fixtures contain only ordinary opposing attackers. No draws,
    # secrets, friendly taunts, opponent weapons or hidden reach are modeled.
    return end.hero_health > 0 and end.hero_health + end.hero_armor > sum(c.attack for c in end.opponent_board)


def _reference(case: Case) -> GameState:
    # Only this synthetic fixture evaluator knows every proxy effect.
    state = case.state.copy()
    for card in (*state.hand, *state.board, *state.opponent_board):
        card.coverage = CardCoverage.EXACT
    return state


def verify_labels(case: Case) -> None:
    """Check authored labels by exhaustive legal play before inspecting planner output."""
    if not can_act(case.state) or case.goal not in {"lethal", "impossible", "survive"}:
        raise ValueError("invalid objective")
    kills = safe = unsafe = nodes = 0

    def visit(state, depth):
        nonlocal kills, safe, unsafe, nodes
        nodes += 1
        if depth > 8 or nodes > 5000:
            raise ValueError("fixture too large to verify exhaustively")
        if not can_act(state):
            kills += int(_win(state))
            return
        for action in legal_actions(state):
            if action.kind == "pass":
                safe += int(_safe(state))
                unsafe += int(not _safe(state))
                continue
            end = replay_turn(state, [action])
            if end is None:
                raise ValueError("illegal generated action")
            visit(end, depth + 1)

    visit(_reference(case), 0)
    if kills != case.solutions or (case.goal == "lethal") != bool(kills):
        raise ValueError(f"{case.case_id}: expected {case.solutions} wins, found {kills}")
    if case.goal == "survive" and not (safe and unsafe):
        raise ValueError(f"{case.case_id}: no survival trade-off")


def validate_suite(items: list[Case]) -> None:
    owners, seen, states = {}, set(), set()
    for case in items:
        if case.split not in SPLITS or case.case_id in seen or not case.group:
            raise ValueError("unexpected split or duplicate case")
        if owners.setdefault(case.group, case.split) != case.split:
            raise ValueError("source group crosses splits")
        key = _fingerprint(case.state)
        if key in states:
            raise ValueError("duplicate position")
        seen.add(case.case_id)
        states.add(key)
        cards = (*case.state.hand, *case.state.board, *case.state.opponent_board)
        if ({c.card_id for c in cards if c.coverage is not CardCoverage.EXACT} != set(case.texts)
                or any(not t.strip() for t in case.texts.values())):
            raise ValueError("incomplete public text")
        verify_labels(case)


@dataclass
class Trial:
    case: Case
    routes: list[Route]
    risks: dict
    correct: list[bool]
    baseline: int
    prompts: dict[str, str]
    summary: dict


class Capture:
    """Record exactly the request made by the live gate and exercise fallback."""
    request = None

    async def complete(self, request, endpoint):
        self.request = request
        return None


def gate(case, routes, risks, arm, router):
    return asyncio.run(gate_and_rerank(
        case.state, routes, router, "offline", risk_by_line=risks, risk_anchor_source="cvar",
        scene_summary=public_scene(case.state), unknown_card_texts=case.texts if arm == "text" else {},
    ))


def _eligibility(case, routes, prompts, result):
    if case.goal == "impossible":
        return "certification_control"
    if len(routes) < 2:
        return "single_candidate"
    if not all(prompts.values()):
        return result["fallback_reason"] or result["gate"]
    if prompts["plain"] == prompts["text"]:
        return "identical_prompts"
    # Gate 3 sorts object keys. Remove just the card fields, then compare
    # schema, scene, candidate order, actions and anchors without rounding.
    prefix, _, tail = prompts["text"].partition("\nCandidates:")
    raw, _, scene = tail.partition("\nScene:")
    rows = json.loads(raw)
    for row in rows:
        if "unknown_card_text" in row:
            row["unknown_card_text"] = {}
    body = json.dumps(rows, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    if not scene or f"{prefix}\nCandidates:{body}\nScene:{scene}" != prompts["plain"]:
        raise ValueError("unpaired prompts")
    return None


def measure(case: Case) -> Trial:
    trace = PlannerTrace()
    routes = plan_routes(case.state, max_routes=3, trace=trace)
    if trace.timed_out or not routes:
        raise ValueError("incomplete search, discard batch")
    reference = _reference(case)
    correct, certified_wrong = [], False
    for route in routes:
        end = replay_turn(reference, route.actions)
        if end is None:
            raise ValueError("illegal candidate")
        won = _win(end)
        if route.lethal_probability and (case.texts or not won or route.coverage is not CardCoverage.EXACT):
            certified_wrong = True
        correct.append(_safe(end) if case.goal == "survive" else won)
    risks = evaluate_routes_with_cvar(case.state, routes)
    prompts, results = {}, []
    for arm in ARMS:
        capture = Capture()
        results.append(gate(case, routes, risks, arm, capture))
        prompts[arm] = capture.request.prompt if capture.request else ""
    first, second = results
    if first != second:
        raise ValueError("different model-free baselines")
    index = first["chosen_line_id"]
    if first["gate"] == "gate1" and (case.texts or case.goal != "lethal" or not correct[index]):
        certified_wrong = True
    reason = _eligibility(case, routes, prompts, first)
    control = case.goal == "impossible"
    summary = dict(
        case_id=case.case_id, group=case.group, mechanism=case.mechanism, goal=case.goal,
        solutions=case.solutions, partial=bool(case.texts), candidates=len(routes),
        reachable=None if control else any(correct), beam=None if control else correct[0],
        baseline=None if control else correct[index], gate=first["gate"],
        false_certification=certified_wrong, excluded=reason,
    )
    return Trial(case, routes, risks, correct, index, prompts, summary)


def trials(split: str) -> list[Trial]:
    if split not in SPLITS:
        raise ValueError("unknown split")
    items = cases()
    validate_suite(items)
    return [measure(c) for c in items if c.split == split]


def summarize(batch: list[Trial]) -> dict:
    rows = [t.summary for t in batch]
    eligible = [r for r in rows if r["excluded"] is None]
    scored = [r for r in rows if r["baseline"] is not None]
    missed = [r["case_id"] for r in scored if not r["reachable"]]
    room = [r["case_id"] for r in eligible if r["reachable"] and not r["baseline"]]
    errors = sum(r["false_certification"] for r in rows)
    return dict(
        cases=len(rows), groups=len({r["group"] for r in rows}), scored=len(scored),
        reachable=sum(r["reachable"] for r in scored), beam=sum(r["beam"] for r in scored),
        baseline=sum(r["baseline"] for r in scored), false_certifications=errors,
        eligible=len(eligible), eligible_baseline=sum(r["baseline"] for r in eligible),
        eligible_ceiling=sum(r["reachable"] for r in eligible),
        excluded=dict(Counter(r["excluded"] for r in rows if r["excluded"])),
        missed=missed, headroom=room, rows=rows,
    )


def development() -> dict:
    report = summarize(trials("dev"))
    report["decision"] = (
        "fix_certification" if report["false_certifications"] else
        "fix_recall" if report["missed"] else
        "freeze_protocol" if report["headroom"] else "stop_at_ceiling"
    )
    return report


if __name__ == "__main__":
    print(json.dumps(development(), ensure_ascii=False, indent=2))
