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
    assert move("GENERATE", 11) == 1
    assert move("PLAY_CARD", 11) == 1
    assert adapter.state.own_drawn_cards == ["A"]
    assert move("DRAW", 12) == move("PLAY_CARD", 10) == 0
    adapter.apply("TURN_START turn=4")
    assert move("RETURN_TO_HAND", 10) == move("PLAY_CARD", 10) == 0
    assert adapter.instances.cards[10].entered_turn == 4
    assert move("SHUFFLE_INTO_DECK", 11) == move("SHUFFLE_INTO_DECK", 11) == 1
    assert move("SHUFFLE_INTO_DECK", 10) == 2
    assert move("DRAW", 11) == 1
    assert move("DRAW", 10) == 0
    assert len(adapter.state.hand) == 3
    adapter.apply("GAME_START match_id=next")
    assert not adapter.instances.cards and not adapter.state.hand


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


def test_deck_endpoint_uses_only_the_hypergeometric_distribution():
    adapter, modes = setup_deck()
    app = FastAPI()
    add_phase3a_routes(app, get_store=lambda: None, adapter=adapter, mode_adapter=modes, router=LLMRouter())
    with TestClient(app) as client:
        result = client.get("/api/deck/remaining?draws=2").json()
        row = result["cards"][0]
        assert row["card_id"] == "A" and row["remaining"] == 2
        assert row["next_draw"] == pytest.approx(2 / 5)
        assert row["within_draws"] == pytest.approx(1 - math.comb(3, 2) / math.comb(5, 2))
        assert client.get("/api/deck/remaining?draws=0").status_code == 422
        assert client.get("/api/deck/remaining?draws=101").status_code == 422
        adapter.state.opponent_health = 0
        assert client.get("/api/deck/remaining?draws=2").json() == result
        assert client.get("/api/deck/remaining?draws=7").json()["cards"][0]["within_draws"] == 1


@pytest.mark.parametrize("event", ["DRAW", "DRAW card_id=UNKNOWN", "DRAW card_id=NOT_IN_DECK"])
def test_inconsistent_deck_never_returns_precise_probabilities(event):
    adapter, modes = setup_deck()
    adapter.apply(event)
    report = remaining_deck(adapter, modes)
    assert not report["exact"]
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
