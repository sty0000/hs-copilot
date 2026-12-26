from __future__ import annotations

import asyncio
import math
import pytest

from app.game import Action, Card, GameState, Route, apply_action
from app.game.belief import DeckPrototype, HierarchicalBelief
from app.game.risk_eval import LinearValue
from app.game.scenario_eval import build_weighted_successors, evaluate_routes_with_cvar
from app.llm.gating import gate_and_rerank


class FakeRouter:
    async def complete(self, request, endpoint):
        return {"text": '{"chosen_line_id":1,"reason":"risk"}', "status_code": 200}


def belief() -> HierarchicalBelief:
    return HierarchicalBelief((
        DeckPrototype("danger", {"CLEAR": 5, "FACE_DAMAGE": 5, "DEVELOP": 1, "OTHER": 19}, 0.8),
        DeckPrototype("safe", {"CLEAR": 0, "FACE_DAMAGE": 0, "DEVELOP": 1, "OTHER": 29}, 0.2),
    ), epsilon=0.02)


def test_successors_conserve_probability_and_tail_survives():
    state = GameState(
        hero_health=12,
        opponent_health=30,
        hand=[Card("route-minion", "route-minion", attack=1, health=1, card_type="MINION")],
        board=[Card("board", "board", attack=5, health=5)],
    )
    route = Route("A", [Action("play", "route-minion")], 5.0)
    tail_theta = [0.0] * 30
    tail_theta[7] = 100.0
    tail_model = LinearValue(tuple(tail_theta))
    successors = build_weighted_successors(
        state, route, belief(), value_model=tail_model, max_scenarios=3
    )
    assert len(successors) == 3
    assert all(weight > 0 for _, weight in successors)
    assert math.isclose(sum(weight for _, weight in successors), 1.0, abs_tol=1e-9)
    assert any(not successor.board for successor, _ in successors)


def test_lethal_route_short_circuits_to_single_successor():
    state = GameState(mana=1, opponent_health=2, hand=[Card("bolt", "bolt", cost=1, damage=2, effects={"direct_damage"})])
    route = Route("lethal", [Action("play", "bolt", "enemy_hero")], 1.0)
    successors = build_weighted_successors(state, route, belief())
    assert len(successors) == 1
    assert successors[0][0].opponent_health == 0
    assert successors[0][0].hero_health == state.hero_health
    assert successors[0][1] == 1.0


def test_invalid_turn_cannot_acquire_a_risk_score():
    state = GameState(mana=2, opponent_health=1, hero_power_available=True, hero_power_damage=1)
    end = Action("pass")
    lethal = Action("hero_power", target="enemy_hero")
    for actions in ([end, lethal], [lethal, end], [end, end], [Action("attack", "missing")]):
        with pytest.raises(ValueError, match="single turn"):
            evaluate_routes_with_cvar(state, [Route("bad", actions, 0)])


def test_friendly_death_does_not_simulate_an_opponent_turn():
    state = GameState(hero_health=1, deck_size=0, hand=[Card("draw", "Draw", effects={"draw"})])
    route = Route("fatigue", [Action("play", "draw")], 0)
    outcomes = build_weighted_successors(state, route, belief())
    assert len(outcomes) == 1 and outcomes[0][0].hero_health == 0


def test_real_cvar_can_reverse_surface_score_and_gate_selection():
    state = GameState(
        hero_health=9,
        opponent_health=30,
        mana=2,
        hand=[
            Card("a", "防守随从", cost=1, attack=1, health=1, card_type="MINION"),
            Card("b", "防守随从B", cost=1, attack=1, health=1, card_type="MINION"),
        ],
        board=[Card("board", "board", attack=5, health=5)],
    )
    risky = Route("risky", [Action("play", "a"), Action("play", "b")], 10.0)
    safe = Route("safe", [], 9.0)
    theta = [0.0] * 30
    theta[3] = 5.0
    theta[4] = -1.0
    theta[6] = 10.0
    theta[13] = 60.0
    model = LinearValue(tuple(theta))
    after_risky = apply_action(apply_action(state.copy(), Action("play", "a")), Action("play", "b"))
    safe_no_clear = state.copy()
    assert model(after_risky) > model(safe_no_clear)
    anchors = evaluate_routes_with_cvar(
        state, [risky, safe], belief(), value_model=model,
        beta_max=1.0, alpha=0.1,
    )
    assert anchors[0].cvar < anchors[1].cvar
    assert anchors[0].j_risk < anchors[1].j_risk
    result = asyncio.run(gate_and_rerank(state, [risky, safe], FakeRouter(), "fake", risk_by_line=anchors, delta_close=0.0))
    assert result["chosen_line_id"] == 1


def test_known_category_observation_changes_remaining_event_mass():
    state = GameState(opponent_deck_size=20)
    prototype = DeckPrototype("known", {"CLEAR": 4, "FACE_DAMAGE": 2, "DEVELOP": 2, "OTHER": 22}, 1.0)
    observed = HierarchicalBelief(
        (prototype,), epsilon=0.02, observed=["CLEAR"], deck_size=20.0
    )
    untouched = HierarchicalBelief(
        (prototype,), epsilon=0.02, deck_size=20.0
    )
    route = Route("hold", [], 0.0)
    observed_weights = build_weighted_successors(state, route, observed, max_scenarios=12)
    untouched_weights = build_weighted_successors(state, route, untouched, max_scenarios=12)
    clear_probability = lambda outcomes: sum(
        weight for successor, weight in outcomes
        if successor.board == [] and successor.hero_health == state.hero_health
        and not successor.opponent_board
    )
    assert clear_probability(observed_weights) < clear_probability(untouched_weights)


def test_zero_opponent_deck_has_no_draw_event():
    state = GameState(opponent_deck_size=0)
    successors = build_weighted_successors(state, Route("empty", [], 0.0), belief())
    assert len(successors) == 1
    assert successors[0][1] == 1.0


def test_empty_routes_and_single_scenario_are_safe():
    state = GameState()
    assert evaluate_routes_with_cvar(state, []) == {}
    successors = build_weighted_successors(state, Route("none", [], 0.0), None, max_scenarios=1)
    assert len(successors) == 1
    assert math.isclose(sum(weight for _, weight in successors), 1.0)
