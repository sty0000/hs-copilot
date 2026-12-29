"""Synthetic multi-line Power.log snapshots. Opponent identities are never needed."""
import asyncio
import json

import pytest

from app.game import StreamingStateAdapter
from app.game.public_threats import assess_threats
from app.logs import HearthstoneLogWatcher, LogModeAdapter
from app.logs.live import LiveLogs
from app.routes_phase3a import state_snapshot
from test_live_logs import entity, local_action, power, record


def opening(size, marker=""):
    lines = [
        record("CREATE_GAME"), record("GameEntity EntityID=1"), record("    tag=TURN value=1"),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=11]"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=2 lo=22]"),
        *entity(6, "LOCAL", CONTROLLER=2, ZONE="HAND", CARDTYPE="MINION"),
        *entity(7, "", CONTROLLER=2, ZONE="DECK"),
        *entity(8, "", CONTROLLER=2, ZONE="DECK"),
    ]
    for eid in range(10, 10 + size):
        lines.extend(entity(eid, marker, CONTROLLER=1, ZONE="DECK"))
    return lines


def move(eid, zone):
    return record(f"TAG_CHANGE Entity={eid} tag=ZONE value={zone}")


def read(adapter, lines):
    for line in lines:
        adapter.apply(line)
    assert not adapter.parse_error
    return state_snapshot(adapter, LogModeAdapter())["live_tracker"]["zone_counts"]


@pytest.mark.parametrize("size", [30, 40])
@pytest.mark.parametrize("late", [False, True])
def test_deck_slots_do_not_depend_on_perspective_timing_or_hidden_names(size, late):
    snapshots = []
    for marker in ("", "PRIVATE_TEST_ID"):
        adapter = StreamingStateAdapter()
        draws = [move(10, "HAND"), move(11, "HAND")]
        lines = draws + local_action() if late else local_action() + draws
        counts = read(adapter, opening(size, marker) + lines)
        assert counts == {"own_hand": 1, "own_deck": 2, "opponent_hand": 2, "opponent_deck": size - 2}
        snapshot = state_snapshot(adapter, LogModeAdapter())
        assert snapshot["opponent_deck_size"] == size - 2
        assert "PRIVATE_TEST_ID" not in json.dumps(snapshot)
        snapshot["live_tracker"].pop("elapsed_seconds")
        snapshots.append(snapshot)
    assert snapshots[0] == snapshots[1]


def test_reconnected_small_decks_can_empty_refill_and_receive_generated_cards():
    adapter = StreamingStateAdapter()
    assert read(adapter, opening(2) + local_action()) == {
        "own_hand": 1, "own_deck": 2, "opponent_hand": 0, "opponent_deck": 2,
    }
    assert read(adapter, [move(10, "HAND"), move(10, "HAND"), move(11, "HAND"),
                          move(7, "HAND"), move(8, "HAND")]) == {
        "own_hand": 3, "own_deck": 0, "opponent_hand": 2, "opponent_deck": 0,
    }
    assert read(adapter, [move(7, "DECK"), move(10, "DECK"), move(10, "DECK"),
                          *entity(100, "", ZONE="HAND", CONTROLLER=1, CREATOR=11)]) == {
        "own_hand": 2, "own_deck": 1, "opponent_hand": 2, "opponent_deck": 1,
    }
    assert read(adapter, [move(100, "DECK")]) == {
        "own_hand": 2, "own_deck": 1, "opponent_hand": 1, "opponent_deck": 2,
    }


def test_missing_opponent_deck_evidence_is_not_a_default_or_previous_count():
    adapter = StreamingStateAdapter()
    assert read(adapter, opening(40) + local_action())["opponent_deck"] == 40
    assert read(adapter, opening(0))["opponent_deck"] is None
    assert read(adapter, local_action())["opponent_deck"] is None
    assert read(adapter, opening(30))["opponent_deck"] is None
    assert read(adapter, local_action())["opponent_deck"] == 30


def test_no_threat_estimate_for_missing_deck_evidence():
    matrix, report = assess_threats(None, ("A",), None, None, {
        "BuildNumber": "258741", "GameType": "GT_RANKED", "FormatType": "FT_STANDARD",
    })
    assert matrix is None and report["status"] == "unknown_deck_size"


def test_mid_game_reconnect_without_any_friendly_deck_slots_cannot_prove_size():
    adapter, modes = StreamingStateAdapter(), LogModeAdapter()
    lines = opening(0)
    lines[2] = record("    tag=TURN value=12")
    read(adapter, lines[:lines.index(entity(7, "")[0])] + local_action())
    modes.state.decks.card_ids = ["LOCAL", *(["A"] * 29)]
    adapter.sync_deck_size(modes.state.decks.card_ids)
    tracker = state_snapshot(adapter, modes)["live_tracker"]
    assert tracker["zone_counts"]["own_deck"] is None and tracker["deck_size"] is None
    deck = tracker["remaining_deck"]
    assert not deck["exact"] and all(row["next_draw"] is None for row in deck["cards"])


