"""One explicitly selected local log and game. No path, upload cache or history lookup."""
from __future__ import annotations

import asyncio
from io import StringIO
import logging
import re
import threading
from time import monotonic

from fastapi import HTTPException, Request

from .game.replay_coach import detailed_coach
from .game.replay_diff import parse_powerlog
from .game.powerlog import LOG_RECORD
from .game.replay_groups import duplicate_groups, fingerprint, game_build, is_end, is_start, split_games


MAX_BYTES = 16 * 1024 * 1024
_busy = threading.Lock()


class CancelledReview(RuntimeError):
    pass


def selected_game(data: bytes, game: int, current) -> dict:
    # Retained snapshots grow with both events and entity count.
    remaining, deadline = 100_000, monotonic() + 20

    def check(entities=0):
        nonlocal remaining
        remaining -= entities
        if not current():
            raise CancelledReview()
        if remaining < 0 or monotonic() > deadline:
            raise ValueError("review budget")

    def checked(lines):
        for line in lines:
            check()
            if len(line) > 65_536:
                raise ValueError("line budget")
            yield line

    check()
    streams = []
    selected = None
    for lines in split_games(checked(StringIO(data.decode("utf-8-sig")))):
        if not is_start(lines[0]):
            continue
        if len(streams) >= 128 or len(lines) > 100_000:
            raise ValueError("game budget")
        streams.append(fingerprint(lines))
        if len(streams) == game:
            selected = lines
    groups = duplicate_groups(streams)
    if selected is None or groups.count(groups[game - 1]) != 1:
        raise ValueError("missing or ambiguous game")
    complete = False
    first_action = None
    for index, line in enumerate(checked(selected)):
        record = LOG_RECORD.match(line.lstrip("\ufeff"))
        if record["method"] != "DebugPrintPower":
            continue
        body = record["body"].strip()
        # Setup TRIGGERs can precede BuildNumber. Stop at every other block,
        # including numeric block types and legacy SubType records.
        if (first_action is None and body.startswith(("BLOCK_START", "ACTION_START"))
                and not body.startswith("BLOCK_START BlockType=TRIGGER ")):
            first_action = index
        if (body.startswith("RESET_GAME") or (complete and not body.startswith(
                ("TAG_CHANGE ", "BLOCK_END", "ACTION_END")))):
            raise ValueError("ambiguous game boundary")
        complete = complete or is_end(record)
    if not complete:
        raise ValueError("incomplete game")
    # hslog uses root logging.warning with raw packets. Filter this worker
    # only, preserving unrelated live diagnostics and global log levels.
    worker = threading.get_ident()

    def other_threads(record):
        return threading.get_ident() != worker

    logging.root.addFilter(other_threads)
    try:
        replay = parse_powerlog(checked(selected), check=check)
    finally:
        logging.root.removeFilter(other_threads)
    check()
    if replay.games != 1 or replay.errors or replay.completed_games != {1}:
        raise ValueError("incomplete game")
    build = game_build(selected[:first_action]) if first_action is not None else "unknown"
    if build != "unknown" and game_build(selected) != build:
        raise ValueError("conflicting versions")
    return detailed_coach(replay, game=game, check=check, build=build)


async def review_log(request: Request, adapter) -> dict:
    h = request.headers
    if (h.get("origin") not in (None, "http://127.0.0.1:5173", "http://localhost:5173")
            or h.get("content-type") != "application/octet-stream"
            or h.get("x-local-coach") != request.app.state.service_id):
        raise HTTPException(403, "请从本机控制台选择日志")
    epoch = adapter.mode_epoch
    if h.get("x-mode-epoch") != str(epoch):
        raise HTTPException(409, "请重新选择对局")
    number = h.get("x-game-number", "")
    if not re.fullmatch("[1-9][0-9]{0,2}", number) or int(number) > 128:
        raise HTTPException(422, "请指定局次")
    if not re.fullmatch("[1-9][0-9]{0,7}", h.get("content-length", "")) or int(h["content-length"]) > MAX_BYTES:
        raise HTTPException(413, "请选择不超过 16 MiB 的日志")
    cancelled = threading.Event()

    def current():
        return (not cancelled.is_set() and not adapter.tracker_only and adapter.mode_epoch == epoch
                and request.app.state.service_id == h["x-local-coach"])

    if not _busy.acquire(blocking=False):
        raise HTTPException(409, "已有复盘正在处理")
    try:
        data = bytearray()
        async with asyncio.timeout(8):
            async for chunk in request.stream():
                if not current():
                    raise CancelledReview()
                if len(data) + len(chunk) > MAX_BYTES:
                    raise HTTPException(413, "日志过大")
                data.extend(chunk)
        if len(data) != int(h["content-length"]):
            raise HTTPException(422, "日志不完整")
        task = asyncio.create_task(asyncio.to_thread(selected_game, data, int(number), current))
        try:
            while not task.done():
                await asyncio.wait([task], timeout=0.1)
                if not current() or await request.is_disconnected():
                    cancelled.set()
        finally:
            if not task.done():
                cancelled.set()
                await asyncio.gather(task, return_exceptions=True)
        result = task.result()
        if not current():
            raise CancelledReview()
        return result
    except CancelledReview:
        raise HTTPException(409, "复盘已取消") from None
    except HTTPException:
        raise
    except Exception:
        # Never include parser exceptions or input bytes in a response.
        raise HTTPException(422, "无法唯一定位可复盘的已结束对局") from None
    finally:
        cancelled.set()
        _busy.release()
