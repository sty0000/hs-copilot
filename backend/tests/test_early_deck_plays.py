"""A settled friendly play consumes its original deck copy exactly once."""
import pytest

from app.game import StreamingStateAdapter
from test_board_returns import hide
from test_confirmed_plays import END, move, start
from test_deck_control import deal, reference
from test_graveyard_moves import show
from test_live_logs import assert_no_odds, entity, record


def play(eid, card, kind="MINION"):
    zone = "PLAY" if kind == "MINION" else "GRAVEYARD"
    return [start(eid), *show(eid, card, f"CARDTYPE value={kind}", f"ZONE value={zone}"), END]


def check_deck(adapter, tracker, size, exhausted):
    deck = tracker["remaining_deck"]
    n = size - len(exhausted)
    assert tracker["zone_counts"]["own_deck"] == deck["deck_size"] == n
    assert deck["known_remaining"] == n
    assert deck["exact"] and set(deck["depleted"]) == exhausted
    expected = {f"C{i}": 1 for i in range(size) if f"C{i}" not in exhausted}
    for rows in (deck["cards"], reference(adapter, size)):
        assert {r["card_id"]: r["remaining"] for r in rows} == expected
    assert all(r["next_draw"] == pytest.approx(1 / n)
               and r["within_draws"] == pytest.approx(3 / n) for r in deck["cards"])


@pytest.mark.parametrize("size", [30, 40])
@pytest.mark.parametrize("kind", ["SPELL", "MINION"])
@pytest.mark.parametrize("late", [False, True])
def test_confirmed_play_preserves_the_drawn_copy(size, kind, late):
    adapter = StreamingStateAdapter()
    live = deal(adapter, size, play(7, "C1", kind), late, "PRIVATE")["live_tracker"]
    assert live["zone_counts"]["own_hand"] == 2
    assert live["play_history"] == [dict(turn=3, side="me", card_id="C1")]
    assert not live["recent_draws"] and not live["graveyard_history"]
    check_deck(adapter, live, size, {"C0", "C1", "C2"})


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("draw", [
    show(9, "C3", "ZONE value=HAND"),
    [*show(9, "C3"), move(9, "HAND")],
])
def test_draw_revealed_before_hand_entry_also_counts_once(draw, late):
    adapter = StreamingStateAdapter()
    live = deal(adapter, 30, [*draw, *play(9, "C3")], late)["live_tracker"]
    check_deck(adapter, live, 30, {"C0", "C1", "C2", "C3"})


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("events", [
    [*entity(110, "C3", CONTROLLER=2, ZONE="HAND", CREATOR=6), *play(110, "C3")],
    play(61, "C3"),
    [record("CHANGE_ENTITY - Updating Entity=7 CardID=C3"), *play(7, "C3")],
    [*play(7, "C1"), move(7, "HAND"), *play(7, "C1")],
])
def test_played_name_is_not_an_extra_deck_loss(events, late):
    adapter = StreamingStateAdapter()
    live = deal(adapter, 30, events, late, "PRIVATE")["live_tracker"]
    check_deck(adapter, live, 30, {"C0", "C1", "C2"})


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("leave", [move, hide])
def test_played_copy_returned_to_deck_is_available_again(late, leave):
    adapter = StreamingStateAdapter()
    live = deal(adapter, 30, [*play(7, "C1"), leave(7, "DECK")], late)["live_tracker"]
    check_deck(adapter, live, 30, {"C0", "C2"})
    if late and leave is hide:
        assert adapter.instances.cards[7].card_id is None


@pytest.mark.parametrize("late", [False, True])
def test_play_after_unidentified_draw_and_change_cannot_recover_the_original(late):
    adapter = StreamingStateAdapter()
    events = [move(9, "HAND"), record("CHANGE_ENTITY - Updating Entity=9 CardID=C4"),
              *play(9, "C4", "SPELL")]
    live = deal(adapter, 30, events, late)["live_tracker"]
    assert live["zone_counts"]["own_deck"] == 26
    assert_no_odds(live["remaining_deck"])
    assert not live["draw_odds"]
    with pytest.raises(ValueError):
        reference(adapter, 30)


