"""Bind only on the local mulligan acknowledgement, never on the offers alone."""
import json

import pytest
from fastapi import HTTPException

from app.analysis_state import AnalysisTicket
from app.game import StreamingStateAdapter
from app.logs import LogModeAdapter
from app.routes_phase3a import state_snapshot
from test_live_logs import assert_no_odds, entity, local_action, record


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


def five_card_opening(*, turn=True, ready=True):
    return [
        record("CREATE_GAME"), record("GameEntity EntityID=1"),
        *([record("    tag=TURN value=1")] if turn else []),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=11]"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=2 lo=22]"),
        *([record("    tag=MULLIGAN_STATE value=INPUT")] if ready else []),
        *(line for i in range(6, 11) for line in entity(i, "", CONTROLLER=2, ZONE="HAND")),
        *entity(11, "PRIVATE_TEST", CONTROLLER=1, ZONE="HAND"),
    ]


def test_five_card_offer_needs_no_card_names_or_opponent_offer():
    adapter, modes = StreamingStateAdapter(), LogModeAdapter()
    adapter.tracker_only = True
    for line in [*five_card_opening(), record("TAG_CHANGE Entity=2 tag=FIRST_PLAYER value=1"),
                 *offer(2, 3, (6, 7, 8, 9, 10), 5)]:
        adapter.consume_power_line(line)
        assert adapter.awaiting_player and not adapter.state.hand
    adapter.consume_power_line(send(2))
    snapshot = state_snapshot(adapter, modes)
    assert not adapter.parse_error and not adapter.awaiting_player
    assert adapter.action_player == "unknown" and "PRIVATE_TEST" not in json.dumps(snapshot)
    assert snapshot["live_tracker"]["zone_counts"]["own_hand"] == 5
    assert_no_odds(snapshot["live_tracker"]["remaining_deck"])


@pytest.mark.parametrize("case", [
    "no_first", "own_first", "both_first", "revoked", "no_turn", "rollback", "no_input",
    "reentry", "mixed", "extra", "duplicate", "wrong_ack", "next_game",
])
def test_uncertain_five_card_opening_keeps_both_hands_private(case):
    adapter, modes = StreamingStateAdapter(), LogModeAdapter()
    adapter.tracker_only = True
    lines = five_card_opening(turn=case != "no_turn", ready=case != "no_input")
    if case not in ("no_first", "own_first"):
        lines.append(record("TAG_CHANGE Entity=2 tag=FIRST_PLAYER value=1"))
    if case in ("own_first", "both_first"):
        lines.append(record("TAG_CHANGE Entity=3 tag=FIRST_PLAYER value=1"))
    if case == "revoked":
        lines.append(record("TAG_CHANGE Entity=2 tag=FIRST_PLAYER value=0"))
    if case == "rollback":
        lines.extend(record(f"TAG_CHANGE Entity=1 tag=TURN value={n}") for n in (2, 1))
    if case == "reentry":
        lines.extend(record(f"TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value={s}") for s in ("DONE", "INPUT"))
    cards = (6, 7, 8, 9, 11 if case == "mixed" else 10)
    lines.extend(offer(2, 3, cards, 5))
    if case == "duplicate":
        lines.extend(offer(2, 3, cards, 5))
    if case == "extra":
        lines.extend(entity(12, "", CONTROLLER=2, ZONE="HAND"))
    if case == "next_game":
        lines.extend(five_card_opening())
    for line in [*lines, send(1 if case == "wrong_ack" else 2)]:
        adapter.consume_power_line(line)
        snapshot = state_snapshot(adapter, modes)
        assert not adapter.parse_error and adapter.awaiting_player
        assert not snapshot["hand"] and "PRIVATE_TEST" not in json.dumps(snapshot)
        assert all(n is None for n in snapshot["live_tracker"]["zone_counts"].values())


