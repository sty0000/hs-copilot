import json
import math

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.game import StreamingStateAdapter
from app.llm import LLMRouter
from app.logs import LogModeAdapter
from app.routes_phase3a import add_phase3a_routes, remaining_deck, state_snapshot


def setup_deck():
    adapter, modes = StreamingStateAdapter(), LogModeAdapter()
    modes.apply("Decks.log", '{"deckId":1,"cards":[{"id":"A","count":2},"B","C","D"]}')
    adapter.sync_deck_size(modes.state.decks.card_ids)
    return adapter, modes


def test_same_name_generated_bounce_shuffle_and_duplicate_events():
    adapter, modes = setup_deck()

    def move(kind, eid):
        adapter.apply({"type": kind, "entity_id": eid, "card_id": "A"})
        report = remaining_deck(adapter, modes)
        assert report["exact"] and report["known_remaining"] == adapter.state.deck_size
        return next((row["remaining"] for row in report["cards"] if row["card_id"] == "A"), 0)

    assert move("DRAW", 10) == move("DRAW", 10) == 1
    assert not remaining_deck(adapter, modes)["depleted"]
    assert move("GENERATE", 11) == 1
    assert move("PLAY_CARD", 11) == 1
    assert adapter.state.own_drawn_cards == ["A"]
    assert move("DRAW", 12) == move("PLAY_CARD", 10) == 0
    assert remaining_deck(adapter, modes)["depleted"] == ["A"]
    adapter.apply("TURN_START turn=4")
    assert move("RETURN_TO_HAND", 10) == move("PLAY_CARD", 10) == 0
    assert adapter.instances.cards[10].entered_turn == 4
    assert move("SHUFFLE_INTO_DECK", 11) == move("SHUFFLE_INTO_DECK", 11) == 1
    assert not remaining_deck(adapter, modes)["depleted"]
    assert move("SHUFFLE_INTO_DECK", 10) == 2
    assert move("DRAW", 11) == 1
    assert move("DRAW", 10) == 0
    assert remaining_deck(adapter, modes)["depleted"] == ["A"]
    assert len(adapter.state.hand) == 3
    adapter.apply("GAME_START match_id=next")
    assert not adapter.instances.cards and not adapter.state.hand


def test_depleted_only_for_verified_starting_cards_and_never_a_probability_row():
    adapter, modes = setup_deck()
    for eid, cid in enumerate(("A", "B", "C", "A", "D"), 1):
        adapter.apply(f"DRAW entity_id={eid} card_id={cid}")
    adapter.apply("GENERATE entity_id=6 card_id=EXTRA")
    adapter.apply("SHUFFLE_INTO_DECK entity_id=6 card_id=EXTRA")
    assert state_snapshot(adapter, modes)["live_tracker"]["draw_odds"] == {"1": {str(n): 1.0 for n in range(2, 11)}}
    assert remaining_deck(adapter, modes)["cards"] == [
        {"card_id": "EXTRA", "remaining": 1, "next_draw": 1.0, "within_draws": 1.0}
    ]
    adapter.apply("DRAW entity_id=6 card_id=EXTRA")
    deck = remaining_deck(adapter, modes)
    assert deck["exact"] and deck["depleted"] == list("ABCD")
    assert not deck["cards"] and deck["deck_size"] == 0
    assert state_snapshot(adapter, modes)["live_tracker"]["draw_odds"] == {}
    for key, value in (("log_health", "stale"), ("deck_unavailable", True), ("parse_error", True)):
        before = getattr(adapter, key)
        setattr(adapter, key, value)
        assert remaining_deck(adapter, modes)["depleted"] == []
        setattr(adapter, key, before)


def test_opponent_draw_is_anonymous_and_does_not_change_our_odds():
    adapter, modes = setup_deck()
    before = remaining_deck(adapter, modes)
    adapter.apply("DRAW player=opponent entity_id=8 card_id=PRIVATE")
    item = adapter.instances.cards[8]
    assert not item.visible and item.card_id is None
    assert "PRIVATE" not in str(adapter.events)
    assert adapter.state.opponent_deck_size == 29
    assert "PRIVATE" not in json.dumps(state_snapshot(adapter, modes))
    assert remaining_deck(adapter, modes) == before


