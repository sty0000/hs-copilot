import random

import pytest

from app.game import GameState, legal_actions
from app.knowledge import KnowledgeStore
from scripts import benchmark_public_threats as bench


def test_reference_pool_and_observation_gates_use_public_copies_only():
    catalog, lists = bench.fixtures()
    store = KnowledgeStore(":memory:")
    try:
        bench.references(store, catalog, lists)
        for key in ([], ["unknown"], ["body0"] * 3, ["CS2_029", "CS2_093"]):
            matrix, _ = bench.assess_threats(store, tuple(key), 20, None, bench.CONTEXT)
            assert matrix is None
        for key, expected in [("body0", 4), ("CS2_029", 2), ("heal3", 2)]:
            matrix, counts = bench.assess_threats(store, (key,), 20, None, bench.CONTEXT)
            assert counts["mapped"] == 140 and counts["mapping_rate"] == 1
            assert counts["candidates"] == expected == len(matrix.posterior.probabilities)
        state = GameState(mana=2, hero_power_damage=1, hero_power_available=True)
        policy = bench.PairedPolicy(store, True)
        baseline = policy.choose_action(state, legal_actions(state))
        state.opponent_played_cards = ["unknown"]
        assert policy.choose_action(state, legal_actions(state)) == baseline
        assert all(row.posterior is None and not row.changed for row in policy.observations)
    finally:
        store.connection.close()


def test_public_copy_ids_are_independent_of_deck_and_shuffle_order():
    catalog, lists = bench.fixtures()
    for index, deck in enumerate(lists):
        state = bench.deal(catalog, deck, "y", random.Random(index))
        assert state.match_id is state.ranked_deck_id is None
        assert sorted(c.instance_id for c in state.hand + state.deck if c.card_id == "body0") == [
            "y.body0.1", "y.body0.2"]


def test_brier_uses_only_remaining_stock_and_samples_once_per_turn():
    face = dict.fromkeys(bench.EVENTS, 0.0) | {"face": 1.0}
    mixed = dict.fromkeys(bench.EVENTS, 0.0) | {"face": .5, "develop": .5}
    row = bench.Observation(5, 2, face, mixed, False, 0, 0, 0)
    assert bench.score_draws([row, row], ["clear", "develop", "face"]) == [(1.0, 0.5)]
    assert bench.score_draws([row], ["none", "face", "develop"]) == [(1.0, 0.5)]
    with pytest.raises(ValueError):
        bench.score_draws([row], ["none"])
    report = bench.summarize([], [], [(0, 0, False)])
    assert report["brier_reduction"] is report["net_points"] is report["activation_rate"] is None


def test_whole_games_share_seats_and_deals_without_exporting_hidden_inputs():
    report = bench.benchmark(1)
    assert report["reference_sizes"] == [30, 30, 40, 40]
    assert report["game_pairs"] == 8 and report["active_pairs"] > 0
    assert report["active"] + report["fallback"] == report["decisions"]
    assert 0 < report["draw_pairs"] <= report["active"]
    assert report["net_points"] == report["adapted_points"] - report["base_points"]
    assert 0 <= report["prior_brier"] <= 2 and 0 <= report["posterior_brier"] <= 2
    assert "body0" not in str(report) and "CS2_" not in str(report)
