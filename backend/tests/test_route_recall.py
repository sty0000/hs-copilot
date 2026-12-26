"""Candidate recall before any risk or model selection."""

from dataclasses import asdict
from types import SimpleNamespace

import pytest

from app.game import engine
from app.game.engine import Card, CardCoverage, GameState, plan_routes
from hs_benchmark.ablation import _replay
from hs_benchmark.engine_adapter import game_state
from hs_benchmark.runner import load_cards, load_scenarios
from app.sandbox.arena import predefined_decks
from app.sandbox.match import StrategyPolicy


def test_sandbox_control_aoe_does_not_gain_a_face_target_bonus():
    wave = predefined_decks()["控场清场"][4]
    assert wave.card_id == "control-4"
    state = GameState(mana=wave.cost, hand=[wave])
    actions = engine.legal_actions(state)
    assert any(action.kind == "play" for action in actions)
    assert actions[StrategyPolicy().choose_action(state, actions)].kind == "pass"


@pytest.mark.parametrize("hits_face", [False, True])
def test_rule_baseline_recognizes_enemy_damage_on_untargeted_aoe(hits_face):
    wave = Card("wave", "Wave", effects={"aoe", "direct_damage"}, damage=2)
    if hits_face:
        wave.effects.add("aoe_enemies")
    state = GameState(hand=[wave, Card("unit", "Unit", attack=1, health=1)])
    actions = engine.legal_actions(state)
    chosen = actions[StrategyPolicy().choose_action(state, actions)]
    assert chosen.card_id == ("wave" if hits_face else "unit")


@pytest.mark.parametrize("scenario_id", ["three_taunts_one_smite", "hoarder_mana_fork"])
def test_partial_probe_keeps_a_replayable_win_without_certifying_it(scenario_id):
    scenario = next(item for item in load_scenarios() if item.scenario_id == scenario_id)
    intact = game_state(scenario, load_cards(fixture_cards=True))
    probe = intact.copy()
    probe.hand[0].coverage = CardCoverage.PARTIAL_PROXY
    trace = engine.PlannerTrace()
    routes = plan_routes(probe, max_routes=3, trace=trace)
    results = [_replay(intact, route.actions) for route in routes]
    assert len(results) == 3 and any(results)
    assert trace.retained_win and trace.simulated_wins >= 1
    assert not engine.solve_lethal(probe).feasible
    assert all(not route.lethal_probability and not route.metrics(verified=True)["lethal_verified"]
               for route in routes)


@pytest.mark.parametrize("remaining", [1, 2])
def test_dfs_uses_free_buff_before_remaining_attacks(remaining):
    state = GameState(
        mana=0, opponent_health=6,
        hand=[Card("buff", "Buff", cost=0, effects={"buff"}, buff_attack=2)],
        board=[Card("a", "A", attack=1, health=1, tags={"Windfury"}, attacks_remaining=remaining)],
    )
    # A single beam step cannot complete this line.
    routes = plan_routes(state, depth=1)
    results = [_replay(state, route.actions) for route in routes]
    assert any(results) == (remaining == 2)
    assert any([a.kind for a in r.actions] == ["play"] + ["attack"] * remaining for r in routes)


def test_duplicate_descriptions_keep_distinct_target_instances(monkeypatch):
    state = GameState(
        hand=[Card("kill", "Kill", effects={"single_removal"})],
        opponent_board=[Card("t", "Twin", health=1, instance_id=i) for i in ("left", "right")],
    )
    legal = engine.legal_actions

    def identical_labels(current):
        actions = legal(current)
        for action in actions:
            if action.kind == "play":
                action.description = "Kill Twin"
        return actions

    monkeypatch.setattr(engine, "legal_actions", identical_labels)
    routes = plan_routes(state, depth=1)
    plays = [route.actions[0] for route in routes if route.actions[0].kind == "play"]
    assert [action.description for action in plays] == ["Kill Twin"] * 2
    assert {action.target_ref.instance_id for action in plays} == {"left", "right"}
    assert all(engine.replay_turn(state, route.actions) is not None for route in routes)


def test_trace_counts_fatal_draw_duplicate_and_truncation_and_preserves_first():
    # Removing either threat scores higher than a one-damage unverified win.
    state = GameState(
        hero_health=1, deck_size=0, opponent_health=1,
        hand=[Card("bolt", "Bolt", damage=1, effects={"direct_damage"}, coverage=CardCoverage.PARTIAL_PROXY),
              Card("draw", "Draw", effects={"draw"})],
        opponent_board=[Card(i, i, attack=10, health=1) for i in ("a", "b")],
    )
    first = None
    for k in (1, 2):
        trace = engine.PlannerTrace()
        routes = plan_routes(state, depth=1, max_routes=k, trace=trace)
        # One DFS line plus pass, three bolt targets and one fatal draw.
        counts = asdict(trace)
        assert counts["generated"] == 6
        assert counts["illegal"] == counts["duplicates"] == 1
        assert counts["truncated"] == 4 - k
        assert counts["returned"] == len(routes) == k
        assert trace.simulated_wins == 1 and trace.retained_win == (k == 2)
        assert [_replay(state, route.actions) for route in routes] == [False, True][:k]
        if k == 1:
            first = routes[0].actions
        else:
            assert routes[0].actions == first


def test_node_limit_keeps_the_legal_prefix_distinct_from_timeout():
    state = GameState(opponent_health=2, board=[
        Card("a", "A", attack=1, health=1, tags={"Windfury"}, attacks_remaining=2),
    ])
    trace = engine.PlannerTrace()
    damage, actions = engine._lethal_first(state, "节奏", float("inf"), max_nodes=2, trace=trace)
    assert trace.dfs_nodes == 2 and trace.dfs_exhausted and not trace.timed_out
    assert damage == 1 and len(actions) == 1
    assert not _replay(state, actions)


def test_timeout_keeps_a_legal_candidate(monkeypatch):
    ticks = iter([0.0])
    monkeypatch.setattr(engine, "time", SimpleNamespace(perf_counter=lambda: next(ticks, 10.0)))
    state = GameState(board=[Card("a", "A", attack=1, health=1)])
    trace = engine.PlannerTrace()
    routes = plan_routes(state, trace=trace)
    assert trace.timed_out
    assert trace.returned == len(routes) > 0
    assert trace.generated == trace.illegal + trace.duplicates + trace.truncated + trace.returned
    assert not trace.retained_win and not trace.simulated_wins
    assert all(not _replay(state, route.actions) for route in routes)