@pytest.mark.parametrize("hidden", ["", " card_id=PRIVATE"])
def test_opponent_play_consumes_anonymous_draw_without_using_hidden_identity(hidden):
    adapter, modes = setup_deck()
    before = remaining_deck(adapter, modes)
    adapter.apply(f"DRAW player=opponent{hidden}")
    snapshot = state_snapshot(adapter, modes)
    assert snapshot["opponent_deck_size"] == 29
    assert len(snapshot["live_tracker"]["held_cards"]) == 1
    assert "PRIVATE" not in json.dumps(snapshot)
    assert all(item.card_id is None for item in adapter.instances.cards.values())

    adapter.apply("PLAY_CARD player=opponent card_id=PUBLIC")
    snapshot = state_snapshot(adapter, modes)
    assert snapshot["opponent_deck_size"] == 29
    assert snapshot["live_tracker"]["held_cards"] == []
    assert snapshot["live_tracker"]["opponent_played_counts"] == {"PUBLIC": 1}
    assert "PRIVATE" not in json.dumps(snapshot) and "PRIVATE" not in str(adapter.events)
    assert remaining_deck(adapter, modes) == before


def test_opponent_plays_consume_one_slot_each_and_respect_explicit_entity():
    adapter, modes = setup_deck()
    before = remaining_deck(adapter, modes)
    for event in ["DRAW", "DRAW", "DRAW entity_id=8"]:
        adapter.apply(f"{event} player=opponent")
    for play, left in [("entity_id=8 card_id=A", 2), ("card_id=B", 1), ("card_id=C", 0)]:
        adapter.apply(f"PLAY_CARD player=opponent {play}")
        assert adapter.instances.cards[8].card_id == "A"
        assert adapter.state.opponent_deck_size == 27
        assert len(adapter.counters.snapshot(adapter)["held_cards"]) == left
        assert remaining_deck(adapter, modes) == before


def test_anonymous_play_preserves_numbered_slot_for_later_explicit_play():
    adapter, modes = setup_deck()
    for event in ("DRAW entity_id=8", "DRAW", "PLAY_CARD card_id=A", "PLAY_CARD entity_id=8 card_id=B"):
        adapter.apply(f"{event} player=opponent")
    snapshot = state_snapshot(adapter, modes)
    assert snapshot["opponent_deck_size"] == 28
    assert snapshot["live_tracker"]["held_cards"] == []
    assert snapshot["live_tracker"]["opponent_played_counts"] == {"A": 1, "B": 1}


@pytest.mark.parametrize("source", ["origin=generated", "generated=1"])
def test_generated_play_does_not_reclassify_an_anonymous_draw(source):
    adapter, modes = setup_deck()
    adapter.apply("DRAW player=opponent")
    adapter.apply("GENERATE player=opponent")
    adapter.apply(f"PLAY_CARD player=opponent card_id=A {source}")
    snapshot = state_snapshot(adapter, modes)
    assert snapshot["opponent_deck_size"] == 29
    assert snapshot["live_tracker"]["held_cards"] == [{"turns": 0, "source": "deck"}]


def test_own_unidentified_draw_then_named_play_keeps_odds_uncertain():
    adapter, modes = setup_deck()
    adapter.apply("DRAW")
    assert adapter.state.deck_size == 4
    adapter.apply("PLAY_CARD card_id=A")
    report = remaining_deck(adapter, modes)
    assert report["deck_size"] == 4 and not report["exact"]
    assert all(row["next_draw"] is None and row["within_draws"] is None for row in report["cards"])
    assert not any(item.zone == "HAND" for item in adapter.instances.cards.values())
    assert adapter.state.own_played_cards == ["A"]


def test_deck_endpoint_uses_only_the_hypergeometric_distribution():
    adapter, modes = setup_deck()
    app = FastAPI()
    add_phase3a_routes(app, get_store=lambda: None, adapter=adapter, mode_adapter=modes, router=LLMRouter())
    with TestClient(app) as client:
        result = client.get("/api/deck/remaining?draws=2").json()
        assert "draw_odds" not in result
        tracker = state_snapshot(adapter, modes)["live_tracker"]
        assert client.get("/api/deck/remaining").json() == tracker["remaining_deck"]
        assert tracker["draw_odds"]["2"]["2"] == result["cards"][0]["within_draws"]
        row = result["cards"][0]
        assert row["card_id"] == "A" and row["remaining"] == 2
        assert row["next_draw"] == pytest.approx(2 / 5)
        assert row["within_draws"] == pytest.approx(1 - math.comb(3, 2) / math.comb(5, 2))
        assert client.get("/api/deck/remaining?draws=0").status_code == 422
        assert client.get("/api/deck/remaining?draws=101").status_code == 422
        adapter.state.opponent_health = 0
        assert client.get("/api/deck/remaining?draws=2").json() == result
        assert client.get("/api/deck/remaining?draws=7").json()["cards"][0]["within_draws"] == 1