def test_reset_game_invalidates_counts_order_and_odds_until_a_new_game():
    adapter, modes = StreamingStateAdapter(), LogModeAdapter()
    read(adapter, opening(2) + local_action() + [move(10, "HAND"), position(10, 1)])
    modes.state.decks.card_ids = ["LOCAL", "A", "B"]
    adapter.sync_deck_size(modes.state.decks.card_ids)
    tracker = state_snapshot(adapter, modes)["live_tracker"]
    assert tracker["hand_order_known"] and tracker["remaining_deck"]["exact"]
    for chunk in ([record("RESET_GAME")], local_action()):
        assert all(n is None for n in read(adapter, chunk).values())
        tracker = state_snapshot(adapter, modes)["live_tracker"]
        assert not tracker["hand_order_known"] and not tracker["held_cards"]
        assert not tracker["remaining_deck"]["exact"]
    assert read(adapter, opening(40) + local_action())["opponent_deck"] == 40


@pytest.mark.parametrize("late", [False, True])
def test_holding_time_starts_with_the_current_controller(late):
    adapter = StreamingStateAdapter()
    transfers = [record("TAG_CHANGE Entity=1 tag=TURN value=5"),
                 record("TAG_CHANGE Entity=9 tag=CONTROLLER value=1")]
    read(adapter, opening(2) + entity(9, "LOCAL2", CONTROLLER=2, ZONE="HAND")
         + (transfers + local_action() if late else local_action() + transfers))
    assert adapter.counters.snapshot(adapter)["held_cards"] == [{"turns": 0, "source": "unknown"}]


@pytest.mark.parametrize("late", [False, True])
def test_held_slots_reorder_after_moves_and_retain_their_draw_evidence(late):
    adapter = StreamingStateAdapter()
    before = [move(10, "HAND"), position(10, 1), record("TAG_CHANGE Entity=1 tag=TURN value=2"),
              move(11, "HAND"), position(11, 2)]
    read(adapter, opening(40) + (before + local_action() if late else local_action() + before))
    tracker = adapter.counters.snapshot
    assert tracker(adapter)["hand_order_known"]
    read(adapter, [position(10, 2)])
    assert not tracker(adapter)["hand_order_known"]
    old = adapter.state_revision
    read(adapter, [position(11, 1)])
    assert adapter.state_revision > old and tracker(adapter)["hand_order_known"]
    assert tracker(adapter)["held_cards"] == [
        {"turns": 0, "source": "deck", "arrival": 2}, {"turns": 1, "source": "deck"},
    ]
    read(adapter, [move(11, "PLAY"), move(11, "HAND")])
    assert not tracker(adapter)["hand_order_known"]
    read(adapter, [position(11, 1)])
    assert tracker(adapter)["held_cards"][0] == {"turns": 0, "source": "returned", "arrival": 2}


def position(eid, slot):
    return record(f"TAG_CHANGE Entity={eid} tag=ZONE_POSITION value={slot}")


def test_fresh_zone_evidence_is_required_after_a_control_change():
    adapter = StreamingStateAdapter()
    read(adapter, opening(40) + local_action() + [move(10, "HAND"), position(10, 1)])
    assert adapter.counters.snapshot(adapter)["hand_order_known"]
    counts = read(adapter, [record("TAG_CHANGE Entity=10 tag=CONTROLLER value=2")])
    assert counts["own_hand"] == 2 and counts["opponent_hand"] == 0
    read(adapter, [record("TAG_CHANGE Entity=10 tag=CONTROLLER value=1")])
    report = adapter.counters.snapshot(adapter)
    assert not report["hand_order_known"]
    assert report["held_cards"] == [{"turns": 0, "source": "unknown"}]


def test_only_observed_deck_owners_can_report_zero_or_receive_new_slots():
    adapter = StreamingStateAdapter()
    assert read(adapter, opening(1) + [move(10, "HAND")] + local_action())["opponent_deck"] == 0
    read(adapter, opening(0) + local_action() + entity(100, "", CONTROLLER=1, ZONE="DECK", CREATOR=6))
    snapshot = state_snapshot(adapter, LogModeAdapter())
    assert snapshot["opponent_deck_size"] is None
    assert snapshot["live_tracker"]["zone_counts"]["opponent_deck"] is None
    adapter.parse_error = True
    snapshot = state_snapshot(adapter, LogModeAdapter())
    assert all(n is None for n in snapshot["live_tracker"]["zone_counts"].values())
    assert snapshot["deck_size"] is None
    assert not snapshot["live_tracker"]["remaining_deck"]["exact"]


@pytest.mark.parametrize("split", [False, True])
def test_poll_reconciles_batched_snapshots_and_repeated_reads(power, split):
    async def replay():
        logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
        lines = opening(40) + local_action() + [move(10, "HAND"), move(11, "HAND")]
        if split:
            # Pause with 30 complete entities and part of the next entity's multi-line packet.
            cut = lines.index(entity(40, "")[0]) + 2
            power.write_bytes("".join(lines[:cut]).encode())
            await logs.poll()
            prefix = state_snapshot(logs.adapter, logs.modes)["live_tracker"]
            assert prefix["zone_counts"]["opponent_deck"] is None
            lines = lines[cut:]
        with power.open("ab") as stream:
            stream.write("".join(lines).encode())
        await logs.poll()
        assert logs.status()["status"] == "live"
        expected = {"own_hand": 1, "own_deck": 2, "opponent_hand": 2, "opponent_deck": 38}
        assert state_snapshot(logs.adapter, logs.modes)["live_tracker"]["zone_counts"] == expected
        assert await logs.poll() == 0
        assert state_snapshot(logs.adapter, logs.modes)["live_tracker"]["zone_counts"] == expected

    asyncio.run(replay())
