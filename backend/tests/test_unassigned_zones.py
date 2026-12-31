"""Partial native packets must not create precise counts, positions or ages."""
import json
from itertools import permutations

import pytest

from app.game import StreamingStateAdapter
from app.logs import LogModeAdapter
from app.routes_phase3a import state_snapshot
from test_deck_control import control, deal
from test_hand_arrivals import turn
from test_live_logs import assert_no_odds, entity, local_action, opening, record
from test_public_zone_counts import move, position


def snapshot(adapter, *lines, size=30):
    modes = LogModeAdapter()
    modes.state.decks.card_ids = [f"C{i}" for i in range(size)]
    for line in lines:
        adapter.consume_power_line(line)
    assert not adapter.parse_error
    adapter.sync_deck_size(modes.state.decks.card_ids)
    view = state_snapshot(adapter, modes)
    assert view["tracker_only"] and view["analysis_request_id"] is None
    assert "PRIVATE" not in json.dumps(view)
    return view


POSITIONS = [position(i, i - 59) for i in range(60, 63)]


@pytest.mark.parametrize("size", [30, 40])
@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("zone", ["HAND", "DECK"])
@pytest.mark.parametrize("owner", [None, 0, 99])
def test_first_unassigned_slot_invalidates_only_its_zone(size, late, zone, owner):
    adapter = StreamingStateAdapter()
    tags = {} if owner is None else {"CONTROLLER": owner}
    events = [*POSITIONS, *entity(100, "PRIVATE", ZONE=zone, **tags)]
    before = deal(adapter, size, events, late)
    tracker = before["live_tracker"]
    counts = tracker["zone_counts"]
    assert tracker["has_snapshot"] and tracker["turn_number"] == 3
    deck = tracker["remaining_deck"]
    if zone == "HAND":
        assert counts["own_hand"] is counts["opponent_hand"] is None
        assert tracker["held_cards"] == [] and not tracker["hand_order_known"]
        assert counts["own_deck"] == counts["opponent_deck"] == size - 3
        assert deck["exact"] and tracker["draw_odds"]
    else:
        assert counts["own_deck"] is counts["opponent_deck"] is None
        assert counts["own_hand"] == counts["opponent_hand"] == 3
        assert len(tracker["held_cards"]) == 3 and tracker["hand_order_known"]
        assert deck["deck_size"] is None and not tracker["draw_odds"]
        assert_no_odds(deck)
    after = snapshot(adapter, control(100, 1), size=size)
    assert after["state_revision"] > before["state_revision"]
    restored = after["live_tracker"]
    assert restored["zone_counts"] == {
        "own_hand": 3, "opponent_hand": 3 + (zone == "HAND"),
        "own_deck": size - 3, "opponent_deck": size - 3 + (zone == "DECK"),
    }
    assert restored["remaining_deck"]["exact"] and restored["draw_odds"]
    assert len(restored["held_cards"]) == restored["zone_counts"]["opponent_hand"]
    assert restored["hand_order_known"] == (zone == "DECK")


@pytest.mark.parametrize("zone", ["HAND", "DECK"])
def test_unassigned_slot_departure_without_an_owner_restores_projection(zone):
    adapter = StreamingStateAdapter()
    initial = deal(adapter, 30, POSITIONS, False)
    pending = snapshot(adapter, *entity(100, "PRIVATE", ZONE=zone))
    assert pending["state_revision"] > initial["state_revision"]
    assert pending["live_tracker"]["zone_counts"]["own_" + zone.lower()] is None
    restored = snapshot(adapter, move(100, "REMOVEDFROMGAME"))
    assert restored["state_revision"] > pending["state_revision"]
    for key in ("zone_counts", "hand_order_known", "held_cards", "remaining_deck", "draw_odds"):
        assert restored["live_tracker"][key] == initial["live_tracker"][key]


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("owner", [None, 0])
def test_late_controller_cannot_inherit_an_unassigned_hand_age_or_position(late, owner):
    adapter = StreamingStateAdapter()
    tags = {} if owner is None else {"CONTROLLER": owner}
    events = [*POSITIONS, *entity(100, "PRIVATE", ZONE="HAND", **tags), position(100, 4),
              turn(9), control(100, 1)]
    tracker = deal(adapter, 30, events, late)["live_tracker"]
    assert tracker["zone_counts"]["opponent_hand"] == 4
    assert not tracker["hand_order_known"]
    fresh = snapshot(adapter, position(100, 4))["live_tracker"]
    assert fresh["hand_order_known"]
    assert fresh["held_cards"][-1] == {"turns": 0, "source": "unknown"}
    assert snapshot(adapter, turn(10))["live_tracker"]["held_cards"][-1]["turns"] == 1


@pytest.mark.parametrize("late", [False, True])
def test_same_packet_position_before_controller_is_valid(late):
    adapter = StreamingStateAdapter()
    events = [*POSITIONS, *entity(100, "PRIVATE", ZONE="HAND", ZONE_POSITION=4, CONTROLLER=1)]
    tracker = deal(adapter, 30, events, late)["live_tracker"]
    assert tracker["hand_order_known"]
    assert tracker["held_cards"][-1] == {"turns": 0, "source": "unknown"}


def test_explicit_control_gap_breaks_the_previous_position():
    adapter = StreamingStateAdapter()
    current = deal(adapter, 30, POSITIONS, False)
    assert current["live_tracker"]["hand_order_known"]
    view = snapshot(adapter, control(60, 0), position(60, 1), turn(8), control(60, 1))
    assert not view["live_tracker"]["hand_order_known"]
    restored = snapshot(adapter, position(60, 1))
    assert restored["live_tracker"]["hand_order_known"]
    assert restored["live_tracker"]["held_cards"][0] == {"turns": 0, "source": "unknown"}


