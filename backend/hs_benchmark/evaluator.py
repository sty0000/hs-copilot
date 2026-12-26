from __future__ import annotations

import json
from typing import Any

from app.game.engine import Action, ActionRef, apply_action, can_act

from .cards import CardLibrary
from .engine_adapter import game_state, solve
from .schema import BenchmarkScenario, CompletionLedger, EvaluationResult


def reject_reason(ledger: CompletionLedger) -> str | None:
    if ledger.content is None:
        return "missing content"
    if ledger.finish_reason == "length" or ledger.status in {"length", "timeout"}:
        return ledger.finish_reason or ledger.status
    if ledger.http_status is not None and not 200 <= ledger.http_status < 300:
        return f"http {ledger.http_status}"
    return None


def _actions(content: str) -> list[Action]:
    value: Any = json.loads(content)
    if not isinstance(value, dict) or not isinstance(value.get("actions"), list):
        raise ValueError("expected an actions JSON list")
    def ref(record):
        if record is None:
            return None
        if not isinstance(record, dict) or type(record.get("position")) is not int:
            raise ValueError("invalid action reference")
        return ActionRef(**record)

    actions = []
    for item in value["actions"]:
        if not isinstance(item, dict) or not isinstance(item.get("kind"), str):
            raise ValueError("invalid action")
        actions.append(Action(kind=item["kind"], card_id=item.get("card_id"), target=item.get("target"),
                              source_ref=ref(item.get("source_ref")), target_ref=ref(item.get("target_ref"))))
    return actions


def evaluate(scenario: BenchmarkScenario, ledger: CompletionLedger, cards: CardLibrary) -> EvaluationResult:
    rejection = reject_reason(ledger)
    if rejection:
        return EvaluationResult(scenario.scenario_id, False, rejection)
    try:
        actions = _actions(ledger.content or "")
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return EvaluationResult(scenario.scenario_id, False, str(exc))
    state = game_state(scenario, cards)
    for action in actions:
        if not can_act(state):
            return EvaluationResult(scenario.scenario_id, False, "illegal action")
        next_state = apply_action(state, action)
        if next_state == state:
            return EvaluationResult(scenario.scenario_id, False, "illegal action")
        state = next_state
    if state.opponent_health <= 0 < state.hero_health:
        return EvaluationResult(scenario.scenario_id, True, "legal lethal")
    expected = solve(scenario, cards)
    if not expected.feasible and not actions:
        return EvaluationResult(scenario.scenario_id, True, "correct no-lethal result")
    return EvaluationResult(scenario.scenario_id, False, "not lethal")
