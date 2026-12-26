"""Bind only on the local mulligan acknowledgement, never on the offers alone."""
import json

import pytest

from app.game import StreamingStateAdapter
from app.logs import LogModeAdapter
from app.routes_phase3a import state_snapshot
from test_live_logs import entity, local_action, record


def offer(number, player, choices, maximum=3):
    method = "DebugPrintEntityChoices"
    return [
        record(f"id={number} Player={player} TaskList=1 ChoiceType=MULLIGAN CountMin=0 CountMax={maximum}", method),
        *(record(f"Entities[{index}]=[entityName=Card id={eid} zone=HAND]", method)
          for index, eid in enumerate(choices)),
    ]


def ready_game():
    adapter = StreamingStateAdapter()
    modes = LogModeAdapter()
    modes.state.decks.card_ids = ["LOCAL_6", "LOCAL_7", "LOCAL_8", "NEXT", "LAST"]
    adapter.tracker_only = True
    for line in [
        record("CREATE_GAME"), record("GameEntity EntityID=1"), record("    tag=TURN value=1"),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=11]"),
        record("    tag=MULLIGAN_STATE value=INPUT"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=2 lo=22]"),
        record("    tag=MULLIGAN_STATE value=INPUT"), record("    tag=CURRENT_PLAYER value=1"),
        *(line for i in range(6, 9) for line in entity(i, f"LOCAL_{i}", CONTROLLER=2, ZONE="HAND")),
        *entity(9, "", CONTROLLER=2, ZONE="DECK"), *entity(10, "", CONTROLLER=2, ZONE="DECK"),
        *(line for i in range(11, 15) for line in entity(i, "PRIVATE_TEST", CONTROLLER=1, ZONE="HAND")),
        *entity(15, "PRIVATE_TEST", CONTROLLER=1, ZONE="DECK"),
        *offer(1, 2, (11, 12, 13, 14), 4),
    ]:
        adapter.consume_power_line(line)
    adapter.sync_deck_size(modes.state.decks.card_ids)
    return adapter, modes


def send(number):
    return record(f"id={number} ChoiceType=MULLIGAN", "SendChoices")


def test_send_choices_matches_only_our_offer_before_the_first_action():
    adapter, modes = ready_game()
    for line in offer(2, 3, (6, 7, 8)):
        adapter.consume_power_line(line)
        assert adapter.awaiting_player and not adapter.state.hand
    adapter.consume_power_line(send(2))
    snapshot = state_snapshot(adapter, modes)
    assert "PRIVATE_TEST" not in json.dumps(snapshot)
    assert not adapter.awaiting_player and set(snapshot["hand"]) == {"LOCAL_6", "LOCAL_7", "LOCAL_8"}
    tracker = snapshot["live_tracker"]
    assert tracker["zone_counts"] == {"own_deck": 2, "own_hand": 3, "opponent_deck": 1, "opponent_hand": 4}
    assert not tracker["remaining_deck"]["exact"] and snapshot["current_player"] == "unknown"
    for line in [*local_action(), record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=DONE"),
                 record("id=2", "DebugPrintOptions"),
                 record("option 1 type=POWER mainEntity=999", "DebugPrintOptions")]:
        adapter.consume_power_line(line)
        assert not state_snapshot(adapter, modes)["live_tracker"]["remaining_deck"]["exact"]
        assert adapter.action_player == "unknown"
    for line in local_action():
        adapter.consume_power_line(line)
    snapshot = state_snapshot(adapter, modes)
    assert snapshot["live_tracker"]["remaining_deck"]["exact"]
    assert snapshot["current_player"] == "me"


@pytest.mark.parametrize("choice", [
    [], offer(2, 3, (6, 7)), offer(2, 3, (6, 7, 7)), offer(2, 2, (6, 7, 8)),
    offer(2, 3, (6, 7, 11)), offer(2, 3, (6, 7, 9)), offer(2, 3, (6, 7, 80)),
    offer(2, 3, (6, 7, 8)) * 2,
    [*offer(2, 3, (6, 7, 8)), record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=DONE")],
    [*offer(2, 3, (6, 7, 8)), record("CREATE_GAME")],
])
def test_incomplete_stale_or_ambiguous_choice_cannot_select_a_side(choice):
    adapter, modes = ready_game()
    for line in [*choice, send(2)]:
        adapter.consume_power_line(line)
    assert not adapter.parse_error
    assert adapter.awaiting_player and not adapter.state.hand
    snapshot = state_snapshot(adapter, modes)
    assert "PRIVATE_TEST" not in json.dumps(snapshot)
    assert all(n is None for n in snapshot["live_tracker"]["zone_counts"].values())
    assert not snapshot["live_tracker"]["remaining_deck"]["exact"]


def test_mulligan_perspective_cannot_override_a_conflicting_local_action():
    adapter, modes = ready_game()
    for line in [*offer(2, 3, (6, 7, 8)), send(2), record("id=1", "DebugPrintOptions"),
                 record("option 1 type=POWER mainEntity=11", "DebugPrintOptions")]:
        adapter.consume_power_line(line)
    assert adapter.parse_error and not adapter.state.hand
    assert "PRIVATE_TEST" not in json.dumps(state_snapshot(adapter, modes))


@pytest.mark.parametrize("ack", [[], [send(99)]])
@pytest.mark.parametrize("phase", ["INPUT", "DEALING", "WAITING", "REFRESHING", "PREREFRESHING"])
def test_early_options_cannot_skip_an_unfinished_mulligan(ack, phase):
    adapter, modes = ready_game()
    for line in [*offer(2, 3, (6, 7, 8)), *ack,
                 record(f"TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value={phase}"), *local_action()]:
        adapter.consume_power_line(line)
    assert not adapter.awaiting_player and not adapter.parse_error
    for line in [record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=DONE"),
                 record("id=2", "DebugPrintOptions"),
                 record("option 1 type=POWER mainEntity=999", "DebugPrintOptions"),
                 record("option 2 type=POWER mainEntity=6 error=REQ_YOUR_TURN errorParam=", "DebugPrintOptions")]:
        assert adapter.action_player == "unknown"
        assert not state_snapshot(adapter, modes)["live_tracker"]["remaining_deck"]["exact"]
        adapter.consume_power_line(line)
    assert not adapter.parse_error and adapter.action_player == "unknown"
    for line in local_action():
        adapter.consume_power_line(line)
    assert adapter.action_player == "me" and state_snapshot(adapter, modes)["live_tracker"]["remaining_deck"]["exact"]