@pytest.mark.parametrize("owner", [None, 0])
def test_private_identity_before_an_ownership_gap_needs_a_fresh_reveal(owner):
    adapter = StreamingStateAdapter()
    tags = {} if owner is None else {"CONTROLLER": owner}
    deal(adapter, 30, entity(100, "PRIVATE", ZONE="HAND", **tags), False)
    view = snapshot(adapter, turn(9), control(100, 2))
    assert view["live_tracker"]["zone_counts"]["own_hand"] == 4
    assert sorted(view["hand"]) == ["C0", "C1", "C2"]
    fresh = snapshot(adapter, record("SHOW_ENTITY - Updating Entity=100 CardID=FRESH"))
    assert sorted(fresh["hand"]) == ["C0", "C1", "C2", "FRESH"]


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("zone", ["HAND", "DECK"])
def test_bare_move_then_late_control_cannot_reuse_a_private_identity(zone, late):
    adapter = StreamingStateAdapter()
    events = [*entity(100, "PRIVATE", ZONE=zone, CARDTYPE="MINION"), move(100, "PLAY"), control(100, 2)]
    view = deal(adapter, 30, events, late)
    assert not view["board"]


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("zone", ["HAND", "DECK"])
def test_removed_unknown_card_cannot_expose_an_old_identity_on_return(zone, late):
    adapter = StreamingStateAdapter()
    events = [*entity(100, "PRIVATE", ZONE=zone), move(100, "REMOVEDFROMGAME"), control(100, 2), move(100, "HAND")]
    assert sorted(deal(adapter, 30, events, late)["hand"]) == ["C0", "C1", "C2"]


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("fields", [["CONTROLLER value=2"], ["CONTROLLER value=2", "ZONE value=HAND"],
                                     ["ZONE value=HAND", "CONTROLLER value=2"]])
def test_fresh_show_can_confirm_the_owner_and_name_in_one_packet(late, fields):
    adapter = StreamingStateAdapter()
    events = [*entity(100, "PRIVATE", ZONE="HAND"), turn(9),
              record("SHOW_ENTITY - Updating Entity=100 CardID=FRESH"), *(record("    tag=" + f) for f in fields)]
    view = deal(adapter, 30, events, late)
    assert sorted(view["hand"]) == ["C0", "C1", "C2", "FRESH"]


@pytest.mark.parametrize("late", [False, True])
def test_repeated_zone_in_a_new_packet_does_not_reconfirm_position_or_age(late):
    adapter = StreamingStateAdapter()
    events = [*POSITIONS, *entity(100, "PRIVATE", ZONE="HAND", ZONE_POSITION=4), turn(9),
              record("SHOW_ENTITY - Updating Entity=100 CardID=PRIVATE"), record("    tag=ZONE value=HAND"),
              record("    tag=CONTROLLER value=1")]
    tracker = deal(adapter, 30, events, late)["live_tracker"]
    assert not tracker["hand_order_known"]
    restored = snapshot(adapter, position(100, 4))["live_tracker"]
    assert restored["held_cards"][-1] == {"turns": 0, "source": "unknown"}


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("owner", [None, 0])
@pytest.mark.parametrize("fields", list(permutations(["ZONE_POSITION value=4", "ZONE value=HAND", "CONTROLLER value=1"])))
def test_position_from_the_current_draw_packet_is_independent_of_tag_order(late, owner, fields):
    adapter = StreamingStateAdapter()
    tags = {} if owner is None else {"CONTROLLER": owner}
    events = [*POSITIONS, *entity(100, "PRIVATE", ZONE="DECK", **tags), turn(9),
              record("SHOW_ENTITY - Updating Entity=100 CardID=PRIVATE"), *(record("    tag=" + f) for f in fields)]
    tracker = deal(adapter, 30, events, late)["live_tracker"]
    assert tracker["hand_order_known"]
    assert tracker["held_cards"][-1] == {"turns": 0, "source": "deck", "arrival": 9}


@pytest.mark.parametrize("number", [None, 0])
@pytest.mark.parametrize("late", [False, True])
def test_observed_age_starts_at_first_confirmed_turn(number, late):
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    lines = opening()
    lines[2:3] = [] if number is None else [record("    tag=TURN value=0")]
    lines.extend([move(5, "HAND"), position(4, 1), position(5, 2)])
    lines.extend([turn(12), *local_action()] if late else [*local_action(), turn(12)])
    tracker = snapshot(adapter, *lines)["live_tracker"]
    assert tracker["held_cards"] == [{"turns": 0, "source": "unknown"}, {"turns": 0, "source": "deck"}]
    aged = snapshot(adapter, turn(13))["live_tracker"]
    assert [slot["turns"] for slot in aged["held_cards"]] == [1, 1]


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("reset", [[turn(0), turn(8)], [turn(8)]], ids=["missing", "rollback"])
def test_clock_discontinuity_restarts_observed_ages_without_retiming_arrivals(late, reset):
    adapter = StreamingStateAdapter()
    events = [*POSITIONS, turn(12), *reset]
    tracker = deal(adapter, 30, events, late)["live_tracker"]
    assert tracker["held_cards"] == [{"turns": 0, "source": "deck"}] * 3
    fresh = snapshot(adapter, turn(9), move(63, "HAND"), position(63, 4))["live_tracker"]
    assert fresh["held_cards"] == [{"turns": 1, "source": "deck"}] * 3 + [
        {"turns": 0, "source": "deck", "arrival": 9}
    ]
