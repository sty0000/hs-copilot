"""A control change cannot retroactively change which starting deck supplied a card."""
import json
from types import SimpleNamespace

import pytest

from app.deck.reference import _blocked, _project
from app.game import StreamingStateAdapter
from app.logs import HearthstoneLogWatcher, LogModeAdapter
from app.logs.live import LiveLogs
from app.routes_phase3a import state_snapshot
from test_live_logs import assert_no_odds, entity, local_action, power, record
from test_tracker_roundtrip import draw, move


def control(eid, player):
    return record(f"TAG_CHANGE Entity={eid} tag=CONTROLLER value={player}")


def opening(size, hidden):
    lines = [
        record("CREATE_GAME"), record("GameEntity EntityID=1"), record("    tag=TURN value=3"),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=11]"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=2 lo=22]"),
    ]
    for i in range(size):
        lines.extend(entity(6 + i, "", CONTROLLER=2, ZONE="DECK"))
        lines.extend(entity(60 + i, hidden, CONTROLLER=1, ZONE="DECK"))
    for i in range(3):
        lines.extend(draw(6 + i))
        lines.append(move(60 + i, "HAND"))
    return lines


def deal(adapter, size, events, late, hidden=""):
    modes = LogModeAdapter()
    modes.state.decks.card_ids = [f"C{i}" for i in range(size)]
    lines = opening(size, hidden)
    lines.extend(events + local_action() if late else local_action() + events)
    adapter.tracker_only = True
    for line in lines:
        adapter.apply(line)
    assert not adapter.parse_error
    adapter.sync_deck_size(modes.state.decks.card_ids)
    snapshot = state_snapshot(adapter, modes)
    assert snapshot["tracker_only"] and snapshot["analysis_request_id"] is None
    assert "PRIVATE" not in json.dumps(snapshot)
    snapshot["live_tracker"].pop("elapsed_seconds")
    return snapshot


def reference(adapter, size):
    store = SimpleNamespace(resolve_deck_ids=lambda ids: [f"C{i - 1}" for i in ids],
                            get_card_labels=lambda _: {})
    return _project(adapter, store, [(i + 1, f"C{i}") for i in range(size)])


@pytest.mark.parametrize("size", [30, 40])
@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("events,delta", [
    ([control(9, 1), control(63, 2)], 0),
    ([control(63, 2), control(9, 1)], 0),
    ([control(9, 1)], -1),
    ([control(63, 2)], 1),
])
def test_unknown_deck_transfer_preserves_counts_but_not_odds(size, late, events, delta):
    snapshots = []
    for hidden in ("", "PRIVATE"):
        adapter = StreamingStateAdapter()
        snapshot = deal(adapter, size, events, late, hidden)
        tracker = snapshot["live_tracker"]
        assert tracker["zone_counts"] == {
            "own_hand": 3, "opponent_hand": 3,
            "own_deck": size - 3 + delta, "opponent_deck": size - 3 - delta,
        }
        assert tracker["remaining_deck"]["deck_size"] == size - 3 + delta
        assert_no_odds(tracker["remaining_deck"])
        assert not tracker["draw_odds"]
        with pytest.raises(ValueError):
            reference(adapter, size)
        snapshots.append(snapshot)
    assert snapshots[0] == snapshots[1]


@pytest.mark.parametrize("size", [30, 40])
@pytest.mark.parametrize("late", [False, True])
def test_swapped_hand_copy_does_not_consume_its_namesake_in_our_deck(size, late):
    events = [control(8, 1), control(62, 2), record("SHOW_ENTITY - Updating Entity=62 CardID=C3")]
    snapshots = []
    for hidden in ("", "PRIVATE"):
        adapter = StreamingStateAdapter()
        snapshot = deal(adapter, size, events, late, hidden)
        assert sorted(snapshot["hand"]) == ["C0", "C1", "C3"]
        deck = snapshot["live_tracker"]["remaining_deck"]
        assert deck["exact"] and deck["deck_size"] == size - 3
        assert deck["depleted"] == ["C0", "C1", "C2"]
        expected = {f"C{i}": 1 for i in range(3, size)}
        for rows in (deck["cards"], reference(adapter, size)):
            assert {row["card_id"]: row["remaining"] for row in rows} == expected
        snapshots.append(snapshot)
    assert snapshots[0] == snapshots[1]


def test_returned_control_and_new_game_restore_a_complete_list():
    adapter = StreamingStateAdapter()
    returned = deal(adapter, 30, [control(9, 1), control(9, 2)], late=True)
    assert returned["live_tracker"]["remaining_deck"]["exact"]
    transferred = deal(adapter, 30, [control(63, 2)], late=True)
    assert_no_odds(transferred["live_tracker"]["remaining_deck"])
    fresh = deal(adapter, 30, [], late=True)["live_tracker"]["remaining_deck"]
    assert fresh["exact"] and fresh["depleted"] == ["C0", "C1", "C2"]


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("eid,zone", [(8, "hand"), (9, "deck")])
def test_unassigned_slot_cannot_count_for_either_player_until_resolved(late, eid, zone):
    adapter = StreamingStateAdapter()
    tracker = deal(adapter, 30, [control(eid, 0)], late)["live_tracker"]
    counts = tracker["zone_counts"]
    assert counts["own_" + zone] is counts["opponent_" + zone] is None
    assert tracker["has_snapshot"] and tracker["turn_number"] == 3
    assert adapter.counters.snapshot(adapter)["elapsed_seconds"] is not None
    if zone == "deck":
        assert counts["own_hand"] == 3
        assert tracker["remaining_deck"]["deck_size"] is None and not tracker["draw_odds"]
    else:
        assert counts["own_deck"] == 27
        assert tracker["remaining_deck"]["exact"] and tracker["draw_odds"]
    adapter.apply(control(eid, 1))
    resolved = adapter.zone_counts()
    assert resolved["own_hand"] == 3 - (zone == "hand")
    assert resolved["own_deck"] == 27 - (zone == "deck")


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("events", [
    [record("HIDE_ENTITY - Entity=8 tag=ZONE value=HAND"), control(8, 1)],
    [record("SHOW_ENTITY - Updating Entity=8 CardID=C5"), control(8, 1)],
    [record("SHOW_ENTITY - Updating Entity=8 CardID=C3"), record("    tag=CONTROLLER value=1")],
    [record("CHANGE_ENTITY - Updating Entity=8 CardID=C3"), control(8, 1)],
    [control(8, 1), record("CHANGE_ENTITY - Updating Entity=8 CardID=PRIVATE")],
    [control(8, 1), control(8, 2), control(8, 1)],
])
def test_first_friendly_name_survives_replacement_or_repeated_transfer(late, events):
    deck = deal(StreamingStateAdapter(), 30, events, late)["live_tracker"]["remaining_deck"]
    assert deck["exact"] and deck["depleted"] == ["C0", "C1", "C2"]


