"""Offline comparison on fixed puzzles. No inference client or live state."""
from __future__ import annotations

import argparse
import json
from dataclasses import replace
from pathlib import Path

from app.game.engine import (
    Action, CardCoverage, GameState, Route, apply_action, legal_actions, plan_routes, solve_lethal,
)
from app.game.scenario_eval import evaluate_routes_with_cvar
from app.sandbox.match import StrategyPolicy

from .engine_adapter import game_state
from .gate_pairs import Replies, gate_pair, parse_replies
from .runner import load_cards, load_scenarios


def _rule(state: GameState) -> Action:
    legal = legal_actions(state)
    return legal[StrategyPolicy().choose_action(state, legal)]


def _rules_turn(state: GameState) -> list[Action]:
    actions = []
    for _ in range(64):
        action = _rule(state)
        actions.append(action)
        state = apply_action(state, action)
        if action.kind == "pass" or min(state.hero_health, state.opponent_health) <= 0:
            return actions
    raise ValueError("rule policy did not end its turn")


def _replay(state: GameState, actions: list[Action]) -> bool:
    """Grade a selected line, independently of its predicted damage or label."""
    if not actions:
        raise ValueError("missing decision")
    for index, action in enumerate(actions):
        if min(state.hero_health, state.opponent_health) <= 0 or action not in legal_actions(state):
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
    # Search pads some lines with pass. Never score an action after a pass.
    routes = []
    for route in plan_routes(state, max_routes=3):
        actions = route.actions
        stop = next((i for i, a in enumerate(actions) if a.kind == "pass"), len(actions))
        if any(a.kind != "pass" for a in actions[stop:]):
            continue
        actions = actions[:stop + 1]
        if actions and not any(r.actions == actions for r in routes):
            routes.append(replace(route, actions=actions))
    if not routes:
        raise ValueError("no usable single-turn candidate")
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
    # Controlled coverage perturbation only. Score choices on the intact fixture.
    if not exact.hand:
        return None
    state = exact.copy()
    card = state.hand[0]
    card.coverage = CardCoverage.PARTIAL_PROXY
    snapshot = cards.get(card.card_id)
    text = " | ".join(str(x) for x in (snapshot.name, snapshot.text, snapshot.cost,
                                      snapshot.card_type, snapshot.attack, snapshot.health))
    routes = _routes(state)
    if len(routes) < 2:
        return None
    risks = evaluate_routes_with_cvar(state, routes)
    pair = gate_pair(scenario.scenario_id, state, routes, risks, {card.card_id: text}, replies)
    if not all(v["prompt"] for v in pair.values()) or pair["plain"]["prompt"] == pair["text"]["prompt"]:
        return None
    # The production renderer may drop the scene to meet its prompt budget.
    scenes = [v["prompt"].partition("\nScene:")[2] for v in pair.values()]
    if not scenes[0] or scenes[0] != scenes[1]:
        return None
    correct = [_replay(exact, r.actions) == scenario.expected_feasible for r in routes]
    baseline = _risk_choice(state, routes, risks)
    return pair, correct, baseline


def compare(replies: Replies | None = None):
    cards = load_cards(fixture_cards=True)
    cases, requests, attempts, paired = [], [], [], []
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
        if result is None:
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
            "attempts": attempts, "paired": paired,
            "deltas": [_contrast(paired, "cvar", "plain"), _contrast(paired, "plain", "text"),
                       _contrast(paired, "cvar", "text")],
        },
    }, requests


def _write(path: Path, data) -> None:
    with path.open("x", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--prompts", type=Path)
    parser.add_argument("--replies", type=Path)
    parser.add_argument("--mirror-pairs", type=int, default=0)
    parser.add_argument("--seed", type=int, default=5)
    args = parser.parse_args(argv)
    paths = [p for p in (args.output, args.prompts) if p]
    if (args.mirror_pairs < 0 or any(p.suffix.lower() != ".json" or p.exists() for p in paths)
            or len({p.resolve() for p in paths}) != len(paths)):
        parser.error("use distinct new JSON outputs and nonnegative mirror pairs")
    try:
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