def test_snapshot_calculates_each_copy_count_and_horizon_once(monkeypatch):
    from app import routes_phase3a

    adapter, modes = setup_deck()
    calls = []
    probability = routes_phase3a.hand_probability

    def count(copies, size, draws):
        calls.append((copies, size, draws))
        return probability(copies, size, draws)

    monkeypatch.setattr(routes_phase3a, "hand_probability", count)
    tracker = state_snapshot(adapter, modes)["live_tracker"]
    assert sorted(calls) == [(copies, 5, n) for copies in (1, 2) for n in range(1, 11)]
    assert set(tracker["draw_odds"]) == {"1", "2"}
    for key, horizons in tracker["draw_odds"].items():
        copies = int(key)
        # Count all combinations containing at least one target copy.
        assert set(horizons) == {str(n) for n in range(2, 11)}
        for n in range(2, 11):
            k = min(n, 5)
            hits = sum(math.comb(copies, i) * math.comb(5 - copies, k - i) for i in range(1, min(k, copies) + 1))
            assert horizons[str(n)] == pytest.approx(hits / math.comb(5, k))

    adapter.apply("GENERATE entity_id=7 card_id=A")
    adapter.apply("SHUFFLE_INTO_DECK entity_id=7 card_id=A")
    updated = state_snapshot(adapter, modes)["live_tracker"]["draw_odds"]
    assert set(updated) == {"1", "3"}
    assert updated["3"]["2"] == pytest.approx(12 / 15)
    assert updated["1"]["2"] == pytest.approx(2 / 6)


@pytest.mark.parametrize(("key", "value"), [
    ("manual_reference", ((1, "A"),)), ("log_health", "stale"), ("log_valid_until", 0),
    ("deck_unavailable", True), ("parse_error", True), ("waiting_first_options", True),
])
def test_snapshot_withdraws_draw_odds_when_evidence_is_lost(key, value):
    adapter, modes = setup_deck()
    adapter.tracker_only = True
    assert state_snapshot(adapter, modes)["live_tracker"]["draw_odds"]
    setattr(adapter, key, value)
    assert state_snapshot(adapter, modes)["live_tracker"]["draw_odds"] == {}


@pytest.mark.parametrize("event", ["DRAW", "DRAW card_id=UNKNOWN", "DRAW card_id=NOT_IN_DECK"])
def test_inconsistent_deck_never_returns_precise_probabilities(event):
    adapter, modes = setup_deck()
    adapter.apply(event)
    report = remaining_deck(adapter, modes)
    assert not report["exact"]
    assert state_snapshot(adapter, modes)["live_tracker"]["draw_odds"] == {}
    assert all(row["next_draw"] is None and row["within_draws"] is None for row in report["cards"])


def test_ambiguous_same_name_cannot_certify_an_original():
    adapter, modes = setup_deck()
    adapter.apply("DRAW entity_id=7 card_id=A")
    adapter.apply("GENERATE entity_id=8 card_id=A")
    adapter.apply("PLAY_CARD card_id=A")
    assert not remaining_deck(adapter, modes)["exact"]


def test_new_or_incomplete_list_drops_previous_cards():
    adapter, modes = setup_deck()
    modes.apply("Decks.log", "selectedDeckId=2")
    assert remaining_deck(adapter, modes)["cards"] == []
    modes.apply("Decks.log", "CardID=PARTIAL")
    adapter.sync_deck_size(["PARTIAL"])
    assert not remaining_deck(adapter, modes)["exact"]
    modes.apply("Decks.log", '{"deckId":3,"cards":[{"id":"A","count":-1}]}')
    assert not modes.state.decks.card_ids
