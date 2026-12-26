"""Identity, perspective and block boundaries for the public death list."""

import json

import pytest
from fastapi.testclient import TestClient

from app import main
from app.game import StreamingStateAdapter
from app.logs import LogModeAdapter
from app.routes_phase3a import state_snapshot
from test_confirmed_plays import END, move, replay, start
from test_live_logs import entity, local_action, opening, record


DEATHS = start(1, "DEATHS")
ANONYMOUS = {"turn": 3, "side": "opponent", "card_id": None}


def deaths(adapter):
    return state_snapshot(adapter, LogModeAdapter())["live_tracker"]["death_history"]


@pytest.mark.parametrize("hidden", ["ONE", "TWO", ""])
def test_death_does_not_reveal_a_private_identity_or_borrow_a_later_show(hidden):
    a = replay(*entity(7, hidden, CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION"),
               move(7, "PLAY"), DEATHS, move(7, "GRAVEYARD"),
               record("SHOW_ENTITY - Updating Entity=7 CardID=LATER"), END)
    assert deaths(a) == [ANONYMOUS]


def test_no_reuse_after_returning_to_hidden_zone_or_untyped_change():
    a = replay(*entity(8, "SEEN", ZONE="PLAY", CONTROLLER=1, CARDTYPE="MINION"),
               move(8, "HAND"), move(8, "PLAY"),
               *entity(9, "OLD", ZONE="PLAY", CONTROLLER=2, CARDTYPE="MINION"),
               record("CHANGE_ENTITY - Updating Entity=9 CardID=UNVERIFIED"),
               DEATHS, move(8, "GRAVEYARD"), move(9, "GRAVEYARD"), END)
    assert deaths(a) == [ANONYMOUS]


def test_nested_deaths_commit_in_departure_order_and_skip_indirect_movements():
    a = replay(*[line for eid in (7, 8, 9) for line in
                 entity(eid, f"PUBLIC{eid}", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION")],
               DEATHS, move(7, "GRAVEYARD"), start(7, "TRIGGER"), move(8, "GRAVEYARD"),
               DEATHS, move(9, "GRAVEYARD"), END, END)
    assert deaths(a) == []
    revision = a.sync_revision()
    a.consume_power_line(END)
    assert deaths(a) == [dict(ANONYMOUS, card_id=f"PUBLIC{i}") for i in (7, 9)]
    assert a.sync_revision() > revision


def test_implicit_options_close_does_not_commit_or_contaminate_the_next_batch():
    a = replay(*entity(7, "FIRST", ZONE="PLAY", CONTROLLER=1, CARDTYPE="MINION"),
               DEATHS, move(7, "GRAVEYARD"), *local_action(),
               *entity(8, "SECOND", ZONE="PLAY", CONTROLLER=1, CARDTYPE="MINION"),
               DEATHS, move(8, "GRAVEYARD"), END)
    assert deaths(a) == [dict(ANONYMOUS, card_id="SECOND")]


def test_implicit_inner_close_discards_only_that_death_wave():
    a = replay(*entity(7, "FIRST", ZONE="PLAY", CONTROLLER=1, CARDTYPE="MINION"),
               *entity(8, "UNCONFIRMED", ZONE="PLAY", CONTROLLER=1, CARDTYPE="MINION"),
               DEATHS, move(7, "GRAVEYARD"), DEATHS, move(8, "GRAVEYARD"),
               record("TAG_CHANGE Entity=2 tag=MULLIGAN_STATE value=DEALING"), END,
               *entity(9, "LAST", ZONE="PLAY", CONTROLLER=1, CARDTYPE="MINION"),
               DEATHS, move(9, "GRAVEYARD"), END)
    assert deaths(a) == [dict(ANONYMOUS, card_id=name) for name in ("FIRST", "LAST")]


def test_unbound_perspective_cannot_be_used_retroactively():
    a = StreamingStateAdapter()
    for line in [*opening(), *entity(7, "PUBLIC", ZONE="PLAY", CONTROLLER=1, CARDTYPE="MINION"),
                 DEATHS, move(7, "GRAVEYARD"), END, *local_action()]:
        a.consume_power_line(line)
    assert not a.parse_error and not a.awaiting_player and deaths(a) == []


def test_state_looks_up_dead_tokens_only_after_public_resolution(monkeypatch):
    with TestClient(main.app) as client:
        client.post("/api/tracker/mode", json={"enabled": True}).raise_for_status()
        for line in [*opening(), *local_action(), move(4, "PLAY"),
                     *entity(7, "PUBLIC", ZONE="PLAY", CONTROLLER=1, CARDTYPE="MINION"),
                     DEATHS, move(4, "GRAVEYARD"), move(7, "GRAVEYARD")]:
            main.adapter.consume_power_line(line)

        def lookup(ids):
            assert set(ids) == {"PUBLIC"}
            return {"PUBLIC": {"name": "Token", "cost": 0, "unused": "PRIVATE"}}

        monkeypatch.setattr(main.store, "get_card_labels", lookup)
        assert client.get("/api/state").json()["live_tracker"]["faces"] == {}
        main.adapter.consume_power_line(END)
        snapshot = client.get("/api/state").json()
        assert snapshot["live_tracker"]["faces"] == {"PUBLIC": {"name": "Token", "cost": 0}}
        assert snapshot["live_tracker"]["death_history"] == [ANONYMOUS, dict(ANONYMOUS, card_id="PUBLIC")]
        assert snapshot["tracker_only"] and snapshot["analysis_request_id"] is None
        assert all(name not in json.dumps(snapshot) for name in ("ENEMY_HIDDEN", "SECRET_DECK", "PRIVATE"))
