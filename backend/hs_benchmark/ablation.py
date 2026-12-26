"""Offline comparison on fixed puzzles. No inference client or live state."""
from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict
from math import ceil
from pathlib import Path
from time import perf_counter

from app.game.engine import (
    Action, CardCoverage, GameState, PlannerTrace, Route, apply_action, legal_actions, plan_routes, solve_lethal,
)
from app.game.scenario_eval import evaluate_routes_with_cvar
from app.llm.gating import gate_and_rerank
from app.llm.prompt import public_scene
from app.sandbox.match import StrategyPolicy

from .engine_adapter import game_state
from .gate_pairs import Replies, gate_pair, parse_replies
from .runner import load_cards, load_scenarios


FIXED_PROBES = (
    "spellpower_taunt", "strict_json", "sunwalker_shadow_bolt", "three_taunts_one_smite",
    "kobold_last_cast", "gnome_whirlwind", "thalnos_topdeck", "windfury_charge",
    "windfury_sunwalker", "burn_or_trade", "hoarder_mana_fork",
)


def _acting(state: GameState) -> bool:
    return (not state.game_over and state.current_player == "me"
            and min(state.hero_health, state.opponent_health) > 0)


def _rule(state: GameState) -> Action:
    if not _acting(state):
        raise ValueError("no rule decision outside our turn")
    legal = legal_actions(state)
    return legal[StrategyPolicy().choose_action(state, legal)]


def _rules_turn(state: GameState) -> list[Action]:
    actions = []
    for _ in range(64):
        action = _rule(state)
        actions.append(action)
        state = apply_action(state, action)
        if action.kind == "pass" or not _acting(state):
            return actions
    raise ValueError("rule policy did not end its turn")


def _replay(state: GameState, actions: list[Action]) -> bool:
    """Grade a selected line, independently of its predicted damage or label."""
    if not actions:
        raise ValueError("missing decision")
    for index, action in enumerate(actions):
        if not _acting(state) or action not in legal_actions(state):
            raise ValueError("invalid action in selected line")
        if action.kind == "pass":
            if index != len(actions) - 1:
                raise ValueError("action after pass")
            break
        after = apply_action(state, action)
        if after == state:
            raise ValueError("ineffective transition")
        state = after
    return state.opponent_health <= 0 < state.hero_health


def _routes(state: GameState) -> list[Route]:
    # Exercise the same candidates as live analysis. Reject regressions instead
    # of silently changing the denominator or the line IDs sent to Gate 3.
    routes = plan_routes(state, max_routes=3)
    if not routes:
        raise ValueError("no usable single-turn candidate")
    for route in routes:
        _replay(state, route.actions)
    return routes


def _risk_choice(state, routes, risks):
    # Preserve Gate 1 when the solver's complete action sequence is present.
    for solution in solve_lethal(state).all_solutions:
        for i, route in enumerate(routes):
            if solution and route.actions == solution:
                return i
    return max(range(len(routes)), key=lambda i: risks[i].j_risk)


def choose(policy: str, state: GameState) -> Action:
    """The sandbox replans after each action, unlike a fixed puzzle line."""
    if policy == "rules":
        return _rule(state)
    routes = _routes(state)
    if policy == "beam":
        return routes[0].actions[0]
    if policy != "cvar":
        raise ValueError("unknown policy")
    index = _risk_choice(state, routes, evaluate_routes_with_cvar(state, routes))
    return routes[index].actions[0]


def _contrast(rows, before, after):
    gains = sum(not row[before] and row[after] for row in rows)
    losses = sum(row[before] and not row[after] for row in rows)
    return {"before": before, "after": after, "paired": len(rows), "gains": gains, "losses": losses,
            "accuracy_delta": (gains - losses) / len(rows) if rows else None}


