"""Public minion deaths, independent of plays and other graveyard traffic."""

import pytest

from app.game import StreamingStateAdapter
from app.logs import HearthstoneLogWatcher, LogModeAdapter
from app.logs.live import LiveLogs
from app.routes_phase3a import state_snapshot
from test_confirmed_plays import END, move, replay, start
from test_live_logs import entity, local_action, opening, power, record


DEATHS = start(1, "DEATHS")


def tracker(adapter):
    return state_snapshot(adapter, LogModeAdapter())["live_tracker"]


@pytest.mark.asyncio
async def test_split_deaths_publish_on_close_and_reset_between_games(power):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())

    async def append(*lines):
        with power.open("ab") as stream:
            stream.write("".join(lines).encode())
        await logs.poll()
        assert not logs.adapter.parse_error
        return state_snapshot(logs.adapter, logs.modes)["live_tracker"]["death_history"]

    assert await append(*opening(), *local_action(), start(6), move(6, "PLAY"), END,
                        *entity(7, "TOKEN", ZONE="PLAY", CARDTYPE="MINION", CONTROLLER=1),
                        DEATHS, move(7, "GRAVEYARD")) == []
    assert await append(move(7, "GRAVEYARD"), record("TAG_CHANGE Entity=1 tag=TURN value=4"),
                        move(6, "GRAVEYARD")) == []
    first = await append(END)
    assert first == [
        {"turn": 3, "side": "opponent", "card_id": "TOKEN"},
        {"turn": 4, "side": "me", "card_id": "OWN"},
    ]
    assert await logs.poll() == 0
    assert tracker(logs.adapter)["death_history"] == first
    assert tracker(logs.adapter)["play_history"] == [{"turn": 3, "side": "me", "card_id": "OWN"}]
    assert await append(*opening(), *local_action()) == []
    assert await append(move(6, "PLAY"), DEATHS, move(6, "GRAVEYARD"), END) == [
        {"turn": 3, "side": "me", "card_id": "OWN"}
    ]
    assert len(first) == 2 and first[1]["turn"] == 4


def test_transform_and_control_are_frozen_at_departure_not_at_play_or_block_end():
    adapter = replay(
        start(6), move(6, "PLAY"), END,
        record("CHANGE_ENTITY - Updating Entity=6 CardID=SHEEP"),
        record("    tag=CARDTYPE value=MINION"), record("    tag=ZONE value=PLAY"),
        record("TAG_CHANGE Entity=6 tag=CONTROLLER value=1"),
        DEATHS, move(6, "GRAVEYARD"), record("TAG_CHANGE Entity=6 tag=CONTROLLER value=2"), END,
    )
    snapshot = tracker(adapter)
    assert snapshot["play_history"] == [{"turn": 3, "side": "me", "card_id": "OWN"}]
    assert snapshot["death_history"] == [{"turn": 3, "side": "opponent", "card_id": "SHEEP"}]
    snapshot["death_history"][0]["card_id"] = "CHANGED"
    assert tracker(adapter)["death_history"][0]["card_id"] == "SHEEP"


def test_same_name_copies_and_resurrection_are_distinct_deaths_without_extra_plays():
    adapter = replay(
        *entity(7, "TOKEN", ZONE="PLAY", CARDTYPE="MINION", CONTROLLER=1),
        *entity(8, "TOKEN", ZONE="PLAY", CARDTYPE="MINION", CONTROLLER=1),
        DEATHS, move(7, "GRAVEYARD"), move(8, "GRAVEYARD"), END,
        move(7, "PLAY"), DEATHS, move(7, "GRAVEYARD"), END,
    )
    assert tracker(adapter)["death_history"] == [{"turn": 3, "side": "opponent", "card_id": "TOKEN"}] * 3
    assert tracker(adapter)["play_history"] == []


@pytest.mark.parametrize("kind", ["SPELL", "WEAPON", "HERO", "ENCHANTMENT", "LOCATION"])
def test_only_minions_count_even_within_deaths(kind):
    adapter = replay(*entity(7, "OTHER", CONTROLLER=1, ZONE="PLAY", CARDTYPE=kind),
                     DEATHS, move(7, "GRAVEYARD"), END)
    assert tracker(adapter)["death_history"] == []


@pytest.mark.parametrize("events", [
    [move(6, "PLAY"), move(6, "GRAVEYARD")],
    [move(6, "PLAY"), start(1, "POWER"), move(6, "GRAVEYARD"), END],
    [move(6, "PLAY"), DEATHS, start(1, "TRIGGER"), move(6, "GRAVEYARD"), END, END],
    [move(6, "PLAY"), DEATHS, move(6, "HAND"), move(6, "GRAVEYARD"), END],
    [move(6, "PLAY"), DEATHS, move(6, "DECK"), move(6, "GRAVEYARD"), END],
    [DEATHS, *entity(7, "PAST", CONTROLLER=1, CARDTYPE="MINION", ZONE="GRAVEYARD"), END],
])
def test_other_blocks_hand_deck_and_snapshot_entries_are_not_deaths(events):
    assert tracker(replay(*events))["death_history"] == []
