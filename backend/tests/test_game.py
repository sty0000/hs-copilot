import json

from app.game import Card, GameState, StreamingStateAdapter, anti_lethal, hand_probability, plan_routes
from app.training import split_by_group


def test_streaming_state_adapter_marks_steps():
    adapter = StreamingStateAdapter()
    adapter.apply({"type": "GAME_START", "match_id": "m1"})
    adapter.apply({"type": "TURN_START", "turn": 3})
    adapter.apply({"type": "PLAY_CARD", "card_id": "CS2_001"})
    assert adapter.state.turn == 3
    assert "play:CS2_001" in adapter.completed_steps


def test_planner_returns_diverse_routes_quickly():
    state = GameState(mana=3, hand=[Card("a", "直伤", 1, effects={"direct_damage"}), Card("b", "随从", 2, 2, 2)])
    routes = plan_routes(state)
    assert routes
    assert len(routes) <= 3
    assert all(route.actions for route in routes)


def test_probability_and_anti_lethal():
    assert 0 < hand_probability(2, 30, 3) < 1
    state = GameState(hero_health=10, opponent_board=[Card("x", "大怪", 8, 8, 8)])
    assert anti_lethal(state)["level"] == "red"


def test_split_never_mixes_group():
    rows = [{"match_id": "m1", "deck_id": "d1"}, {"match_id": "m1", "deck_id": "d1"}, {"match_id": "m2", "deck_id": "d2"}, {"match_id": "m3", "deck_id": "d3"}, {"match_id": "m4", "deck_id": "d4"}]
    manifest = split_by_group(rows)
    assert set(manifest.train).isdisjoint(manifest.val)
    assert len(manifest.split_hash) == 64
