"""Pair confirmed live starts and ends without retaining log lines or account IDs."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from hslog import tokens

from app.game import StreamingStateAdapter
from app.game.powerlog import LOG_RECORD

_STAMP = re.compile(r"^[DWE] ((?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?) ")
_RESULTS = {"won": "win", "win": "win", "lost": "loss", "loss": "loss",
            "tie": "tie", "tied": "tie", "draw": "tie"}


class OutcomeCursor:
    def __init__(self) -> None:
        self._key: str | None = None
        self._source: str | None = None
        self._state = None

    def boundary(self, adapter: StreamingStateAdapter, session: Path, line: str) -> tuple[str, str] | None:
        """Called on state replacement or the first game-over transition only."""
        line = line.lstrip("\ufeff").rstrip("\r\n")
        previous, source, state = self._key, self._source, self._state
        self._key = self._source = self._state = None
        if adapter.parse_error:
            return None
        stamp = _STAMP.match(line)
        if tokens.SPECTATOR_MODE_TOKEN in line[:48]:
            marker = line.partition(tokens.SPECTATOR_MODE_TOKEN)[2].strip()
            if marker in (tokens.SPECTATOR_MODE_BEGIN_FIRST, tokens.SPECTATOR_MODE_BEGIN_SECOND):
                if source == "spectator":
                    self._key, self._source = previous, source
                return None
            if marker == tokens.SPECTATOR_MODE_END_GAME and source == "spectator" and previous:
                return previous, "spectator"
            if marker != tokens.SPECTATOR_MODE_BEGIN_GAME or not stamp:
                return None
            self._source = "spectator"
            identity = f"{session.name}:{stamp[1]}"
        elif adapter.state.game_over:
            if not previous or state is not adapter.state:
                return None
            if source == "power":
                return previous, adapter.power_outcome()
            # Explicit IDs have already been validated before the transition.
            result = adapter.events[-1].get("result")
            return previous, _RESULTS.get(str(result).strip().lower(), "unknown")
        elif LOG_RECORD.match(line):
            # Session name + original CREATE_GAME clock are stable across replays.
            # The adapter's game counter and file offsets are not.
            if not stamp:
                return None
            self._source = "power"
            identity = f"{session.name}:{stamp[1]}"
        else:
            if not adapter.match_id:
                return None
            self._source = "replay"
            identity = adapter.match_id
        self._state = adapter.state
        self._key = hashlib.sha256(f"{self._source}:{identity}".encode()).hexdigest()
        return None
