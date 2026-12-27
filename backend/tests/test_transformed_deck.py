"""A replacement can share a name with another copy in the starting deck."""
import json

import pytest

from app.game import StreamingStateAdapter
from app.logs import LogModeAdapter
from app.routes_phase3a import state_snapshot
from test_live_logs import entity, local_action, power, record
from test_match_reference import append, code, match, read as reference, select
from test_public_zone_counts import move, opening, read


CHANGE = record("CHANGE_ENTITY - Updating Entity=7 CardID=B")


def game(events, late=False):
    adapter, modes = StreamingStateAdapter(), LogModeAdapter()
    adapter.tracker_only = True
    read(adapter, opening(2) + (events + local_action() if late else local_action() + events))
    modes.state.decks.card_ids = ["LOCAL", "A", "B"]
    adapter.sync_deck_size(modes.state.decks.card_ids)
    return adapter, modes


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("events", [
    [CHANGE],
    [record("TAG_CHANGE Entity=7 tag=TIMES_BEEN_TRANSFORMED value=1"),
     record("SHOW_ENTITY - Updating Entity=7 CardID=B")],
    [record("SHOW_ENTITY - Updating Entity=7 CardID=B"),
     record("    tag=TRANSFORMED_FROM_CARD value=1")],
    [record("CHANGE_ENTITY - Updating Entity=7 CardID=A"), CHANGE],
])
def test_replacement_cannot_identify_an_unseen_original(events, late):
    adapter, modes = game(events, late)
    for moves, size in [([], 2), ([move(7, "HAND")], 1), ([move(7, "DECK")], 2)]:
        read(adapter, moves)
        tracker = state_snapshot(adapter, modes)["live_tracker"]
        deck = tracker["remaining_deck"]
        assert tracker["zone_counts"]["own_deck"] == deck["deck_size"] == size
        assert not deck["exact"] and not deck["depleted"] and not tracker["draw_odds"]
        assert deck["unknown_original"] and not deck["cards"] and deck["known_remaining"] is None

    read(adapter, opening(2) + local_action())
    assert state_snapshot(adapter, modes)["live_tracker"]["remaining_deck"]["exact"]


@pytest.mark.parametrize("match", [30, 40], indirect=True)
def test_live_reference_pauses_on_a_late_transformation_tag(match, power):
    size = match.get("/api/deck/remaining").json()["deck_size"] + 3
    selected = select(match, code(size))
    assert selected["eligible"] and selected["cards"]
    append(match, power, record("SHOW_ENTITY - Updating Entity=9 CardID=C4"))
    before = reference(match)
    assert before["eligible"]
    append(match, power, record("    tag=TIMES_BEEN_TRANSFORMED value=1"))
    paused = reference(match)
    assert paused["state_revision"] > before["state_revision"]
    assert paused["active"] and not paused["eligible"] and not paused["cards"]
    assert "变形" in paused["reason"]
    assert not select(match, None)["active"]
    append(match, power, move(9, "HAND"))
    current = match.get("/api/deck/remaining").json()
    assert current["deck_size"] == len(selected["cards"]) - 1
    assert current["unknown_original"] and not current["exact"] and not current["cards"]


@pytest.mark.parametrize("identity", ["", " entity_id=7"])
def test_compact_replacement_never_identifies_the_original(identity):
    adapter, modes = StreamingStateAdapter(), LogModeAdapter()
    modes.state.decks.card_ids = ["A", "B"]
    adapter.sync_deck_size(modes.state.decks.card_ids)
    adapter.apply(f"DRAW{identity} card_id=B transformed=true")
    deck = state_snapshot(adapter, modes)["live_tracker"]["remaining_deck"]
    assert deck["deck_size"] == 1 and not deck["exact"] and not deck["cards"]


def test_anonymous_replacement_does_not_match_a_named_shuffled_copy():
    adapter, modes = StreamingStateAdapter(), LogModeAdapter()
    modes.state.decks.card_ids = ["A", "B"]
    adapter.sync_deck_size(modes.state.decks.card_ids)
    adapter.apply("DRAW entity_id=7 card_id=B")
    adapter.apply("SHUFFLE entity_id=7 card_id=B")
    adapter.apply("DRAW card_id=B transformed=true")
    deck = state_snapshot(adapter, modes)["live_tracker"]["remaining_deck"]
    assert deck["deck_size"] == 1 and not deck["exact"] and not deck["cards"]


@pytest.mark.parametrize("event,size", [("PLAY_CARD", 1), ("SHUFFLE", 2)])
def test_anonymous_hand_departure_matches_an_already_observed_replacement(event, size):
    adapter, modes = StreamingStateAdapter(), LogModeAdapter()
    modes.state.decks.card_ids = ["A", "B"]
    adapter.sync_deck_size(modes.state.decks.card_ids)
    adapter.apply("DRAW card_id=B transformed=true")
    adapter.apply(f"{event} card_id=B transformed=true")
    assert not adapter.parse_error and not adapter.state.hand
    deck = state_snapshot(adapter, modes)["live_tracker"]["remaining_deck"]
    assert deck["deck_size"] == size and not deck["exact"]


