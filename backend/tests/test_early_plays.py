"""Public plays that finish before the local player's first usable option."""
import json

import pytest

from app.game import StreamingStateAdapter
from app.logs import HearthstoneLogWatcher, LogModeAdapter
from app.logs.live import LiveLogs
from app.routes_phase3a import state_snapshot
from test_confirmed_plays import END, move, start
from test_live_logs import entity, local_action, opening, power, record


def show(eid, name):
    return record(f"SHOW_ENTITY - Updating Entity={eid} CardID={name}")


def early_plays():
    return [
        *opening(), *entity(7, "PRIVATE", CONTROLLER=1, ZONE="HAND"),
        start(4), show(4, "FIRST"), record("    tag=CONTROLLER value=1"),
        record("    tag=CARDTYPE value=MINION"), record("    tag=ZONE value=PLAY"), END,
        record("TAG_CHANGE Entity=1 tag=TURN value=4"),
        start(7), show(7, "SPELL"), record("    tag=CARDTYPE value=SPELL"),
        record("    tag=ZONE value=PLAY"), move(7, "GRAVEYARD"), END,
        record("TAG_CHANGE Entity=1 tag=TURN value=5"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["batch", "line", "partial", "repeat"])
async def test_late_binding_replays_only_closed_public_plays_once(power, delivery):
    logs = LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter())
    logs.adapter.tracker_only = True

    async def append(lines, visible):
        data = "".join(lines).encode()
        chunks = [data]
        if delivery == "line":
            chunks = data.splitlines(keepends=True)
        elif delivery == "partial":
            chunks = [data[:-4], data[-4:]]
        for idx, chunk in enumerate(chunks):
            with power.open("ab") as f:
                f.write(chunk)
            await logs.poll()
            assert not logs.adapter.parse_error
            if delivery == "repeat":
                assert await logs.poll() == 0
            snapshot = state_snapshot(logs.adapter, logs.modes)
            assert snapshot["tracker_only"] and snapshot["analysis_request_id"] is None
            assert "PRIVATE" not in json.dumps(snapshot) and "ENEMY_HIDDEN" not in json.dumps(snapshot)
            if not visible or idx < len(chunks) - 1:
                assert not snapshot["live_tracker"]["play_history"]
                assert not snapshot["live_tracker"]["opponent_played_counts"]
                assert not snapshot["completed_steps"] and not logs.adapter.opponent_evidence()
        return snapshot

    await append(early_plays(), False)
    first = await append(local_action(), True)
    expected = [{"turn": 3, "side": "opponent", "card_id": "FIRST"},
                {"turn": 4, "side": "opponent", "card_id": "SPELL"}]
    assert first["live_tracker"]["play_history"] == expected
    assert first["live_tracker"]["opponent_played_counts"] == {"FIRST": 1, "SPELL": 1}
    assert first["completed_steps"] == ["play:FIRST", "play:SPELL"]
    assert not logs.adapter.opponent_evidence()
    for line in [*local_action(), start(6), move(6, "PLAY"), END]:
        logs.adapter.consume_power_line(line)
    now = state_snapshot(logs.adapter, logs.modes)
    assert now["live_tracker"]["play_history"] == [*expected, {"turn": 5, "side": "me", "card_id": "OWN"}]
    assert first["live_tracker"]["play_history"] == expected


@pytest.mark.parametrize("events", [
    [move(4, "PLAY")],
    [show(4, "PRIVATE"), move(4, "SECRET")],
    [show(4, "PRIVATE"), record("HIDE_ENTITY - Entity=4 tag=ZONE value=HAND"), move(4, "PLAY")],
    [show(4, "PRIVATE"), record("    tag=ZONE value=HAND"), move(4, "PLAY")],
    [show(4, "PRIVATE"), move(4, "HAND"), move(4, "PLAY")],
    [show(4, "PRIVATE"), record("    tag=ZONE value=PLAY"), record("    tag=ZONE value=HAND")],
    [show(4, "PRIVATE"), move(4, "GRAVEYARD"), record("TAG_CHANGE Entity=4 tag=SUPPRESS_MILL_ANIMATION value=1")],
    [show(4, "PRIVATE"), record("TAG_CHANGE Entity=4 tag=CONTROLLER value=2"), move(4, "PLAY")],
    [show(4, "PRIVATE"), move(4, "DECK"), move(4, "PLAY")],
    [start(4, "TRIGGER"), show(4, "PRIVATE"), END, move(4, "PLAY")],
])
def test_early_play_cannot_inherit_a_private_or_disputed_reveal(events):
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    for line in [*opening(), start(4), *events, END, *local_action()]:
        adapter.consume_power_line(line)
        snapshot = state_snapshot(adapter, LogModeAdapter())
        assert not adapter.parse_error and not snapshot["live_tracker"]["play_history"]
        assert not snapshot["completed_steps"] and "PRIVATE" not in json.dumps(snapshot)


@pytest.mark.parametrize("boundary", [[], [
    "D 01:02:03.0000000 ================== Start Spectator Game",
    *early_plays(), "D 01:02:04.0000000 ================== End Spectator Game",
]])
def test_unassigned_plays_expire_at_the_game_boundary(boundary):
    adapter = StreamingStateAdapter()
    for line in [*early_plays(), *boundary, *opening(), *local_action()]:
        adapter.consume_power_line(line)
    assert not adapter.parse_error and not adapter.awaiting_player
    assert not adapter.state.played_cards and not adapter.counters.plays


@pytest.mark.parametrize("close", ["BLOCK_END  ", "ACTION_END\t"])
def test_padded_close_commits_the_original_use_in_both_perspectives(close):
    adapter = StreamingStateAdapter()
    for line in [*opening(), start(4), move(4, "PLAY"), show(4, "PUBLIC"), record(close),
                 *local_action(), start(6), move(6, "PLAY"), record(close)]:
        adapter.consume_power_line(line)
    assert not adapter.parse_error
    assert adapter.counters.plays == [(3, "opponent", "PUBLIC"), (3, "me", "OWN")]


@pytest.mark.parametrize("before", [True, False])
def test_early_suppressed_graveyard_cannot_feed_a_later_board(before):
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    tags = [move(4, "GRAVEYARD"), record("TAG_CHANGE Entity=4 tag=SUPPRESS_MILL_ANIMATION value=1")]
    for line in [*opening(), start(4), show(4, "PRIVATE"), *(tags[::-1] if before else tags),
                 END, move(4, "PLAY"), *local_action()]:
        adapter.consume_power_line(line)
        snapshot = state_snapshot(adapter, LogModeAdapter())
        assert not adapter.parse_error and not snapshot["opponent_board"]
        assert not snapshot["live_tracker"]["play_history"] and "PRIVATE" not in json.dumps(snapshot)


def test_only_an_explicit_power_close_can_queue_an_early_play():
    adapter = StreamingStateAdapter()
    adapter.tracker_only = True
    for line in [*opening(), start(4), show(4, "VISIBLE"), move(4, "PLAY"),
                 record("BLOCK_END ", "DebugPrintOptions"), *local_action()]:
        adapter.consume_power_line(line)
        snapshot = state_snapshot(adapter, LogModeAdapter())
        assert not adapter.parse_error and not snapshot["completed_steps"]
        assert not snapshot["live_tracker"]["play_history"] and not adapter.opponent_evidence()
