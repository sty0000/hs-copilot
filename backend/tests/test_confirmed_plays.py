"""Count resolved plays from public Power.log transitions only."""
import json

import pytest

from app.game import StreamingStateAdapter
from app.logs import HearthstoneLogWatcher, LogModeAdapter
from app.logs.live import LiveLogs
from app.routes_phase3a import state_snapshot
from test_live_logs import entity, local_action, opening, power, record


def start(eid, kind="PLAY"):
    return record(f"BLOCK_START BlockType={kind} Entity={eid} EffectCardId= EffectIndex=-1 Target=0 SubOption=-1")


def move(eid, zone):
    return record(f"TAG_CHANGE Entity={eid} tag=ZONE value={zone}")


END = record("BLOCK_END")


def replay(*events):
    adapter = StreamingStateAdapter()
    for line in [*opening(), *local_action(), *events]:
        adapter.consume_power_line(line)
    assert not adapter.parse_error
    return adapter


@pytest.mark.parametrize("events", [
    [], [move(6, "HAND")], [move(7, "PLAY")], [move(6, "DECK")],
])
def test_play_block_needs_a_successful_transition_of_its_own_entity(events):
    adapter = replay(*entity(7, "OWN", CONTROLLER=2, ZONE="HAND"), start(6), *events, END)
    assert not adapter.state.own_played_cards and not adapter.completed_steps


def test_play_return_replay_and_generated_copy_count_separate_uses():
    adapter = replay(
        *entity(7, "OWN", CONTROLLER=2, ZONE="HAND", CARDTYPE="MINION", CREATOR=6),
        start(6), move(6, "PLAY"), start(6, "TRIGGER"), move(6, "HAND"), END, END,
        start(6), move(6, "PLAY"), END,
        start(7), move(7, "PLAY"), END,
    )
    tracker = state_snapshot(adapter, LogModeAdapter())["live_tracker"]
    assert tracker["own_played_count"] == 3 and tracker["own_played_counts"] == {"OWN": 3}
    assert adapter.completed_steps == ["play:OWN"] * 3


def test_nested_play_of_the_same_entity_cannot_count_the_same_departure_twice():
    adapter = replay(start(6), move(6, "PLAY"), start(6), END, END)
    assert adapter.state.own_played_cards == ["OWN"]
    assert adapter.completed_steps == ["play:OWN"]


def test_activating_a_card_in_play_does_not_replay_it_from_hand():
    adapter = replay(start(6), move(6, "PLAY"), END, start(6), END)
    assert adapter.state.own_played_cards == ["OWN"]


def test_local_secret_and_opponent_revealed_after_the_zone_update():
    adapter = replay(
        *entity(7, "MY_SECRET", CONTROLLER=2, ZONE="HAND", CARDTYPE="SPELL"),
        start(7), move(7, "SECRET"), END,
        start(4), move(4, "PLAY"), record("SHOW_ENTITY - Updating Entity=4 CardID=VISIBLE"), END,
    )
    assert adapter.state.own_played_cards == ["MY_SECRET"]
    assert adapter.state.opponent_played_cards == ["VISIBLE"]
    assert adapter.completed_steps == ["play:MY_SECRET", "play:VISIBLE"]


def test_reveal_cancelled_by_hide_cannot_be_reused():
    adapter = replay(start(4), record("SHOW_ENTITY - Updating Entity=4 CardID=CANCELLED"),
                     record("HIDE_ENTITY - Entity=4 tag=ZONE value=HAND"), move(4, "PLAY"), END)
    assert not adapter.state.opponent_played_cards and not adapter.state.opponent_board


@pytest.mark.parametrize("zone", ["HAND", "DECK", "SECRET"])
def test_multiline_return_cannot_borrow_the_previous_public_zone(zone):
    adapter = replay(*entity(8, "", ZONE="DECK", CONTROLLER=1, CARDTYPE="MINION"),
                     move(8, "HAND"), start(8), move(8, "PLAY"))
    for line in [
        record("SHOW_ENTITY - Updating Entity=8 CardID=PRIVATE_RETURN"),
        record("    tag=CONTROLLER value=1"), record("    tag=CARDTYPE value=MINION"),
        record(f"    tag=ZONE value={zone}"), END,
    ]:
        adapter.consume_power_line(line)
        assert not adapter.parse_error
        assert "PRIVATE_RETURN" not in json.dumps(state_snapshot(adapter, LogModeAdapter()))
        assert not adapter.opponent_evidence() and not adapter.state.opponent_played_cards


@pytest.mark.parametrize("header", ["SHOW_ENTITY - Updating Entity=4", "CHANGE_ENTITY - Updating Entity=4",
                                     "FULL_ENTITY - Updating 4"])
def test_new_private_identity_after_public_resolution_is_never_previewed(header):
    adapter = replay(start(4), record("SHOW_ENTITY - Updating Entity=4 CardID=PUBLIC"),
                     record("    tag=ZONE value=PLAY"))
    for line in [record(f"{header} CardID=PRIVATE_RETURN"),
                 record("    tag=ZONE value=HAND"), END]:
        adapter.consume_power_line(line)
        assert not adapter.parse_error
        assert "PRIVATE_RETURN" not in json.dumps(state_snapshot(adapter, LogModeAdapter()))
    assert adapter.state.opponent_played_cards == ["PUBLIC"]


@pytest.mark.parametrize("events", [
    [move(4, "PLAY")],
    [record("SHOW_ENTITY - Updating Entity=4 CardID=CANCELLED"), move(4, "HAND")],
    [record("SHOW_ENTITY - Updating Entity=4 CardID=HIDDEN_SECRET"), move(4, "SECRET")],
])
def test_unrevealed_cancelled_or_secret_plays_cannot_supply_public_names(events):
    adapter = replay(start(4), *events, END)
    assert not adapter.state.opponent_played_cards and not adapter.opponent_evidence()
    public = json.dumps(state_snapshot(adapter, LogModeAdapter()))
    assert not any(marker in public for marker in ("ENEMY_HIDDEN", "CANCELLED", "HIDDEN_SECRET"))


@pytest.mark.asyncio
async def test_public_reveal_survives_same_block_return_and_poll_boundaries(power):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())

    async def append(*lines):
        with power.open("ab") as stream:
            stream.write("".join(lines).encode())
        await logs.poll()
        assert not logs.adapter.parse_error
        snapshot = state_snapshot(logs.adapter, logs.modes)
        assert "PRIVATE_AFTER_RETURN" not in json.dumps(snapshot)
        return snapshot["live_tracker"]["opponent_played_counts"]

    assert await append(*opening(), *local_action(), start(4),
                        record("SHOW_ENTITY - Updating Entity=4 CardID=PUBLIC"),
                        record("    tag=ZONE value=PLAY")) == {}
    assert await append(start(4, "TRIGGER"), record("HIDE_ENTITY - Entity=4 tag=ZONE value=HAND"),
                        record("SHOW_ENTITY - Updating Entity=4 CardID=PRIVATE_AFTER_RETURN"), END) == {}
    assert await append(END) == {"PUBLIC": 1}
    assert await logs.poll() == 0
    assert logs.adapter.state.opponent_played_cards == ["PUBLIC"]
    assert logs.adapter.completed_steps == ["play:PUBLIC"]
    assert not logs.adapter.opponent_evidence()  # Its original source was not observed.
