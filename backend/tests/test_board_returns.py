"""Remember public board departures without identifying the resulting hidden slots."""

import json

import pytest
from fastapi.testclient import TestClient

from app import main
from app.game import StreamingStateAdapter
from app.logs import HearthstoneLogWatcher, LogModeAdapter
from app.logs.live import LiveLogs
from app.routes_phase3a import state_snapshot
from test_confirmed_plays import END, move, replay, start
from test_death_history import DEATHS, tracker
from test_live_logs import entity, local_action, opening, power, record
from test_mulligan_tracking import offer, ready_game, send


def hide(eid, zone):
    return record(f"HIDE_ENTITY - Entity={eid} tag=ZONE value={zone}")


@pytest.mark.asyncio
@pytest.mark.parametrize("departure", [move, hide])
@pytest.mark.parametrize("zone", ["HAND", "DECK"])
async def test_split_public_return_freezes_the_board_name_once(power, departure, zone):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    logs.adapter.tracker_only = True

    async def append(*lines):
        with power.open("ab") as stream:
            stream.write("".join(lines).encode())
        await logs.poll()
        assert not logs.adapter.parse_error
        snapshot = state_snapshot(logs.adapter, logs.modes)
        assert "PRIVATE_AFTER_RETURN" not in json.dumps(snapshot)
        return snapshot["live_tracker"]["return_history"]

    line = departure(4, zone)
    assert await append(*opening(), *local_action(), start(4),
                        record("SHOW_ENTITY - Updating Entity=4 CardID=PUBLIC"),
                        move(4, "PLAY"), END, line[:-3]) == []
    first = await append(line[-3:])
    assert first == [{"turn": 3, "side": "opponent", "card_id": "PUBLIC", "destination": zone}]
    assert await append(move(4, zone), record("SHOW_ENTITY - Updating Entity=4 CardID=PRIVATE_AFTER_RETURN"),
                        record("    tag=ZONE_POSITION value=1")) == first
    assert await logs.poll() == 0
    assert tracker(logs.adapter)["return_history"] == first
    assert await append(*opening(), *local_action()) == []
    assert first[0]["card_id"] == "PUBLIC"


def test_bounce_replay_shuffle_and_death_keep_separate_histories():
    adapter = replay(
        start(6), move(6, "PLAY"), END, move(6, "HAND"),
        record("TAG_CHANGE Entity=1 tag=TURN value=4"),
        start(6), move(6, "PLAY"), END, move(6, "DECK"),
        *entity(7, "OWN", CONTROLLER=2, ZONE="PLAY", CARDTYPE="MINION"),
        DEATHS, move(7, "GRAVEYARD"), END, move(7, "HAND"),
    )
    snapshot = tracker(adapter)
    assert snapshot["return_history"] == [
        {"turn": 3, "side": "me", "card_id": "OWN", "destination": "HAND"},
        {"turn": 4, "side": "me", "card_id": "OWN", "destination": "DECK"},
    ]
    assert snapshot["own_played_counts"] == {"OWN": 2}
    assert snapshot["death_history"] == [{"turn": 4, "side": "me", "card_id": "OWN"}]
    snapshot["return_history"][0]["card_id"] = "EDITED"
    assert tracker(adapter)["return_history"][0]["card_id"] == "OWN"


def test_record_the_departing_controller_and_never_backfill_an_anonymous_minion():
    adapter = replay(
        move(6, "PLAY"), record("TAG_CHANGE Entity=6 tag=CONTROLLER value=1"),
        move(6, "HAND"), record("TAG_CHANGE Entity=6 tag=CONTROLLER value=2"),
        record("TAG_CHANGE Entity=1 tag=TURN value=0"), move(4, "PLAY"), hide(4, "DECK"),
        record("SHOW_ENTITY - Updating Entity=4 CardID=LATER"), record("    tag=ZONE value=PLAY"),
    )
    assert tracker(adapter)["return_history"] == [
        {"turn": 3, "side": "opponent", "card_id": "OWN", "destination": "HAND"},
        {"turn": None, "side": "opponent", "card_id": None, "destination": "DECK"},
    ]