@pytest.mark.parametrize("starter", [
    [record("PlayerID=1, PlayerName=Twin#1111", "DebugPrintGame"),
     record("TAG_CHANGE Entity=Twin tag=FIRST_PLAYER value=1"),
     record("PlayerID=2, PlayerName=Twin#2222", "DebugPrintGame")],
    [record("TAG_CHANGE Entity=2 tag=FIRST_PLAYER value=1"),
     record("TAG_CHANGE Entity=Bravo tag=FIRST_PLAYER value=1"),
     record("PlayerID=2, PlayerName=Bravo", "DebugPrintGame")],
    [record("TAG_CHANGE Entity=[entityName=Alpha id=2 zone=PLAY zonePos=0 cardId= player=2] tag=FIRST_PLAYER value=1")],
])
def test_unverified_starter_never_authorizes_early_five_card_counts(starter):
    adapter, modes = StreamingStateAdapter(), LogModeAdapter()
    adapter.tracker_only = True
    for line in [*five_card_opening(), *starter, *offer(2, 3, (6, 7, 8, 9, 10), 5), send(2)]:
        adapter.consume_power_line(line)
        snapshot = state_snapshot(adapter, modes)
        assert not adapter.parse_error and adapter.awaiting_player
        assert not snapshot["hand"] and "PRIVATE_TEST" not in json.dumps(snapshot)
        assert all(n is None for n in snapshot["live_tracker"]["zone_counts"].values())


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


@pytest.mark.parametrize("intervening", [[], [send(99)], [send(2), send(99)]])
def test_old_ack_cannot_bind_an_opponent_reusing_the_same_choice_id(intervening):
    adapter, modes = ready_game()
    for line in [*offer(2, 3, (6, 7, 8)),
                 record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=DONE"),
                 record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=INPUT"),
                 *intervening, *offer(2, 2, (11, 12, 13, 14), 4), send(2)]:
        adapter.consume_power_line(line)
        assert "PRIVATE_TEST" not in json.dumps(state_snapshot(adapter, modes))
    assert adapter.awaiting_player and not adapter.parse_error and not adapter.state.hand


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


END_TURN = "option 0 type=END_TURN mainEntity="
DISABLED_POWER = "option 1 type=POWER mainEntity=6 error=REQ_ENOUGH_MANA errorParam=2"


def test_pass_only_opening_confirms_the_deck_without_authorizing_analysis():
    adapter, modes = ready_game()
    adapter.log_health = "live"
    for line in [
        *offer(2, 3, (6, 7, 8)), send(2),
        # Exchange LOCAL_8 for NEXT. A replacement is not a recent draw.
        record("TAG_CHANGE Entity=9 tag=ZONE value=HAND"),
        record("SHOW_ENTITY - Updating Entity=9 CardID=NEXT"),
        record("TAG_CHANGE Entity=8 tag=ZONE value=DECK"),
        record("TAG_CHANGE Entity=2 tag=MULLIGAN_STATE value=DONE"),
        record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=DONE"),
        record("id=2", "DebugPrintOptions"),
    ]:
        adapter.consume_power_line(line)
    before = state_snapshot(adapter, modes)
    assert_no_odds(before["live_tracker"]["remaining_deck"])
    assert not adapter.reference_ready
    for body in (END_TURN, DISABLED_POWER):
        adapter.consume_power_line(record(body, "DebugPrintOptions"))
        snapshot = state_snapshot(adapter, modes)
        assert snapshot["state_revision"] > before["state_revision"]
        assert snapshot["current_player"] == "unknown" and adapter.reference_ready
        assert "PRIVATE_TEST" not in json.dumps(snapshot)
        tracker = snapshot["live_tracker"]
        deck = tracker["remaining_deck"]
        assert deck["exact"] and deck["depleted"] == ["LOCAL_6", "LOCAL_7", "NEXT"]
        assert {c["card_id"]: c["next_draw"] for c in deck["cards"]} == {"LAST": 0.5, "LOCAL_8": 0.5}
        assert tracker["draw_odds"]["1"]["2"] == 1 and not tracker["recent_draws"]

    adapter.consume_power_line(record("TAG_CHANGE Entity=10 tag=ZONE value=HAND"))
    adapter.consume_power_line(record("SHOW_ENTITY - Updating Entity=10 CardID=LAST"))
    assert state_snapshot(adapter, modes)["live_tracker"]["recent_draws"] == [{"seq": 1, "card_id": "LAST"}]
    adapter.tracker_only = False
    with pytest.raises(HTTPException) as exc:
        AnalysisTicket.begin(adapter, state_snapshot(adapter, modes), None)
    assert exc.value.status_code == 409 and adapter.action_player == "unknown"
    for line in local_action():
        adapter.consume_power_line(line)
    assert adapter.action_player == "me"
    adapter.consume_power_line(record("CREATE_GAME"))
    fresh = state_snapshot(adapter, modes)["live_tracker"]
    assert_no_odds(fresh["remaining_deck"])
    assert not fresh["recent_draws"]


