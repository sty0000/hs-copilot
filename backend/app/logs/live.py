"""One consumer per app lifespan. Manual polls share its cursor and lock."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from pathlib import Path

from app.game import StreamingStateAdapter
from .outcomes import OutcomeCursor
from .parsers import LogModeAdapter
from .watcher import HearthstoneLogWatcher

STALE_AFTER_SECONDS = 30


class LiveLogs:
    def __init__(self, watcher: HearthstoneLogWatcher, adapter: StreamingStateAdapter, modes: LogModeAdapter,
                 resolve_deck: Callable[[list[int]], list[str]] | None = None,
                 on_finish: Callable[[str, str], None] | None = None):
        self._resolve_deck = resolve_deck
        self._on_finish = on_finish
        self._outcomes = OutcomeCursor()
        self.watcher, self.adapter, self.modes = watcher, adapter, modes
        self._lock = asyncio.Lock()
        self._session: Path | None = None
        self._deck_in_play = None
        self.last_event_at: float | None = None
        self._connected = False
        self._error = False

    def status(self) -> dict:
        if self._error or self.adapter.parse_error:
            status = "error"
        elif not self._connected:
            status = "disconnected"
        elif self.last_event_at is None:
            status = "waiting"
        elif time.time() - self.last_event_at >= STALE_AFTER_SECONDS:
            status = "stale"
        elif self.adapter.awaiting_player:
            status = "waiting"
        else:
            status = "live"
        return {"connected": self._connected, "status": status,
                "last_event_at": self.last_event_at, "stale_after_seconds": STALE_AFTER_SECONDS}

    def refresh_deck(self) -> None:
        """Reconcile a queued deck on either input change, without reading new logs."""
        decks = self.modes.state.decks
        if decks.dbf_ids and self._resolve_deck:
            decks.card_ids = self._resolve_deck(decks.dbf_ids)
            decks.complete = len(decks.card_ids) == len(decks.dbf_ids)
        self.adapter.sync_deck_size(decks.card_ids if decks.complete else [], expected_size=decks.expected_size)
        self.adapter.sync_revision()

    async def poll(self) -> int:
        async with self._lock:
            events = await self.watcher.poll_once()
            # Expire requests even if a delayed poll brings fresh events with
            # the same visible position as the previous batch.
            if self.adapter.log_valid_until is not None and time.time() >= self.adapter.log_valid_until:
                self.adapter.sync_revision()
            session_changed = self._session != self.watcher.active_session
            # An observed end can be followed by a new queue selection before
            # Power.log rotates. Its lines have already passed the Decks cursor.
            queued_next = (self.adapter.state.game_over and self._deck_in_play is not None
                           and self._deck_in_play is not self.modes.state.decks)
            if session_changed or self.watcher.power_reset:
                self._outcomes = OutcomeCursor()
                self._deck_in_play = None
                self.adapter.reset()
                if session_changed:
                    self.modes.reset()
                self._session = self.watcher.active_session
                self.last_event_at = None
            if self.watcher.deck_reset or (self.watcher.power_reset and not queued_next):
                self.modes.reset_deck()
                self.adapter.state.ranked_deck_id = None
                self.adapter.state.game_mode = self.modes.state.mode
            # Power.log is consumed before Decks.log. A selection arriving in
            # the same poll as GAME_OVER must not replace the finished game's
            # known deck. On first attach, both logs can contain old history.
            had_game = self._deck_in_play is not None
            mtime = self.watcher.power_mtime
            self._connected = mtime is not None
            self._error = False
            event_time = min(time.time(), mtime) if mtime is not None else None
            for name, line, _ in events:
                try:
                    if name == "Power.log":
                        previous = self.adapter.state
                        was_over = previous.game_over
                        if self.adapter.consume_power_line(line):
                            # Reading an old session at startup must not make it fresh.
                            self.last_event_at = event_time
                        if previous is not self.adapter.state and self._deck_in_play is self.modes.state.decks:
                            self.modes.reset_deck()
                        if previous is not self.adapter.state:
                            self._deck_in_play = self.modes.state.decks
                        if self._on_finish and self._session and (
                                previous is not self.adapter.state or (not was_over and self.adapter.state.game_over)):
                            finished = self._outcomes.boundary(self.adapter, self._session, line)
                            if finished:
                                try:
                                    self._on_finish(*finished)
                                except Exception as exc:
                                    # A storage failure must not drop the remainder of this poll.
                                    logging.warning("Match recording failed (%s)", type(exc).__name__)
                    else:
                        mode = self.modes.apply(name, line)
                        self.adapter.state.game_mode = mode.mode
                        self.adapter.state.ranked_deck_id = mode.decks.ranked_deck_id
                except (ValueError, TypeError, LookupError, AttributeError):
                    if name == "Power.log":
                        self.adapter.parse_error = True
                    self._error = True
            if self.watcher.deck_reset or self.watcher.power_reset or any(name == "Decks.log" for name, _, _ in events):
                self.refresh_deck()
            elif events:
                decks = self.modes.state.decks
                self.adapter.sync_deck_size(decks.card_ids if decks.complete else [], expected_size=decks.expected_size)
            if self.last_event_at is not None and (not self.adapter.state.game_over or not had_game):
                self._deck_in_play = self.modes.state.decks
                self.adapter.state.ranked_deck_id = self._deck_in_play.ranked_deck_id
            self.adapter.log_health = self.status()["status"]
            self.adapter.deck_unavailable = self.adapter.log_health != "live"
            self.adapter.log_valid_until = (
                self.last_event_at + STALE_AFTER_SECONDS if self.last_event_at is not None else None
            )
            self.adapter.sync_revision()
            if self.adapter.log_health != "live" or self.adapter.state.game_over:
                self.adapter.last_gated_summary = None
            return len(events)

    async def run(self) -> None:
        while True:
            try:
                await self.poll()
            except Exception as exc:
                # A transient file/session failure must not kill the polling task.
                self._error = True
                self.adapter.log_health = "error"
                self.adapter.deck_unavailable = True
                self.adapter.sync_revision()
                self.adapter.last_gated_summary = None
                logging.warning("Log poll failed (%s)", type(exc).__name__)
            await asyncio.sleep(self.watcher.interval)