def _partial(scenario, exact, cards, replies):
    """Return a primary exclusion reason or scores from the intact fixture."""
    if not exact.hand:
        return "no_hand"
    state = exact.copy()
    card = state.hand[0]
    card.coverage = CardCoverage.PARTIAL_PROXY
    snapshot = cards.get(card.card_id)
    text = " | ".join(str(x) for x in (snapshot.name, snapshot.text, snapshot.cost,
                                      snapshot.card_type, snapshot.attack, snapshot.health))
    routes = _routes(state)
    if len(routes) < 2:
        return "single_candidate"
    risks = evaluate_routes_with_cvar(state, routes)
    pair = gate_pair(scenario.scenario_id, state, routes, risks, {card.card_id: text}, replies)
    if any(v["status"] == "prompt_too_long" for v in pair.values()):
        return "prompt_too_long"
    if not all(v["prompt"] for v in pair.values()):
        return "gate3_bypassed"
    if pair["plain"]["prompt"] == pair["text"]["prompt"]:
        return "identical_prompts"
    scenes = [v["prompt"].partition("\nScene:")[2] for v in pair.values()]
    if not scenes[0] or scenes[0] != scenes[1]:
        return "scene_mismatch"
    correct = [_replay(exact, r.actions) == scenario.expected_feasible for r in routes]
    baseline = _risk_choice(state, routes, risks)
    return pair, correct, baseline


def compare(replies: Replies | None = None):
    cards = load_cards(fixture_cards=True)
    cases, requests, attempts, paired, excluded = [], [], [], [], []
    for scenario in load_scenarios():
        case_id = scenario.scenario_id
        state = game_state(scenario, cards)
        routes = _routes(state)
        risks = evaluate_routes_with_cvar(state, routes)
        selected = _risk_choice(state, routes, risks)
        choices = {"rules": _rules_turn(state), "beam": routes[0].actions, "cvar": routes[selected].actions}
        row = {name: _replay(state, actions) == scenario.expected_feasible for name, actions in choices.items()}
        cases.append({"case_id": case_id, "lethal": scenario.expected_feasible, **row})

        result = _partial(scenario, state, cards, replies)
        if isinstance(result, str):
            excluded.append({"case_id": case_id, "reason": result})
            continue
        pair, correct, baseline = result
        attempts.append({"case_id": case_id, "baseline_correct": correct[baseline],
                         "any_correct": any(correct), "all_correct": all(correct),
                         **{k: v["status"] for k, v in pair.items()}})
        for arm, value in pair.items():
            requests.append({"case_id": case_id, "arm": arm, "prompt": value["prompt"]})
        if all(v["choice"] is not None for v in pair.values()):
            paired.append({"case_id": case_id, "cvar": correct[baseline],
                           **{k: correct[v["choice"]] for k, v in pair.items()}})

    if replies and replies.responses.keys() - {(r["case_id"], r["arm"]) for r in requests}:
        raise ValueError("reply outside eligible comparisons")
    return {
        "schema": "policy-ablation-v1",
        "puzzles": {
            "cases": cases, "count": len(cases), "positive": sum(c["lethal"] for c in cases),
            "correct": {name: sum(c[name] for c in cases) for name in ("rules", "beam", "cvar")},
            "deltas": [_contrast(cases, "rules", "beam"), _contrast(cases, "beam", "cvar")],
        },
        "partial_hand_probe": {
            "declared_model": replies.model if replies else None, "eligible": len(attempts),
            "baseline_correct": sum(a["baseline_correct"] for a in attempts),
            "candidate_ceiling": sum(a["any_correct"] for a in attempts),
            "choice_matters": sum(a["any_correct"] and not a["all_correct"] for a in attempts),
            "excluded": excluded, "attempts": attempts, "paired": paired,
            "deltas": [_contrast(paired, "cvar", "plain"), _contrast(paired, "plain", "text"),
                       _contrast(paired, "cvar", "text")],
        },
    }, requests


class _NoReply:
    attempted = False

    async def complete(self, request, endpoint):
        self.attempted = True
        return None


async def _measure(scenario, cards, k, partial):
    exact = game_state(scenario, cards)
    state = exact.copy()
    if partial:
        if not state.hand:
            raise ValueError(f"missing first hand card for {scenario.scenario_id}")
        state.hand[0].coverage = CardCoverage.PARTIAL_PROXY
    trace = PlannerTrace()
    router = _NoReply()
    start = perf_counter()
    routes = plan_routes(state, max_routes=k, trace=trace)
    searched = perf_counter()
    if not 1 <= len(routes) <= k:
        raise ValueError(f"invalid candidate count for {scenario.scenario_id}")
    risks = evaluate_routes_with_cvar(state, routes)
    scored = perf_counter()
    result = await gate_and_rerank(
        state, routes, router, "offline", risk_by_line=risks,
        scene_summary=public_scene(state), top_k=max(3, k),
    )
    end = perf_counter()
    # Keep ground truth and the cost of grading outside the timed pipeline.
    wins = [_replay(exact, route.actions) for route in routes]
    chosen = result["chosen_line_id"]
    return {
        "case_id": scenario.scenario_id, "lethal": scenario.expected_feasible,
        "trace": asdict(trace), "wins": wins,
        "gate": result["gate"], "gate_reason": result["gate_reason"],
        "gate3_attempted": router.attempted, "fallback_reason": result["fallback_reason"],
        "chosen_line_id": chosen, "gate_hit": wins[chosen] == scenario.expected_feasible,
        "ms": {"search": (searched - start) * 1000, "risk": (scored - searched) * 1000,
               "total": (end - start) * 1000},
    }