def test_end_turn_cannot_reuse_a_previous_mulligan_after_input_resumes():
    adapter, modes = ready_game()
    options = [record("id=2", "DebugPrintOptions"), record(END_TURN, "DebugPrintOptions")]
    done = record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=DONE")
    for line in [*offer(2, 3, (6, 7, 8)), send(2),
                 record("TAG_CHANGE Entity=2 tag=MULLIGAN_STATE value=DONE"), done, *options]:
        adapter.consume_power_line(line)
    assert state_snapshot(adapter, modes)["live_tracker"]["remaining_deck"]["exact"]
    for line in [record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=INPUT"), done, *options]:
        adapter.consume_power_line(line)
        assert_no_odds(state_snapshot(adapter, modes)["live_tracker"]["remaining_deck"])


@pytest.mark.parametrize("case", [
    "unbound", "no_ack", "opponent", "both_active", "waiting", "interrupted", "not_first",
    "disabled", "wrong_index", "nonempty_entity",
])
def test_end_turn_requires_a_fresh_local_opening_after_both_mulligans(case):
    adapter, modes = ready_game()
    adapter.log_health = "live"
    lines = offer(2, 3, (6, 7, 8))
    if case == "no_ack":
        lines.extend(local_action())  # Pre-DONE POWER alone does not acknowledge the offer.
    elif case != "unbound":
        lines.append(send(2))
    if case != "waiting":
        lines.append(record("TAG_CHANGE Entity=2 tag=MULLIGAN_STATE value=DONE"))
    lines.append(record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=DONE"))
    if case == "opponent":
        lines.append(record("TAG_CHANGE Entity=3 tag=CURRENT_PLAYER value=0"))
    if case in ("opponent", "both_active"):
        lines.append(record("TAG_CHANGE Entity=2 tag=CURRENT_PLAYER value=1"))
    lines.append(record("id=2", "DebugPrintOptions"))
    if case == "interrupted":
        lines.append(record("TAG_CHANGE Entity=3 tag=RESOURCES value=1"))
    if case == "not_first":
        lines.append(record(DISABLED_POWER, "DebugPrintOptions"))
    option = {
        "disabled": END_TURN + " error=REQ_YOUR_TURN errorParam=",
        "wrong_index": "option 1 type=END_TURN mainEntity=",
        "nonempty_entity": END_TURN + "6",
    }.get(case, END_TURN)
    for line in [*lines, record(option, "DebugPrintOptions")]:
        adapter.consume_power_line(line)
    snapshot = state_snapshot(adapter, modes)
    assert not adapter.parse_error and adapter.awaiting_player == (case == "unbound")
    assert not adapter.reference_ready and snapshot["current_player"] == "unknown"
    assert_no_odds(snapshot["live_tracker"]["remaining_deck"])
    assert "PRIVATE_TEST" not in json.dumps(snapshot)