def test_mulligan_draws_and_hidden_zone_snapshots_are_not_board_returns():
    adapter, modes = ready_game()
    for line in [*offer(2, 3, (6, 7, 8)), send(2), move(6, "DECK"), move(9, "HAND"),
                 *entity(20, "", CONTROLLER=1, CARDTYPE="MINION", ZONE="HAND"),
                 *entity(21, "", CONTROLLER=1, CARDTYPE="MINION", ZONE="DECK")]:
        adapter.consume_power_line(line)
    assert not adapter.parse_error and not adapter.awaiting_player
    assert state_snapshot(adapter, modes)["live_tracker"]["return_history"] == []


def test_binding_the_local_player_cannot_retrospectively_assign_a_departure():
    adapter = StreamingStateAdapter()
    for line in [*opening(), *entity(7, "TOKEN", CONTROLLER=1, CARDTYPE="MINION", ZONE="PLAY"),
                 hide(7, "HAND"), *local_action()]:
        adapter.consume_power_line(line)
    assert not adapter.parse_error and not adapter.awaiting_player
    assert tracker(adapter)["return_history"] == []


@pytest.mark.parametrize("kind", ["SPELL", "WEAPON", "HERO", "LOCATION", "ENCHANTMENT"])
def test_other_board_entities_do_not_count_as_returned_minions(kind):
    adapter = replay(*entity(7, "OTHER", CONTROLLER=1, ZONE="PLAY", CARDTYPE=kind),
                     move(7, "HAND"), move(7, "PLAY"), hide(7, "DECK"))
    assert tracker(adapter)["return_history"] == []


@pytest.mark.parametrize("departure", [move, hide])
@pytest.mark.parametrize("zone", ["HAND", "DECK"])
def test_pending_opponent_identity_is_not_the_departing_name(departure, zone):
    a = replay(*entity(7, "SEEN", CONTROLLER=1, CARDTYPE="MINION", ZONE="PLAY"),
               record("SHOW_ENTITY - Updating Entity=7 CardID=PRIVATE"), departure(7, zone))
    assert tracker(a)["return_history"] == [
        {"turn": 3, "side": "opponent", "card_id": "SEEN", "destination": zone}
    ]
    assert "PRIVATE" not in json.dumps(state_snapshot(a, LogModeAdapter()))
    assert a.instances.cards[7].card_id is None


def test_returned_tokens_get_public_labels_but_hidden_slots_never_do(monkeypatch):
    with TestClient(main.app) as client:
        client.post("/api/tracker/mode", json={"enabled": True}).raise_for_status()
        for line in [*opening(), *local_action(), move(4, "PLAY"), move(4, "HAND"),
                     *entity(7, "PUBLIC", CONTROLLER=1, CARDTYPE="MINION", ZONE="PLAY"),
                     hide(7, "HAND"), record("SHOW_ENTITY - Updating Entity=7 CardID=PRIVATE")]:
            main.adapter.consume_power_line(line)

        def lookup(ids):
            assert set(ids) == {"PUBLIC"}
            return {"PUBLIC": {"name": "Token", "cost": 0}}

        monkeypatch.setattr(main.store, "get_card_labels", lookup)
        snapshot = client.get("/api/state").json()
        live = snapshot["live_tracker"]
        assert live["faces"] == {"PUBLIC": {"name": "Token", "cost": 0}}
        assert [r["card_id"] for r in live["return_history"]] == [None, "PUBLIC"]
        assert len(live["held_cards"]) == 2
        assert all(set(slot) == {"turns", "source"} for slot in live["held_cards"])
        assert not any(key in json.dumps(snapshot) for key in ("ENEMY_HIDDEN", "SECRET_DECK", "PRIVATE"))
