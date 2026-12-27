"""Replay a constructed game through the disk cursor and the public tracker."""
import json

import pytest

from app.game import StreamingStateAdapter
from app.logs import HearthstoneLogWatcher, LogModeAdapter
from app.logs.live import LiveLogs
from app.routes_phase3a import state_snapshot
from test_live_logs import assert_no_odds, entity, local_action, power, record
from test_mulligan_tracking import offer, send


def move(eid, zone):
    return record(f"TAG_CHANGE Entity={eid} tag=ZONE value={zone}")


def draw(eid):
    return [move(eid, "HAND"), record(f"SHOW_ENTITY - Updating Entity={eid} CardID=C{eid - 6}")]


def play(eid, *reveal):
    return [record(f"BLOCK_START BlockType=PLAY Entity={eid} EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
            *reveal, move(eid, "GRAVEYARD"), record("BLOCK_END")]


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [30, 40])
@pytest.mark.parametrize("delivery", ["batch", "line", "partial", "repeat"])
@pytest.mark.parametrize("include_coin", [False, True])
async def test_tracker_from_opening_exchange_to_next_game(power, size, delivery, include_coin):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    logs.adapter.tracker_only = True
    power.with_name("Decks.log").write_text(
        f"selectedDeckId=demo DeckSize={size}\n" + "".join(f"CardID=C{i}\n" for i in range(size)),
        encoding="utf-8",
    )

    async def feed(lines):
        chunks = ["".join(lines)] if delivery != "line" else lines
        if delivery == "partial":
            # Stop inside the final record and resume without rewriting the prefix.
            split = len(chunks[0]) - len(lines[-1]) // 2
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
        return snapshot

    opening = [
        record("CREATE_GAME"), record("GameEntity EntityID=1"), record("    tag=TURN value=1"),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=11]"),
        record("    tag=MULLIGAN_STATE value=INPUT"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=2 lo=22]"),
        record("    tag=MULLIGAN_STATE value=INPUT"),
    ]
    for i in range(size):
        opening.extend(entity(6 + i, "", CONTROLLER=2, ZONE="DECK"))
        opening.extend(entity(60 + i, "PRIVATE" if i < 4 else "", CONTROLLER=1, ZONE="DECK"))
    # Going second, return C3, keep C0-C2 and draw C4. The coin costs no deck slot.
    choices = (6, 7, 8, 9, 110) if include_coin else (6, 7, 8, 9)
    state = await feed([
        *opening, *draw(6), *draw(7), *draw(8), *draw(9),
        move(60, "HAND"), move(61, "HAND"), move(62, "HAND"),
        *entity(110, "GAME_005", CONTROLLER=2, ZONE="HAND"),
        *([record("TAG_CHANGE Entity=2 tag=FIRST_PLAYER value=1")] if include_coin else []),
        *offer(5, 3, choices, len(choices)), *offer(7, 2, (60, 61, 62)), send(5),
    ])
    assert state["live_tracker"]["zone_counts"] == {
        "own_hand": 5, "own_deck": size - 4, "opponent_hand": 3, "opponent_deck": size - 3,
    }
    assert_no_odds(state["live_tracker"]["remaining_deck"])
    state = await feed([
        *draw(10), move(9, "DECK"),
        record("TAG_CHANGE Entity=2 tag=MULLIGAN_STATE value=DONE"),
        record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=DONE"),
        *local_action(),
    ])
    tracker = state["live_tracker"]
    assert set(state["hand"]) == {"C0", "C1", "C2", "C4", "GAME_005"}
    assert tracker["zone_counts"] == {
        "own_hand": 5, "own_deck": size - 4, "opponent_hand": 3, "opponent_deck": size - 3,
    }
    deck = tracker["remaining_deck"]
    assert deck["exact"] and deck["known_remaining"] == size - 4
    assert not tracker["recent_draws"] and deck["depleted"] == ["C0", "C1", "C2", "C4"]
    rows = {row["card_id"]: row for row in deck["cards"] if row["remaining"]}
    assert set(rows) == {f"C{i}" for i in range(size) if i not in (0, 1, 2, 4)}
    assert rows["C3"]["next_draw"] == pytest.approx(1 / (size - 4))
    assert rows["C3"]["within_draws"] == pytest.approx(3 / (size - 4))

    state = await feed([*play(110), *play(6), record("TAG_CHANGE Entity=1 tag=TURN value=2"),
                        *play(60, record("SHOW_ENTITY - Updating Entity=60 CardID=PUBLIC"))])
    tracker = state["live_tracker"]
    assert tracker["own_played_counts"] == {"GAME_005": 1, "C0": 1}
    assert tracker["opponent_played_counts"] == {"PUBLIC": 1}
    assert tracker["zone_counts"] == {
        "own_hand": 3, "own_deck": size - 4, "opponent_hand": 2, "opponent_deck": size - 3,
    }
    assert tracker["remaining_deck"] == deck
    # One delivery may include both drawing the last copy and playing it.
    state = await feed([*draw(11), *play(11)])
    tracker = state["live_tracker"]
    assert tracker["recent_draws"] == [{"seq": 1, "card_id": "C5"}]
    assert tracker["remaining_deck"]["depleted"] == ["C0", "C1", "C2", "C4", "C5"]
    end = await feed([record("TAG_CHANGE Entity=3 tag=PLAYSTATE value=WON"),
                      record("TAG_CHANGE Entity=2 tag=PLAYSTATE value=LOST"),
                      record("TAG_CHANGE Entity=1 tag=STATE value=COMPLETE")])
    assert end["game_over"] and logs.adapter.power_outcome() == "win"
    assert not end["live_tracker"]["recent_draws"] and not end["live_tracker"]["remaining_deck"]["depleted"]
    assert_no_odds(end["live_tracker"]["remaining_deck"])

    fresh = await feed([record("CREATE_GAME")])
    assert not fresh["game_over"] and not fresh["hand"]
    tracker = fresh["live_tracker"]
    assert not tracker["own_played_count"] and not tracker["opponent_played_count"]
    assert not tracker["recent_draws"] and not tracker["remaining_deck"]["depleted"]
    assert not tracker["held_cards"] and all(value is None for value in tracker["zone_counts"].values())
    assert_no_odds(tracker["remaining_deck"])