@pytest.mark.parametrize("kind", ["SPELL", "MINION", "LOCATION", "WEAPON"])
@pytest.mark.parametrize("late", [False, True])
def test_known_friendly_draw_needs_no_second_show_at_play(kind, late):
    events = [*show(9, "C3", f"CARDTYPE value={kind}", "ZONE value=HAND"),
              start(9), move(9, "PLAY")]
    if kind == "SPELL":
        events.append(move(9, "GRAVEYARD"))
    events.append(END)
    adapter = StreamingStateAdapter()
    live = deal(adapter, 30, events, late, "PRIVATE")["live_tracker"]
    check_deck(adapter, live, 30, {"C0", "C1", "C2", "C3"})
    assert live["play_history"] == [dict(turn=3, side="me", card_id="C3")]


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("returned", [False, True])
def test_generated_deck_copy_stays_generated_when_creator_is_cleared(late, returned):
    adapter = StreamingStateAdapter()
    events = [*entity(110, "C3", CONTROLLER=2, ZONE="DECK", CREATOR=6),
              record("TAG_CHANGE Entity=110 tag=CREATOR value=0"),
              move(110, "HAND"), *show(110, "C3"), *play(110, "C3")]
    if returned:
        events.extend([move(110, "HAND"), *show(110, "C3")])
    live = deal(adapter, 30, events, late)["live_tracker"]
    check_deck(adapter, live, 30, {"C0", "C1", "C2"})


@pytest.mark.parametrize("dest", ["HAND", "DECK", "GRAVEYARD"])
@pytest.mark.parametrize("opponent", [True, False])
def test_previous_draw_reveal_is_local_only_even_after_the_card_leaves_play(dest, opponent):
    eid, card = (63, "PRIVATE") if opponent else (9, "C3")
    events = [*show(eid, card, "CARDTYPE value=MINION", "ZONE value=HAND"),
              start(eid), move(eid, "PLAY"), END]
    if dest == "GRAVEYARD":
        events.extend([start(1, "DEATHS"), move(eid, dest), END])
    else:
        events.append(hide(eid, dest))
    live = deal(StreamingStateAdapter(), 30, events, True)["live_tracker"]
    expected = dict(turn=3, side="me", card_id="C3")
    assert live["play_history"] == ([] if opponent else [expected])
    if dest != "GRAVEYARD":
        expected = dict(expected, destination=dest)
    assert live["death_history"] + live["return_history"] == ([] if opponent else [expected])


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("update", ["SHOW_ENTITY", "CHANGE_ENTITY"])
@pytest.mark.parametrize("dest", ["HAND", "DECK", "GRAVEYARD"])
def test_local_only_draw_changes_on_board_before_departure(late, update, dest):
    events = [*show(9, "C3", "CARDTYPE value=MINION", "ZONE value=HAND"),
              start(9), move(9, "PLAY"), END,
              record(f"{update} - Updating Entity=9 CardID=NEW"),
              record("    tag=ZONE value=PLAY"), record("    tag=CARDTYPE value=MINION")]
    if dest == "GRAVEYARD":
        events.extend([start(1, "DEATHS"), move(9, dest), END])
    else:
        events.append(hide(9, dest))
    live = deal(StreamingStateAdapter(), 30, events, late)["live_tracker"]
    assert live["play_history"] == [dict(turn=3, side="me", card_id="C3")]
    departure = dict(turn=3, side="me", card_id="NEW")
    if dest != "GRAVEYARD":
        departure["destination"] = dest
    assert live["death_history"] + live["return_history"] == [departure]


@pytest.mark.parametrize("update", ["SHOW_ENTITY", "CHANGE_ENTITY"])
def test_changed_copy_hidden_on_return_is_not_the_original_deck_card(update):
    adapter = StreamingStateAdapter()
    events = [*play(7, "C1"), record(f"{update} - Updating Entity=7 CardID=NEW"),
              record("    tag=ZONE value=PLAY"), record("    tag=CARDTYPE value=MINION"),
              record("TAG_CHANGE Entity=7 tag=ATK value=5"), hide(7, "DECK")]
    live = deal(adapter, 30, events, True)["live_tracker"]
    assert live["return_history"] == [dict(turn=3, side="me", card_id="NEW", destination="DECK")]
    assert live["zone_counts"]["own_deck"] == 28
    assert adapter.instances.cards[7].card_id is None
    assert_no_odds(live["remaining_deck"])
    assert not live["draw_odds"]
