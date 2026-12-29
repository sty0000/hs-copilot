"""Compare an entire local Power.log with independently labelled public tracker checkpoints."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import sys
from collections import Counter
from pathlib import Path
from typing import BinaryIO, Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.game import StreamingStateAdapter
from app.game.powerlog import LOG_RECORD
from app.logs import LogModeAdapter
from app.logs.live import LiveLogs
from app.routes_phase3a import state_snapshot


class Label(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Play(Label):
    side: Literal["me", "opponent"]
    turn: PositiveInt


class Slot(Label):
    turns: NonNegativeInt
    arrival: PositiveInt | Literal["opening"] | None
    source: Literal["deck", "returned", "generated", "unknown"]


class Checkpoint(Label):
    line: PositiveInt
    phase: Literal["waiting", "perspective", "live", "finished"] | None = None
    has_snapshot: bool | None = None
    turn: PositiveInt | None = None
    own_hand: NonNegativeInt | None = None
    own_deck: NonNegativeInt | None = None
    opponent_hand: NonNegativeInt | None = None
    hand_order_known: bool | None = None
    hand_slots: list[Slot] | None = None
    opponent_deck: NonNegativeInt | None = None
    own_played_count: NonNegativeInt | None = None
    opponent_played_count: NonNegativeInt | None = None
    plays: list[Play] | None = None


class Expectations(Label):
    lines: PositiveInt
    checkpoints: list[Checkpoint] = Field(min_length=1)
    outcomes: list[Literal["win", "loss", "tie", "unknown", "spectator"] | None]


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def labels(text: str) -> Expectations:
    expected = Expectations.model_validate(json.loads(text, object_pairs_hook=_unique))
    last = 0
    for point in expected.checkpoints:
        fields = point.model_fields_set - {"line"}
        if not last < point.line <= expected.lines or not fields or any(getattr(point, k) is None for k in fields):
            raise ValueError("invalid checkpoint")
        slots = point.hand_slots
        if point.has_snapshot is False and (slots is not None or point.hand_order_known is not None):
            raise ValueError("hand without snapshot")
        if point.hand_order_known and point.opponent_hand == 0:
            raise ValueError("empty hands have no positions")
        if slots is not None:
            if (point.opponent_hand not in (None, len(slots))
                    or point.hand_order_known not in (None, bool(slots))):
                raise ValueError("inconsistent hand")
            # Even without a labelled turn, all known arrivals refer to one instant.
            times = {(1 if slot.arrival == "opening" else slot.arrival) + slot.turns
                     for slot in slots if slot.arrival is not None}
            if point.turn is not None:
                times.add(point.turn)
            if len(times) > 1 or any(slot.turns >= turn for turn in times for slot in slots):
                raise ValueError("inconsistent hand timing")
        last = point.line
    return expected


class Batch:
    """An explicit input cursor. Never discover local sessions or instantiate a database."""

    active_session = Path("Hearthstone_2000_01_01_00_00_00")
    power_reset = deck_reset = False
    power_mtime = 1.0

    def __init__(self):
        self.lines = []

    async def poll_once(self):
        return [("Power.log", line, None) for line in self.lines]


class ReplayLogs(LiveLogs):
    def status(self):
        # This in-memory cursor has no idle deadline. Keep the distinction between
        # "no event yet" and "fresh event" across pauses, including ignored lines.
        # Only the phase is compared. Never serialize the synthetic clock.
        if self.last_event_at is not None:
            self.last_event_at = float("inf")
        return super().status()


class CheckedAdapter(StreamingStateAdapter):
    def consume_power_line(self, line):
        # A second CREATE_GAME in the same poll would clear an earlier parse failure.
        consumed = super().consume_power_line(line)
        if self.parse_error:
            raise ReplayError
        return consumed


class ReplayError(Exception):
    pass


class Replay:
    def __init__(self):
        self.batch = Batch()
        self.adapter = CheckedAdapter()
        self.adapter.tracker_only = True
        self.outcomes = []
        self.logs = ReplayLogs(self.batch, self.adapter, LogModeAdapter(),
                               on_finish=lambda _, outcome: self.outcomes.append(outcome))

    async def flush(self):
        if self.batch.lines:
            await self.logs.poll()
            self.batch.lines.clear()
            if self.logs.status()["status"] == "error":
                raise ReplayError

    def observation(self):
        snapshot = state_snapshot(self.adapter, self.logs.modes)
        if not snapshot["tracker_only"] or snapshot["analysis_request_id"] is not None:
            raise ReplayError
        status = self.logs.status()
        phase = "finished" if snapshot["game_over"] else status.get("wait_reason", status["status"])
        t = snapshot["live_tracker"]
        visible = t["has_snapshot"]
        size = t["zone_counts"]["opponent_hand"] if visible else None
        ordered = t["hand_order_known"] if size is not None else None
        slots = None
        if size is not None:
            if (ordered or size == 0) and len(t["held_cards"]) == size:
                slots = [{"turns": row["turns"], "source": row["source"], "arrival": row.get("arrival")}
                         for row in t["held_cards"]]
            else:
                # No verified positions. Compare multiplicities across polls only.
                slots = Counter((row["turns"], row["source"], row.get("arrival")) for row in t["held_cards"])
        return {
            "phase": phase, "has_snapshot": visible, "turn": t["turn_number"], **t["zone_counts"],
            "hand_order_known": ordered, "hand_slots": slots,
            "own_played_count": t["own_played_count"] if visible else None,
            "opponent_played_count": t["opponent_played_count"] if visible else None,
            "plays": [{"side": row["side"], "turn": row["turn"]} for row in t["play_history"]]
            if visible else None,
        }


def _compatible_row(field, want, got):
    if field == "hand_slots":
        return (got["turns"] == want["turns"] and got["arrival"] in (None, want["arrival"])
                and got["source"] in ("unknown", want["source"]))
    return got["side"] == want["side"] and got["turn"] in (None, want["turn"])


def _missing(field, expected, actual):
    if actual is None or actual == "unknown":
        return True
    if field == "hand_order_known":
        return expected
    if not isinstance(expected, list) or len(actual) > len(expected):
        return False
    # A subsequence is incomplete. Reversed plays and incorrect winners are wrong.
    remaining = iter(expected)
    for got in actual:
        if not any(_compatible_row(field, want, got) for want in remaining):
            return False
    return True


async def verify(stream: BinaryIO, expected: Expectations) -> dict:
    """Replay each interval as a single poll and as one poll per physical line."""
    whole, split = Replay(), Replay()
    issues = []
    counts = {"matched": 0, "wrong": 0, "missing": 0, "batch_differences": 0}

    def issue(line, field, kind, **detail):
        counts["batch_differences" if kind == "batch_difference" else kind] += 1
        issues.append({"line": line, "field": field, "kind": kind, **detail})

    def score(line, field, want, actual, **detail):
        if actual == want:
            counts["matched"] += 1
        else:
            issue(line, field, "missing" if _missing(field, want, actual) else "wrong", **detail)

    def compare(line, want, first, second):
        for field, value in first.items():
            if value != second[field]:
                issue(line, field, "batch_difference")
        for field, value in want.items():
            if field == "hand_slots" and (first["opponent_hand"] or 0) > len(value):
                # Extra cards contradict the list even if their order is unknown.
                issue(line, field, "wrong")
            elif field == "hand_slots" and isinstance(first[field], Counter):
                issue(line, field, "missing")
            else:
                score(line, field, value, first[field])

    points = iter(expected.checkpoints)
    point = next(points)
    started = False
    last = 0
    for last, raw in enumerate(stream, 1):
        if not raw.endswith(b"\n"):
            raise ValueError("partial line")
        line = raw.rstrip(b"\r\n").decode("utf-8", errors="replace")
        if not started:
            record = LOG_RECORD.match(line.lstrip("\ufeff"))
            started = bool(record and record["stream"] == "GameState"
                           and record["method"] == "DebugPrintPower" and record["body"].strip() == "CREATE_GAME")
        whole.batch.lines.append(line)
        split.batch.lines.append(line)
        await split.flush()
        if point and last == point.line:
            if not started and point.line == expected.checkpoints[-1].line:
                raise ValueError("no checkpoint after game start")
            await whole.flush()
            compare(last, point.model_dump(exclude={"line"}, exclude_unset=True),
                    whole.observation(), split.observation())
            point = next(points, None)

    if point or not started or last != expected.lines:
        raise ValueError("input does not match labels")
    await whole.flush()
    if whole.outcomes != split.outcomes:
        issue(last, "outcomes", "batch_difference")
    # Do not shift result labels onto other games when a boundary is missing.
    unverified = len(expected.outcomes)
    if len(whole.outcomes) != len(expected.outcomes):
        issue(last, "outcomes", "missing" if len(whole.outcomes) < len(expected.outcomes) else "wrong")
    else:
        for i, (want, actual) in enumerate(zip(expected.outcomes, whole.outcomes), 1):
            if want is not None:
                score(last, "outcomes", want, actual, index=i)
                unverified -= 1
    return {"status": "fail" if issues else "pass", "checkpoints": len(expected.checkpoints),
            "unverified_outcomes": unverified, **counts, "issues": issues}


class PrivateParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError("invalid arguments")


def main(argv=None):
    parser = PrivateParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--power", required=True, type=Path)
    parser.add_argument("--expected", required=True, type=Path)
    previous = logging.root.manager.disable
    try:
        args = parser.parse_args(argv)
        # Never print validation details, raw parser diagnostics, paths or player data.
        logging.disable(logging.CRITICAL)
        with contextlib.redirect_stdout(None), contextlib.redirect_stderr(None):
            expected = labels(args.expected.read_text(encoding="utf-8-sig"))
            with args.power.open("rb") as stream:
                report = asyncio.run(verify(stream, expected))
    except ReplayError:
        report = {"status": "fail", "reason": "replay_error"}
    except (OSError, ValueError, RecursionError):
        report = {"status": "invalid"}
    except Exception:
        report = {"status": "fail", "reason": "unexpected_replay_error"}
    finally:
        logging.disable(previous)
    print(json.dumps(report, sort_keys=True))
    return {"pass": 0, "fail": 1, "invalid": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