def _summarize(rows):
    positive = [r for r in rows if r["lethal"]]
    latency = {}
    for stage in ("search", "risk", "total"):
        times = sorted(r["ms"][stage] for r in rows)
        latency[stage] = {f"p{p}": times[ceil(len(times) * p / 100) - 1] if times else None
                          for p in (50, 95)}
    return {
        "cases": rows, "count": len(rows), "positive": len(positive),
        "any_correct": sum(r["lethal"] in r["wins"] for r in rows),
        "top1_correct": sum(r["wins"][0] == r["lethal"] for r in rows),
        "reachable_rate": sum(any(r["wins"]) for r in positive) / len(positive) if positive else None,
        "top1_rate": sum(r["wins"][0] for r in positive) / len(positive) if positive else None,
        "gate_correct": sum(r["gate_hit"] for r in rows),
        "gate3_attempts": sum(r["gate3_attempted"] for r in rows),
        "gate3_case_ids": [r["case_id"] for r in rows if r["gate3_attempted"]],
        "search_timeouts": sum(r["trace"]["timed_out"] for r in rows),
        "stale_responses": None, "latency_ms": latency,
    }


async def _batches():
    cards = load_cards(fixture_cards=True)
    scenarios = {s.scenario_id: s for s in load_scenarios()}
    with_hand = {key: s for key, s in scenarios.items() if game_state(s, cards).hand}
    if missing := set(FIXED_PROBES) - with_hand.keys():
        raise ValueError(f"missing fixed probes: {sorted(missing)}")
    batches = []
    for batch in range(1, 4):
        runs = []
        for k in (1, 3, 5):
            original = [await _measure(s, cards, k, False) for s in scenarios.values()]
            partial = {key: await _measure(s, cards, k, True) for key, s in with_hand.items()}
            runs.append({"k": k, "original": _summarize(original),
                         "all_partial": _summarize(list(partial.values())),
                         "fixed_partial": _summarize([partial[key] for key in FIXED_PROBES])})
        batches.append({"batch": batch, "runs": runs})
    return batches


def _write(path: Path, data) -> None:
    with path.open("x", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--recall", action="store_true", help="run standalone planner recall diagnostics")
    parser.add_argument("--prompts", type=Path)
    parser.add_argument("--replies", type=Path)
    parser.add_argument("--mirror-pairs", type=int, default=0)
    parser.add_argument("--seed", type=int, default=5)
    args = parser.parse_args(argv)
    if args.recall and (args.prompts or args.replies or args.mirror_pairs):
        parser.error("--recall cannot be combined with prompts, replies or mirror matches")
    paths = [p for p in (args.output, args.prompts) if p]
    if (args.mirror_pairs < 0 or any(p.suffix.lower() != ".json" or p.exists() for p in paths)
            or len({p.resolve() for p in paths}) != len(paths)):
        parser.error("use distinct new JSON outputs and nonnegative mirror pairs")
    try:
        if args.recall:
            batches = asyncio.run(_batches())
            legacy, _ = compare()
            _write(args.output, {"schema": "planner-recall-v1", "batches": batches,
                                 "partial_hand_probe": legacy["partial_hand_probe"]})
            return 0
        replies = parse_replies(json.loads(args.replies.read_text(encoding="utf-8"))) if args.replies else None
        report, requests = compare(replies)
        if args.mirror_pairs:
            from .mirror import mirror_report

            report["mirror"] = mirror_report(choose, pairs=args.mirror_pairs, seed=args.seed)
        if args.prompts:
            _write(args.prompts, requests)
        _write(args.output, report)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