@pytest.mark.parametrize("late", [False, True])
def test_known_original_is_replaced_once_even_before_perspective_binding(late):
    adapter, modes = game([record("SHOW_ENTITY - Updating Entity=7 CardID=A"), CHANGE], late)
    for moves, size in [([], 2), ([move(7, "HAND")], 1), ([move(7, "DECK")], 2)]:
        read(adapter, moves)
        deck = state_snapshot(adapter, modes)["live_tracker"]["remaining_deck"]
        assert deck["exact"] and deck["deck_size"] == size
        row, = deck["cards"]
        assert (row["card_id"], row["remaining"], row["next_draw"]) == ("B", size, 1.0)


@pytest.mark.parametrize("replacement", [
    record("CHANGE_ENTITY - Updating Entity=7 CardID="),
    record("CHANGE_ENTITY - Updating Entity=7 CardID=UNKNOWN"),
    record("TAG_CHANGE Entity=7 tag=TIMES_BEEN_TRANSFORMED value=1"),
])
def test_known_original_does_not_supply_a_missing_replacement(replacement):
    adapter, modes = game([record("SHOW_ENTITY - Updating Entity=7 CardID=A"), replacement])
    tracker = state_snapshot(adapter, modes)["live_tracker"]
    assert tracker["zone_counts"]["own_deck"] == 2
    assert not tracker["remaining_deck"]["exact"] and not tracker["draw_odds"]
    read(adapter, [record("SHOW_ENTITY - Updating Entity=7 CardID=B")])
    deck = state_snapshot(adapter, modes)["live_tracker"]["remaining_deck"]
    assert deck["exact"] and deck["cards"][0]["remaining"] == 2


@pytest.mark.parametrize("in_hand", [True, False])
@pytest.mark.parametrize("name_first", [True, False])
def test_each_new_transformation_requires_its_own_identity(in_hand, name_first):
    first = record("TAG_CHANGE Entity=7 tag=TIMES_BEEN_TRANSFORMED value=1")
    adapter, modes = game([record("SHOW_ENTITY - Updating Entity=7 CardID=A")])
    if in_hand:
        read(adapter, [move(7, "HAND")])
    read(adapter, [CHANGE, first, first] if name_first else [first, CHANGE, first])
    if not in_hand:
        deck = state_snapshot(adapter, modes)["live_tracker"]["remaining_deck"]
        assert deck["exact"] and deck["cards"][0]["remaining"] == 2
    read(adapter, [record("TAG_CHANGE Entity=7 tag=TIMES_BEEN_TRANSFORMED value=2")])
    if in_hand:
        read(adapter, [move(7, "DECK")])
    tracker = state_snapshot(adapter, modes)["live_tracker"]
    assert tracker["zone_counts"]["own_deck"] == 2
    assert not tracker["remaining_deck"]["exact"] and not tracker["draw_odds"]
    read(adapter, [record("SHOW_ENTITY - Updating Entity=7 CardID=C")])
    deck = state_snapshot(adapter, modes)["live_tracker"]["remaining_deck"]
    assert deck["exact"] and {row["card_id"] for row in deck["cards"]} == {"B", "C"}


def test_repeated_reveal_between_change_and_count_cannot_forget_the_new_result():
    adapter, modes = game([
        record("SHOW_ENTITY - Updating Entity=7 CardID=A"), CHANGE,
        record("TAG_CHANGE Entity=7 tag=TIMES_BEEN_TRANSFORMED value=1"),
        record("CHANGE_ENTITY - Updating Entity=7 CardID=C"),
        record("SHOW_ENTITY - Updating Entity=7 CardID=C"),
        record("TAG_CHANGE Entity=7 tag=TIMES_BEEN_TRANSFORMED value=2"),
    ])
    deck = state_snapshot(adapter, modes)["live_tracker"]["remaining_deck"]
    assert deck["exact"] and {row["card_id"] for row in deck["cards"]} == {"B", "C"}


def test_late_creator_confirms_a_generated_card_not_a_missing_original():
    adapter, modes = game([])
    read(adapter, [*entity(77, "B", CONTROLLER=2, ZONE="DECK", TIMES_BEEN_TRANSFORMED=1),
                   record("    tag=CREATOR value=6")])
    deck = state_snapshot(adapter, modes)["live_tracker"]["remaining_deck"]
    assert deck["exact"] and deck["deck_size"] == 3
    assert {row["card_id"]: row["remaining"] for row in deck["cards"]} == {"A": 1, "B": 2}


def test_opponent_replacement_does_not_affect_our_list_or_reveal_a_name():
    snapshots = []
    for name in ("PRIVATE_X", "PRIVATE_Y"):
        adapter, modes = game([record(f"CHANGE_ENTITY - Updating Entity=10 CardID={name}"), move(10, "HAND")])
        snapshot = state_snapshot(adapter, modes)
        assert name not in json.dumps(snapshot)
        assert snapshot["live_tracker"]["remaining_deck"]["exact"]
        snapshot["live_tracker"].pop("elapsed_seconds")
        snapshots.append(snapshot)
    assert snapshots[0] == snapshots[1]
