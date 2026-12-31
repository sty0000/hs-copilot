"""Only a resolved public minion play can establish an early board stay."""
import json

import pytest

from app.game import StreamingStateAdapter
from app.logs import HearthstoneLogWatcher, LogModeAdapter
from app.logs.live import LiveLogs
from app.routes_phase3a import state_snapshot
from test_board_returns import hide
from test_confirmed_plays import END, move, start
from test_death_evidence import DEATHS
from test_deck_control import control
from test_early_plays import early_plays, show
from test_live_logs import entity, local_action, opening, power, record


def histories(events, *, late=True):
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    options = local_action()
    lines = [*opening(), *([] if late else options), *events, *options]
    for line in lines:
        adapter.consume_power_line(line)
        assert not adapter.parse_error
        snap = state_snapshot(adapter, LogModeAdapter())
        if adapter.awaiting_player:
            assert not snap["live_tracker"]["death_history"]
            assert not snap["live_tracker"]["return_history"]
        assert "PRIVATE" not in json.dumps(snap)
    assert not adapter.awaiting_player
    return snap["live_tracker"]


def minion(eid=4, name="FIRST"):
    return [start(eid), show(eid, name), record("    tag=CARDTYPE value=MINION"),
            move(eid, "PLAY"), END]


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["batch", "line", "partial", "repeat"])
@pytest.mark.parametrize("destination", ["HAND", "DECK", "GRAVEYARD"])
async def test_public_departure_keeps_its_turn_and_occurs_once(power, delivery, destination):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    logs.adapter.tracker_only = True
    death = destination == "GRAVEYARD"
    field = "death_history" if death else "return_history"
    departure = [DEATHS, move(4, destination), END] if death else [hide(4, destination)]
    prefix = [*early_plays(), *departure, record("TAG_CHANGE Entity=1 tag=TURN value=6")]
    for lines, bound in [(prefix, False), (local_action(), True)]:
        data = "".join(lines).encode()
        pieces = data.splitlines(keepends=True) if delivery == "line" else [data]
        if delivery == "partial":
            pieces = [data[:-4], data[-4:]]
        for i, chunk in enumerate(pieces):
            with power.open("ab") as f:
                f.write(chunk)
            await logs.poll()
            assert not logs.adapter.parse_error
            if delivery == "repeat":
                assert await logs.poll() == 0
            snap = state_snapshot(logs.adapter, logs.modes)
            assert "ENEMY_HIDDEN" not in json.dumps(snap)
            assert snap["tracker_only"] and snap["analysis_request_id"] is None
            if not bound or i < len(pieces) - 1:
                assert not snap["live_tracker"][field]
    event = dict(turn=5, side="opponent", card_id="FIRST")
    if not death:
        event["destination"] = destination
    assert snap["live_tracker"][field] == [event]
    assert snap["live_tracker"]["turn_number"] == 6
    assert len(snap["live_tracker"]["play_history"]) == 2


@pytest.mark.parametrize("late", [True, False])
def test_order_and_controller_are_frozen_before_a_later_reveal(late):
    events = [*minion(), *entity(8, "", CONTROLLER=1, ZONE="HAND"), *minion(8, "SECOND"),
              control(4, 2), DEATHS, move(4, "GRAVEYARD"), DEATHS, move(8, "GRAVEYARD"),
              END, END, control(4, 1), show(4, "LATER")]
    assert histories(events, late=late)["death_history"] == [
        dict(turn=3, side="me", card_id="FIRST"), dict(turn=3, side="opponent", card_id="SECOND")]


@pytest.mark.parametrize("destination", ["HAND", "DECK"])
@pytest.mark.parametrize("departure", [move, hide])
def test_concealed_identity_never_labels_a_return(departure, destination):
    events = [*minion(), show(4, "PRIVATE"), departure(4, destination)]
    live = histories(events)
    assert live["return_history"] == [dict(turn=3, side="opponent", card_id="FIRST", destination=destination)]


def test_repeated_entity_needs_a_new_confirmed_play():
    events = [*minion(), hide(4, "HAND"), move(4, "PLAY"), move(4, "HAND"),
              *minion(4, "SECOND"), hide(4, "DECK")]
    assert histories(events)["return_history"] == [
        dict(turn=3, side="opponent", card_id="FIRST", destination="HAND"),
        dict(turn=3, side="opponent", card_id="SECOND", destination="DECK")]


@pytest.mark.parametrize("events", [
    [start(4), move(4, "PLAY"), END],
    [*minion()[:-1]],
    [*minion(), record("CHANGE_ENTITY - Updating Entity=4 CardID=OTHER")],
    [*minion(), record("TAG_CHANGE Entity=4 tag=PENDING_TRANSFORM_TO_CARD value=2")],
    [*minion(), move(4, "SETASIDE"), move(4, "PLAY")],
    [*minion(), *opening(), move(4, "PLAY")],
])
def test_uncertain_or_old_board_does_not_supply_a_minion(events):
    assert not histories([*events, DEATHS, move(4, "GRAVEYARD"), END])["death_history"]


def test_implicit_death_close_does_not_publish_an_unfinished_wave():
    assert not histories([*minion(), DEATHS, move(4, "GRAVEYARD")])["death_history"]


@pytest.mark.parametrize("update", ["SHOW_ENTITY", "CHANGE_ENTITY"])
@pytest.mark.parametrize("zone", ["HAND", "DECK", "GRAVEYARD"])
@pytest.mark.parametrize("late", [True, False])
def test_current_public_name_is_distinct_from_played_name(update, zone, late):
    departure = [DEATHS, move(4, zone), END] if zone == "GRAVEYARD" else [hide(4, zone)]
    events = [*minion(), record(f"{update} - Updating Entity=4 CardID=NEW"),
              record("    tag=ZONE value=PLAY"), record("    tag=CARDTYPE value=MINION"),
              *departure]
    live = histories(events, late=late)
    assert live["play_history"] == [dict(turn=3, side="opponent", card_id="FIRST")]
    assert live["death_history"] + live["return_history"] == [
        dict(turn=3, side="opponent", card_id="NEW", **({} if zone == "GRAVEYARD" else {"destination": zone}))]
