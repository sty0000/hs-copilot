"""Single-turn checks on raw planner output, before any downstream selection."""

import pytest

from app.game import engine
from app.game.engine import Action, Card, GameState, apply_action, legal_actions, plan_routes, solve_lethal
from hs_benchmark.engine_adapter import game_state
from hs_benchmark.runner import load_cards, load_scenarios


def _check_line(state, actions):
    assert actions
    for index, action in enumerate(actions):
        assert state.current_player == "me" and not state.game_over
        assert min(state.hero_health, state.opponent_health) > 0
        assert action in legal_actions(state)
        if action.kind == "pass":
            assert index == len(actions) - 1
            break
        updated = apply_action(state, action)
        assert updated != state
        state = updated
    return state.opponent_health <= 0 < state.hero_health


def test_idle_turn_passes_once():
    state = GameState()
    assert [r.actions for r in plan_routes(state)] == [legal_actions(state)]


@pytest.mark.parametrize("changes", [
    {"hero_health": 0}, {"opponent_health": 0}, {"game_over": True},
    {"current_player": "unknown"}, {"current_player": "opponent"},
])
def test_no_decision_outside_live_friendly_turn(changes):
    state = GameState(board=[Card("a", "A", attack=30, health=1)], **changes)
    assert plan_routes(state) == []
    assert not solve_lethal(state).feasible
    assert engine._lethal_first(state, "节奏", float("inf")) == (0, [])


@pytest.mark.parametrize("cause", ["fatigue", "counterattack", "simultaneous"])
def test_death_ends_search_even_with_actions_left(cause):
    state = GameState(hero_health=1, opponent_health=1, deck_size=0,
                      board=[Card("a", "A", attack=1, health=2)])
    if cause == "counterattack":
        state.opponent_health = state.board[0].attack = 2
        state.hero_weapon_attack = state.hero_weapon_durability = 1
        state.opponent_board = [Card("t", "T", attack=1, health=1, tags={"Taunt"})]
    else:
        state.hand = [Card("d", "Draw", cost=1, effects={"draw"})]
        if cause == "simultaneous":
            state.board = [Card("p", "Wild Pyromancer", health=2),
                           Card("r", "R", health=1, deathrattle_enemy_hero_damage=1)]
    routes = plan_routes(state, max_routes=5)
    assert any(apply_action(state, r.actions[0]).hero_health <= 0 for r in routes)
    for route in routes:
        assert _check_line(state, route.actions) == (route.label == "极限斩杀")
    solved = solve_lethal(state)
    assert solved.feasible == (cause == "fatigue")
    for actions in solved.all_solutions:
        assert _check_line(state, actions)
    damage, best = engine._lethal_first(state, "节奏", float("inf"))
    if cause == "fatigue":
        assert _check_line(state, best)
    elif cause == "counterattack":
        # Trading our minion first still lets the weapon hit face safely.
        assert damage == 1 and not _check_line(state, best)
    else:
        assert (damage, best) == (0, [])


def test_game_over_during_search_stops_both_solvers_and_beam(monkeypatch):
    state = GameState(opponent_health=2, board=[
        Card("a", "A", attack=1, health=1), Card("b", "B", attack=1, health=1),
    ])

    resolve = engine._apply_resolved

    def finish_after_action(current, action):
        assert not current.game_over
        updated = resolve(current, action)
        updated.game_over = True
        return updated

    monkeypatch.setattr(engine, "_apply_resolved", finish_after_action)
    assert not solve_lethal(state).feasible
    assert engine._lethal_first(state, "节奏", float("inf"))[0] == 1
    routes = plan_routes(state)
    assert routes and all(len(r.actions) == 1 for r in routes)
    assert engine.replay_turn(state, [*legal_actions(state)[1:]]) is None


def test_replay_rejects_invalid_target_and_ineffective_transition(monkeypatch):
    state = GameState(board=[Card("a", "A", attack=1, health=1)])
    stop, hit = legal_actions(state)
    assert engine.replay_turn(state, []) is None
    assert engine.replay_turn(state, [stop]) == state
    assert engine.replay_turn(state, [Action("attack", "a", "enemy_hero")]) == apply_action(state, hit)
    assert engine.replay_turn(state, [stop, hit]) is None
    assert engine.replay_turn(state, [Action("attack", "a", "missing")]) is None
    assert engine.replay_turn(state, [hit, hit]) is None
    monkeypatch.setattr(engine, "_apply_resolved", lambda state, action: state.copy())
    assert engine.replay_turn(state, [hit]) is None
    assert [r.actions for r in plan_routes(state, depth=1)] == [[stop]]


def test_classic_raw_candidates_replay_and_keep_top_choice():
    cards = load_cards(fixture_cards=True)
    scenarios = load_scenarios()
    assert (len(scenarios), sum(s.expected_feasible for s in scenarios)) == (17, 14)
    for scenario in scenarios:
        state = game_state(scenario, cards)
        routes = plan_routes(state)
        assert routes, scenario.scenario_id
        results = [_check_line(state, r.actions) for r in routes]
        assert results[0] == scenario.expected_feasible, scenario.scenario_id