@pytest.mark.parametrize("late", [False, True])
def test_rejected_show_cannot_identify_an_unknown_outgoing_original(late):
    events = [record("SHOW_ENTITY - Updating Entity=9 CardID=C5"),
              record("    tag=CONTROLLER value=1")]
    adapter = StreamingStateAdapter()
    tracker = deal(adapter, 30, events, late)["live_tracker"]
    assert tracker["zone_counts"]["own_deck"] == 26
    assert not tracker["remaining_deck"]["exact"] and not tracker["draw_odds"]
    assert not tracker["remaining_deck"]["cards"]
    with pytest.raises(ValueError):
        reference(adapter, 30)


@pytest.mark.parametrize("late", [False, True])
def test_returning_an_unchanged_shuffled_original_restores_the_copy_without_a_reveal(late):
    adapter = StreamingStateAdapter()
    tracker = deal(adapter, 30, [move(8, "DECK"), control(8, 1), control(8, 2)], late)["live_tracker"]
    deck = tracker["remaining_deck"]
    assert deck["exact"] and deck["deck_size"] == deck["known_remaining"] == 28
    assert deck["depleted"] == ["C0", "C1"] and tracker["draw_odds"]
    assert not adapter.instances.cards[8].card_id
    assert any(c["card_id"] == "C2" for c in reference(adapter, 30))


@pytest.mark.parametrize("late", [False, True])
def test_returning_a_transformed_copy_cannot_restore_the_old_identity(late):
    events = [move(8, "DECK"), control(8, 1),
              record("CHANGE_ENTITY - Updating Entity=8 CardID=PRIVATE"), control(8, 2)]
    tracker = deal(StreamingStateAdapter(), 30, events, late)["live_tracker"]
    deck = tracker["remaining_deck"]
    assert not deck["exact"] and deck["deck_size"] == 28
    assert not tracker["draw_odds"] and not deck["cards"]


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["batch", "line", "repeat", "partial"])
async def test_live_ownership_changes_pause_and_restore_both_deck_views(power, delivery):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    logs.adapter.tracker_only = True
    power.with_name("Decks.log").write_text(
        "selectedDeckId=demo DeckSize=30\n" + "".join(f"CardID=C{i}\n" for i in range(30)),
        encoding="utf-8",
    )

    async def feed(lines):
        chunks = lines if delivery == "line" else ["".join(lines)]
        if delivery == "partial":
            # Pause in the second control record, before the final value arrives.
            split = chunks[0].rindex("tag=CONTROLLER") + len("tag=CONT")
            chunks = [chunks[0][:split], chunks[0][split:]]
        for chunk in chunks:
            with power.open("ab") as stream:
                stream.write(chunk.encode())
            await logs.poll()
            assert logs.status()["status"] != "error"
            snapshot = state_snapshot(logs.adapter, logs.modes)
            assert "PRIVATE" not in json.dumps(snapshot)
            assert snapshot["tracker_only"] and snapshot["analysis_request_id"] is None
            if delivery == "repeat":
                assert await logs.poll() == 0
                assert logs.adapter.sync_revision() == snapshot["state_revision"]
        return snapshot["live_tracker"]

    paused = await feed([*opening(30, "PRIVATE"), control(9, 1), control(63, 2), *local_action()])
    deck = paused["remaining_deck"]
    assert paused["zone_counts"] == {"own_hand": 3, "opponent_hand": 3, "own_deck": 27, "opponent_deck": 27}
    assert deck["deck_size"] == 27 and deck["unknown_transfer"] is True
    assert deck["cards"] == [] and deck["depleted"] == [] and deck["known_remaining"] is None
    assert_no_odds(deck)
    assert not paused["draw_odds"]
    assert logs.adapter.reference_ready and _blocked(logs.adapter)
    with pytest.raises(ValueError):
        reference(logs.adapter, 30)

    restored = await feed([control(9, 2), control(63, 1)])
    deck = restored["remaining_deck"]
    assert restored["zone_counts"] == paused["zone_counts"]
    assert not deck.get("unknown_transfer") and deck["exact"] and deck["known_remaining"] == 27
    assert deck["depleted"] == ["C0", "C1", "C2"] and restored["draw_odds"]
    assert all(row["next_draw"] == pytest.approx(1 / 27) for row in deck["cards"])
    assert _blocked(logs.adapter) is None
    expected = {f"C{i}" for i in range(3, 30)}
    for rows in (deck["cards"], reference(logs.adapter, 30)):
        assert {row["card_id"] for row in rows} == expected
