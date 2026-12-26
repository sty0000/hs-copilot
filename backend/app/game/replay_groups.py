"""Split local GameState streams and compare them without retaining raw events."""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from hashlib import blake2b

from hslog import tokens

from .powerlog import LOG_RECORD


def _record(line: str):
    match = LOG_RECORD.match(line.lstrip("\ufeff"))
    return match if match and match["stream"] == "GameState" else None


def is_start(line: str) -> bool:
    record = _record(line)
    return bool(record and record["method"] == "DebugPrintPower" and record["body"].strip() == "CREATE_GAME")


def split_games(lines: Iterable[str], *, stats: Counter | None = None) -> Iterator[list[str]]:
    """Preserve the original parser input, including any leading orphan fragment."""
    current = []
    spectating = False
    for line in lines:
        if tokens.SPECTATOR_MODE_TOKEN in line[:48]:
            if current:
                yield current
                current = []
            spectating = not line.rstrip("\r\n").endswith(
                (tokens.SPECTATOR_MODE_END_MODE, tokens.SPECTATOR_MODE_END_GAME))
            continue
        if spectating:
            if stats is not None and is_start(line):
                stats["spectator_starts"] += 1
            continue
        record = _record(line)
        if not record:
            continue
        if current and record["method"] == "DebugPrintPower" and record["body"].strip() == "CREATE_GAME":
            yield current
            current = []
        current.append(line)
    if current:
        yield current


_WIDTH = 16
_END = re.compile(r"^TAG_CHANGE Entity=.+?\s+tag=STATE\s+value=COMPLETE(?:\s|$)")
_BUILD_KEY = re.compile(r"^BuildNumber\b")


def is_end(record) -> bool:
    return record["method"] == "DebugPrintPower" and bool(_END.match(record["body"].strip()))


def game_build(lines: list[str]) -> str:
    """Read a single split game's own build, never an orphan or a menu's."""
    if not lines or not is_start(lines[0]):
        return "unknown"
    build = None
    for index, line in enumerate(lines):
        record = _record(line)
        if not record:
            continue
        body = record["body"].strip()
        if is_end(record) or (index and is_start(line)):
            break
        if record["method"] == "DebugPrintGame" and _BUILD_KEY.match(body):
            match = re.fullmatch(r"BuildNumber=([1-9][0-9]{0,8})", body)
            if not match or (build is not None and build != match[1]):
                return "unknown"
            build = match[1]
    return build or "unknown"


@dataclass(frozen=True, slots=True, repr=False)
class Fingerprint:
    """In-memory comparison material only. Never include in a corpus report."""

    _events: bytes


def fingerprint(lines: list[str]) -> Fingerprint:
    events = bytearray()
    for line in lines:
        if record := _record(line):
            # Build labels may differ across copies of the same game.
            if record["method"] == "DebugPrintGame" and _BUILD_KEY.match(record["body"].strip()):
                continue
            # Keep the method boundary and event ordering, discard clocks and indentation.
            event = record["method"] + "\0" + record["body"].strip()
            events.extend(blake2b(event.encode("utf-8"), digest_size=_WIDTH).digest())
            # Post-game tags and menus vary by capture. This boundary is only
            # for duplicate detection. The exporter still validates every line.
            if is_end(record):
                break
    return Fingerprint(bytes(events))


def duplicate_groups(keys: list[Fingerprint]) -> list[int]:
    """Group exact copies and contiguous slices of one unambiguous maximal stream.

    A shared opening or short fragment cannot bridge two distinct games. Such
    ambiguous slices group only with exact copies, and remain ineligible for
    independent evaluation as incomplete games.
    """
    groups = list(range(len(keys)))
    seen: dict[bytes, int] = {}
    maximal: list[int] = []
    for index in sorted(groups, key=lambda i: len(keys[i]._events), reverse=True):
        events = keys[index]._events
        if not events:
            continue
        if events in seen:
            groups[index] = seen[events]
            continue
        owner = None
        for candidate in maximal:
            stream = keys[candidate]._events
            if len(stream) == len(events):
                continue  # Exact copies were handled above.
            offset = stream.find(events)
            if offset < 0 or offset % _WIDTH:
                continue
            if owner is not None:
                break  # Ambiguous. Do not merge the enclosing games.
            owner = candidate
        else:
            if owner is None:
                maximal.append(index)
            else:
                groups[index] = owner
        seen[events] = groups[index]
    return groups
