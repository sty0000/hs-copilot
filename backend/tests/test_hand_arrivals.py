"""The time a public hand slot appeared is separate from its age and origin."""
import json

import pytest

from app.game import StreamingStateAdapter
from app.logs import LogModeAdapter
from app.routes_phase3a import state_snapshot
from test_live_logs import entity, local_action, opening, record
from test_mulligan_tracking import five_card_opening, offer, ready_game, send
from test_public_zone_counts import move, position


def turn(number):
    return record(f"TAG_CHANGE Entity=1 tag=TURN value={number}")


def mulligan(player, phase):
    return record(f"TAG_CHANGE Entity={player} tag=MULLIGAN_STATE value={phase}")


def held(game, *lines):
    adapter, modes = game
    for line in lines:
        adapter.consume_power_line(line)
    assert not adapter.parse_error and not adapter.awaiting_player
    snapshot = state_snapshot(adapter, modes)
    public = json.dumps(snapshot)
    assert not any(marker in public for marker in ("PRIVATE", "ENEMY_HIDDEN", "SECRET_DECK"))
    return snapshot["live_tracker"]["held_cards"]


def bind():
    return [*offer(2, 3, (6, 7, 8)), send(2)]


@pytest.mark.parametrize("early", [True, False])
def test_opening_freezes_replacements_at_opponent_done_even_before_local_ack(early):
    game = ready_game()
    replacement = [move(11, "DECK"), move(15, "HAND"), position(15, 1),
                   position(12, 2), position(13, 3), position(14, 4)]
    done = mulligan(2, "DONE")
    if early:
        slots = held(game, *replacement, done, *bind())
    else:
        before = held(game, *bind(), *replacement)
        assert len(before) == 4 and all("arrival" not in slot for slot in before)
        revision = game[0].sync_revision()
        slots = held(game, done)
        assert game[0].sync_revision() > revision
    assert slots == [{"turns": 0, "source": "deck", "arrival": "opening"}] + [
        {"turns": 0, "source": "unknown", "arrival": "opening"}
    ] * 3
    # A second DONE cannot retroactively mark an extra card as opening.
    slots = held(game, mulligan(3, "DONE"), move(11, "HAND"), position(11, 5), done, turn(4))
    assert [slot["arrival"] for slot in slots] == ["opening"] * 4 + [1]
    assert all(slot["turns"] == 3 for slot in slots)


def test_opening_excludes_generation_control_changes_and_board_returns():
    game = ready_game()
    slots = held(game, *bind(), record("TAG_CHANGE Entity=11 tag=CREATOR value=6"),
                 record("TAG_CHANGE Entity=12 tag=CONTROLLER value=2"),
                 record("TAG_CHANGE Entity=12 tag=CONTROLLER value=1"),
                 move(13, "PLAY"), move(13, "HAND"),
                 *(position(eid, eid - 10) for eid in range(11, 15)), mulligan(2, "DONE"))
    assert [slot.get("arrival") for slot in slots] == [None, None, None, "opening"]


def test_first_options_alone_do_not_verify_the_opening():
    game = ready_game()
    slots = held(game, mulligan(2, "DONE"), mulligan(3, "DONE"), *local_action())
    assert len(slots) == 4 and all("arrival" not in slot for slot in slots)


def test_opponent_done_without_a_prior_mulligan_phase_cannot_establish_opening():
    game = StreamingStateAdapter(), LogModeAdapter()
    slots = held(game, *five_card_opening(), record("TAG_CHANGE Entity=2 tag=FIRST_PLAYER value=1"),
                 *offer(2, 3, (6, 7, 8, 9, 10), 5), send(2), mulligan(2, "DONE"))
    assert slots == [{"turns": 0, "source": "unknown"}]


@pytest.mark.parametrize("phase", ["DEALING", "WAITING"])
def test_placeholder_during_input_but_opponent_resolved_during_replacement(phase):
    game = StreamingStateAdapter(), LogModeAdapter()
    slots = held(game, *five_card_opening(), record("TAG_CHANGE Entity=2 tag=FIRST_PLAYER value=1"),
                 mulligan("UNKNOWN HUMAN PLAYER", "INPUT"), *offer(2, 3, (6, 7, 8, 9, 10), 5), send(2),
                 mulligan(2, phase), mulligan(2, "DONE"))
    assert slots == [{"turns": 0, "source": "unknown", "arrival": "opening"}]
    # A later public origin tag can contradict the opening classification.
    assert held(game, record("TAG_CHANGE Entity=11 tag=CREATOR value=6")) == [
        {"turns": 0, "source": "generated"}
    ]


def test_default_turn_one_cannot_prove_opening_even_with_verified_choices():
    game = StreamingStateAdapter(), LogModeAdapter()
    slots = held(game, *five_card_opening(turn=False), move(9, "DECK"), move(10, "DECK"),
                 mulligan(2, "INPUT"), *bind(),
                 mulligan(2, "DONE"), mulligan(3, "DONE"))
    assert slots == [{"turns": 0, "source": "unknown"}]


@pytest.mark.parametrize("invalidate", [mulligan(2, "INPUT"), turn(1), turn(0)],
                         ids=["new-mulligan", "rollback", "turn-zero"])
def test_rollback_or_new_mulligan_invalidates_both_kinds_of_time(invalidate):
    game = ready_game()
    slots = held(game, *bind(), mulligan(2, "DONE"), mulligan(3, "DONE"), turn(3), move(15, "HAND"))
    assert {slot["arrival"] for slot in slots} == {"opening", 3}
    slots = held(game, invalidate, turn(4))
    assert len(slots) == 5 and all("arrival" not in slot for slot in slots)


@pytest.mark.parametrize("phase", ["INPUT", "DEALING", "WAITING", "REFRESHING", "PREREFRESHING"])
def test_a_second_mulligan_is_not_a_regular_draw_even_after_the_first_turn(phase):
    game = ready_game()
    slots = held(game, *bind(), mulligan(2, "DONE"), mulligan(3, "DONE"), turn(3),
                 mulligan(2, phase), move(15, "HAND"), mulligan(2, "DONE"))
    assert len(slots) == 5 and all("arrival" not in slot for slot in slots)
    slots = held(game, move(15, "DECK"), turn(4), move(15, "HAND"))
    assert [slot.get("arrival") for slot in slots].count(4) == 1


@pytest.mark.parametrize("number", [None, 0, 1])
def test_first_seen_hand_and_unconfirmed_turns_do_not_prove_arrival(number):
    game = StreamingStateAdapter(), LogModeAdapter()
    lines = opening()
    lines[2:3] = [] if number is None else [record(f"    tag=TURN value={number}")]
    slots = held(game, *lines, *local_action(), move(5, "HAND"), turn(3),
                 *entity(7, "PRIVATE", ZONE="HAND", CONTROLLER=1, CREATOR=6))
    assert len(slots) == 3 and all("arrival" not in slot for slot in slots)
    assert {slot["source"] for slot in slots} == {"unknown", "deck", "generated"}


def test_repeat_hand_and_late_private_packets_do_not_retime_a_draw():
    game = StreamingStateAdapter(), LogModeAdapter()
    slots = held(game, *opening(), move(5, "HAND"), *local_action(), turn(5), move(5, "HAND"),
                 record("SHOW_ENTITY - Updating Entity=5 CardID=PRIVATE"),
                 record("    tag=CREATOR value=6"), position(4, 2), position(5, 1))
    assert slots == [{"turns": 2, "source": "deck", "arrival": 3}, {"turns": 2, "source": "unknown"}]
    slots = held(game, move(5, "PLAY"), turn(6), move(5, "HAND"), position(5, 1))
    assert slots[0] == {"turns": 0, "source": "returned", "arrival": 6}
    slots = held(game, turn(7), record("TAG_CHANGE Entity=5 tag=CONTROLLER value=2"),
                 record("TAG_CHANGE Entity=5 tag=CONTROLLER value=1"))
    assert len(slots) == 2 and all("arrival" not in slot for slot in slots)


def test_new_game_cannot_reuse_an_old_slot_time():
    game = StreamingStateAdapter(), LogModeAdapter()
    assert held(game, *opening(), *local_action(), move(4, "PLAY"), move(4, "HAND")) == [
        {"turns": 0, "source": "returned", "arrival": 3}
    ]
    assert held(game, *opening(), *local_action()) == [{"turns": 0, "source": "unknown"}]
