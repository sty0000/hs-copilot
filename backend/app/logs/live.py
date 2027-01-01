"""One consumer per app lifespan. Manual polls share its cursor and lock."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from app.game import StreamingStateAdapter
from app.game.mechanics import expand_effective_deck
from app.game.powerlog import LOG_RECORD, SPECTATOR_EXITS, spectator_marker
from .debug_log import TrackerDebugLogger
from .outcomes import OutcomeCursor
from .parsers import DecksLogParser, LogModeAdapter, log_clock
from .watcher import SESSION_PATTERN, HearthstoneLogWatcher

STALE_AFTER_SECONDS = 30


@dataclass
class _SpectatorWindow:
    """Only retain time evidence and visibility, never the watched entities."""
    clock: str | None
    watching: bool = True
    ordered: bool = True
    resumed: bool = False

    def observe(self, line: str, *, exiting: bool = False) -> None:
        at = log_clock(line)
        # A restarted cursor can repeat earlier records. Never move the high
        # water mark back, or certify an exit earlier than a watched event.
        if not at or (exiting and self.clock and at < self.clock):
            self.ordered = False
        if at:
            self.clock = max(self.clock or at, at)

    @property
    def exit_clock(self) -> str | None:
        return self.clock if self.ordered and not self.watching else None

    def skip_replayed_start(self, line: str) -> bool:
        record = LOG_RECORD.match(line)
        if not record or record["stream"] != "GameState":
            return False
        if self.watching:
            self.observe(line)
            return False  # The adapter ignores all records while spectating.
        # A rotated file can repeat a watched game without its opening
        # marker. Conflicting clocks cannot erase that earlier evidence.
        return (self.resumed and record["method"] == "DebugPrintPower"
                and record["body"].strip() == "CREATE_GAME"
                and (not self.clock or (log_clock(line) or "") <= self.clock))


class LiveLogs:
    def __init__(self, watcher: HearthstoneLogWatcher, adapter: StreamingStateAdapter, modes: LogModeAdapter,
                 resolve_deck: Callable[[list[int]], list[str]] | None = None,
                 on_finish: Callable[[str, str], None] | None = None,
                 debug_logger: TrackerDebugLogger | None = None):
        self._resolve_deck = resolve_deck
        self._on_finish = on_finish
        self.debug_logger = debug_logger
        self._outcomes = OutcomeCursor()
        self.watcher, self.adapter, self.modes = watcher, adapter, modes
        self._lock = asyncio.Lock()
        self.next_poll = asyncio.Event()
        self._session: Path | None = None
        self._deck_in_play = None
        self._ended_at: str | None = None
        self._allow_append = False
        self._queue_window: tuple[str | None, str | None] | None = None
        self._selected_at: str | None = None
        self._started_at: str | None = None
        # A temporarily inaccessible directory can make the watcher fall back
        # to a different session. Keep unresolved boundaries independent.
        self._spectators: dict[Path, _SpectatorWindow] = {}
        self._spectator: _SpectatorWindow | None = None
        # A Decks cursor can run ahead by several selections. Retain parsed
        # records only, never raw lines or player-supplied deck names.
        self._early: deque[tuple[str, DecksLogParser]] = deque()
        self._incoming: DecksLogParser | None = None
        self._last_queue_at: str | None = None
        self._clock_conflict = False
        self.last_event_at: float | None = None
        self._connected = False
        self._error = False

    def _stale_threshold(self) -> int:
        timeout = getattr(self.adapter, "turn_timeout", None)
        if (timeout is not None and 1 <= timeout <= 180
                and not self.adapter.state.game_over and self.adapter.has_zone_snapshot):
            return max(STALE_AFTER_SECONDS, timeout + 30)
        return STALE_AFTER_SECONDS

    def status(self) -> dict:
        threshold = self._stale_threshold()
        if self._error or self.adapter.parse_error:
            status = "error"
        elif not self._connected:
            status = "disconnected"
        elif self.last_event_at is None:
            status = "waiting"
        elif time.time() - self.last_event_at >= threshold:
            status = "stale"
        elif self.adapter.awaiting_player:
            status = "waiting"
        else:
            status = "live"
        result = {"connected": self._connected, "status": status,
                  "last_event_at": self.last_event_at, "stale_after_seconds": threshold}
        # Keep freshness independent of whether the game can still emit moves.
        if status in {"live", "stale"} and self.adapter.state.game_over:
            result["ended"] = True
        if status == "waiting" and self.last_event_at is not None and self.adapter.awaiting_perspective:
            result["wait_reason"] = "perspective"
        return result

    def _sync_active_deck(self) -> None:
        decks = self.modes.state.decks
        active_cards = expand_effective_deck(
            decks.card_ids if decks.complete else [],
            decks.sideboard_dbfs,
            decks.sideboard_cards,
            live_deck_hint=self.adapter.opening_deck_count or None,
        )
        expected = len(active_cards) if active_cards else decks.expected_size
        self.adapter.sync_deck_size(active_cards, expected_size=expected)

    def refresh_deck(self) -> None:
        """Reconcile a queued deck on either input change, without reading new logs."""
        decks = self.modes.state.decks
        if decks.dbf_ids and self._resolve_deck:
            decks.card_ids = self._resolve_deck(decks.dbf_ids)
            decks.complete = len(decks.card_ids) == len(decks.dbf_ids)
        if decks.sideboard_dbfs and self._resolve_deck:
            resolved_sb: dict[int, str] = {}
            for _, card_dbf in decks.sideboard_dbfs:
                if card_dbf not in resolved_sb:
                    ids = self._resolve_deck([card_dbf])
                    if len(ids) == 1:
                        resolved_sb[card_dbf] = ids[0]
            decks.sideboard_cards = resolved_sb
        else:
            decks.sideboard_cards = {}
        self._sync_active_deck()
        self.adapter.sync_revision()

    def _selection_matches(self) -> bool:
        # Power.log and Decks.log have independent cursors. After multiple
        # starts, even a complete list matching the opening hand can be old.
        if self._spectator is not None and (self._spectator.watching or not self.modes.decks.queue_clock):
            return False
        if self._queue_window is None:
            return True
        end, start = self._queue_window
        if self._allow_append and self._selected_at is None:
            # Preserve a split compact block in the proven append window.
            # Its ID and cards stay private until the code passes validation.
            return self.modes.decks.pending_compact_queue or self.modes.state.decks.ranked_deck_id is not None
        return bool(end and self._selected_at and start and end < self._selected_at < start)

    def _forget_deck(self, *, rejected_header: str | None = None) -> None:
        # A rejected timed selection still supersedes older entries. Retain
        # only its cursor so the second pass cannot revive an untimed prefix.
        self._selected_at = rejected_header
        self.modes.reset_deck()
        self.adapter.state.ranked_deck_id = None
        self.adapter.state.game_mode = self.modes.state.mode

    def finished_time(self) -> tuple[str, int] | None:
        """The folder dates the session. The end line supplies only a clock, even across midnight."""
        session = SESSION_PATTERN.fullmatch(self._session.name) if self._session else None
        if not session or not self._ended_at:
            return None
        try:
            day = datetime.strptime(session[1], "%Y_%m_%d_%H_%M_%S").date()
        except ValueError:
            return None
        return day.isoformat(), int(self._ended_at[:2]) // 6

    def finished_version(self) -> str | None:
        """Read the bound native selection at the instant the result is recorded."""
        # A cold poll pre-reads the whole selection, including code lines
        # written after the current game ended. Never backdate those lines.
        completed = self.modes.decks.queue_clock
        if (self._clock_conflict or not self._started_at or not self._ended_at or not self._selected_at
                or not completed or not self._selected_at <= completed < self._ended_at
                or not self._selected_at < self._started_at <= self._ended_at or not self._selection_matches()):
            return None
        return self.modes.decks.version

    def _stage_queue(self, line: str) -> str | None:
        """Read timed native blocks before processing any finishes in this poll."""
        if DecksLogParser.body(line) == DecksLogParser.QUEUE_HEADER:
            self._incoming = None
            at = log_clock(line)
            if not at:
                # Untimed replays still use the normal parser, but cannot
                # certify the preceding (possibly cancelled) timed selection.
                self._early.clear()
                self._forget_deck()
                return None
            # The clocks have no date. Once the Decks cursor goes backwards
            # we cannot align it to Power again until a fresh Decks cursor.
            if self._last_queue_at and at < self._last_queue_at:
                self._clock_conflict = True
                self._early.clear()
            self._last_queue_at = at
            self._incoming = DecksLogParser()
            if self._clock_conflict:
                self._forget_deck()
            else:
                self._early.append((at, self._incoming))
        parser = self._incoming
        if parser is None:
            return None
        parser.parse(line)
        # Timed headers can be adopted while their code is still pending.
        # A later line can invalidate that selection, but never a different
        # deck already in play while a future queue is being staged.
        if parser is self.modes.decks and not parser.queue_clock:
            self._forget_deck(rejected_header=self._selected_at)
        if not parser.reading_queue:
            self._incoming = None
        return self._last_queue_at

    def _adopt_queue(self) -> None:
        # Use the last eligible selection in file order. Retain later headers
        # for later starts, and expire old records even when the end is missing.
        chosen = None
        while self._early:
            if self._started_at and self._early[0][0] > self._started_at:
                break
            at, parser = self._early.popleft()
            if at == self._started_at:
                # The last selection may supersede a cancelled queue.
                chosen = None
                self._forget_deck()
            elif self._queue_window is None or (self._started_at and self._queue_window[0]
                                                and self._queue_window[0] < at):
                chosen = at, parser
        if chosen:
            self._selected_at, parser = chosen
            if not parser.queue_clock:
                self._forget_deck(rejected_header=self._selected_at)
                return
            self.modes.adopt_queue(parser)
            self.adapter.state.game_mode = self.modes.state.mode

    def _spectator_boundary(self, marker: str, line: str) -> None:
        # Resetting for a viewpoint change must not claim the next player's
        # selection. Leave timed Decks blocks staged until their CREATE_GAME.
        if self._spectator is None:
            self._spectator = _SpectatorWindow(self._ended_at or self._started_at)
            if self._session is not None:
                self._spectators[self._session] = self._spectator
        self._spectator.watching = marker not in SPECTATOR_EXITS
        self._spectator.observe(line, exiting=not self._spectator.watching)
        self._ended_at = self._spectator.exit_clock
        self._started_at = None
        self.last_event_at = None
        self._allow_append = False
        self._queue_window = (None, None)
        self._forget_deck()
        self._deck_in_play = self.modes.state.decks

    def _begin_game(self, line: str) -> None:
        self._started_at = log_clock(line)
        if self._deck_in_play is not None:
            self._queue_window = self._ended_at, self._started_at
            # Compact replays can prove a new selection by an append to the
            # same cursor after a known deck and a confirmed end. Always drop
            # the old object, even if the new selection will repeat its ID.
            self._allow_append = (self._queue_window == ("", None)
                                  and self._deck_in_play.ranked_deck_id is not None)
            if ((self._allow_append and self._deck_in_play is self.modes.state.decks)
                    or not self._selection_matches()):
                self._forget_deck()
        self._adopt_queue()
        self._ended_at = None
        self._deck_in_play = self.modes.state.decks

    def _debug_observe(self, source: str, line: str, *, spectating: bool = False) -> None:
        if self.debug_logger is None or not self.debug_logger.enabled:
            return
        try:
            self.debug_logger.observe_line(source, line, spectating=spectating, adapter=self.adapter)
        except Exception as exc:
            logging.warning("Tracker debug observe failed (%s)", type(exc).__name__)

    def _debug_inspect(self) -> None:
        if self.debug_logger is None or not self.debug_logger.enabled:
            return
        try:
            self.debug_logger.inspect_poll(
                self.adapter,
                self.modes,
                log_status=self.status(),
                poll_error=self._error,
            )
        except Exception as exc:
            logging.warning("Tracker debug inspect failed (%s)", type(exc).__name__)

    def _debug_poll_exception(self, exc_type: str) -> None:
        if self.debug_logger is None or not self.debug_logger.enabled:
            return
        try:
            self.debug_logger.record_poll_exception(
                exc_type,
                self.adapter,
                self.modes,
                log_status=self.status(),
            )
        except Exception as exc:
            logging.warning("Tracker debug exception log failed (%s)", type(exc).__name__)

    def _power_line_spectated(self, line: str, watching_before: bool) -> bool:
        watching_after = bool(self.adapter._spectating or (self._spectator and self._spectator.watching))
        resumed_unstarted = bool(self._spectator is not None and self._spectator.resumed and self._started_at is None)
        return (
            watching_before
            or watching_after
            or spectator_marker(line) is not None
            or bool(getattr(self.adapter, "_awaiting_create", False))
            or resumed_unstarted
        )

    async def poll(self) -> int:
        async with self._lock:
            events = await self.watcher.poll_once()
            # Expire requests even if a delayed poll brings fresh events with
            # the same visible position as the previous batch.
            if self.adapter.log_valid_until is not None and time.time() >= self.adapter.log_valid_until:
                self.adapter.sync_revision()
            session_changed = self._session != self.watcher.active_session
            if session_changed or self.watcher.deck_reset:
                self._early.clear()
                self._incoming = None
                self._last_queue_at = None
                self._clock_conflict = False
            if session_changed or self.watcher.power_reset:
                self._outcomes = OutcomeCursor()
                # A new cursor in the same session can still be showing a
                # spectator's game without repeating the initial marker.
                active = self.watcher.active_session
                self._spectator = self._spectators.get(active) if active else None
                if self._spectator:
                    self._spectator.resumed = True
                self.adapter.reset(spectating=bool(self._spectator and self._spectator.watching))
                # The old start no longer bounds incoming queues. Power.log
                # can stay empty for several polls before the next start.
                self._queue_window = None
                self._started_at = None
                self._allow_append = False
                # Decks.log can outlive Power.log. Only a new session clears
                # the last game boundary used to validate a pending selection.
                if session_changed:
                    self._selected_at = None
                    self.modes.reset()
                    self._deck_in_play = self.modes.state.decks if self._spectator else None
                    self._ended_at = self._spectator.exit_clock if self._spectator else None
                self._session = self.watcher.active_session
                self.last_event_at = None
            if self.watcher.deck_reset:
                self._forget_deck()
                self._allow_append = False
                if self._deck_in_play is not None:
                    self._deck_in_play = self.modes.state.decks
            elif self.watcher.power_reset:
                # A later queue can already have passed the Decks cursor when
                # we read the finished game. Validate it at the next start.
                pending = (self._ended_at is not None and (
                    self._deck_in_play is not self.modes.state.decks
                    or (self._selected_at and self._ended_at < self._selected_at)
                ))
                if not pending:
                    self._forget_deck()
            # The watcher returns Power first. Stage only native selections so
            # each end sees its own queue even on a cold read of multiple games.
            had_game = self._deck_in_play is not None
            previous_parser = self.modes.decks
            staged: set[int] = set()
            last_row: dict[str, int] = {}
            rejected_through = -1
            for i, (name, line, _) in enumerate(events):
                if name == "Decks.log" and (stamp := self._stage_queue(line)):
                    staged.add(i)
                    last_row[stamp] = i
                    if self._clock_conflict:
                        rejected_through = i
            if staged and self.last_event_at is not None and not self.adapter.state.game_over:
                self._adopt_queue()
            mtime = self.watcher.power_mtime
            self._connected = mtime is not None
            self._error = False
            event_time = min(time.time(), mtime) if mtime is not None else None
            for i, (name, line, _) in enumerate(events):
                try:
                    if name == "Power.log":
                        line = line.lstrip("\ufeff")
                        watching_before = bool(self.adapter._spectating or (self._spectator and self._spectator.watching))
                        if self._spectator and self._started_at is None and self._spectator.skip_replayed_start(line):
                            continue
                        previous = self.adapter.state
                        was_over = previous.game_over
                        if self.adapter.consume_power_line(line):
                            # Reading an old session at startup must not make it fresh.
                            self.last_event_at = event_time
                        if previous is not self.adapter.state:
                            marker = spectator_marker(line)
                            if marker is not None:
                                self._spectator_boundary(marker, line)
                            else:
                                self._begin_game(line)
                        elif not was_over and self.adapter.state.game_over:
                            # Empty marks an observed untimed end, None means no end.
                            self._ended_at = log_clock(line) or ""
                            if self._session and self._spectator:
                                self._spectators.pop(self._session, None)
                                self._spectator = None
                        if not self._power_line_spectated(line, watching_before):
                            self._debug_observe(name, line, spectating=False)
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
                        watching = bool(self.adapter._spectating or (self._spectator and self._spectator.watching))
                        self._debug_observe(name, line, spectating=watching)
                        if name == "Decks.log":
                            # Never feed older editor/replay lines into a newer
                            # (possibly partial) native selection. Apply its mode
                            # at the original cursor position, after LoadingScreen.
                            # A tied or rolled-back header invalidates the prefix
                            # even though it has no active parser to adopt.
                            if i <= max(rejected_through, last_row.get(self._started_at or "", -1)):
                                continue
                            active = last_row.get(self._selected_at or "", -1)
                            if i == active:
                                self.modes.adopt_queue(self.modes.decks)
                                self.adapter.state.game_mode = self.modes.state.mode
                            if i <= active or i in staged:
                                continue
                        before = self.modes.state.decks
                        cards = before.card_ids
                        mode = self.modes.apply(name, line)
                        if name == "Decks.log" and (mode.decks is not before or mode.decks.card_ids is not cards):
                            # Use the selection header, never the last card or a later editor line.
                            self._selected_at = log_clock(line)
                            self.modes.decks.version = None
                        self.adapter.state.game_mode = mode.mode
                        self.adapter.state.ranked_deck_id = mode.decks.ranked_deck_id
                except (ValueError, TypeError, LookupError, AttributeError):
                    if name == "Power.log":
                        self.adapter.parse_error = True
                        if not self._power_line_spectated(line, bool(self.adapter._spectating or (self._spectator and self._spectator.watching))):
                            self._debug_observe(name, line, spectating=False)
                    self._error = True
            # Limit cross-poll retention only after matching this batch.
            while len(self._early) > 16:
                self._early.popleft()
            deck_updated = any(name == "Decks.log" for name, _, _ in events)
            if deck_updated and not self.adapter.state.game_over and not self._selection_matches():
                self._forget_deck()
            if (self.watcher.deck_reset or self.watcher.power_reset or deck_updated
                    or self.modes.decks is not previous_parser):
                self.refresh_deck()
            elif events:
                self._sync_active_deck()
            if self.last_event_at is not None and (not self.adapter.state.game_over or not had_game):
                self._deck_in_play = self.modes.state.decks
                self.adapter.state.ranked_deck_id = self._deck_in_play.ranked_deck_id
            self.adapter.log_health = self.status()["status"]
            self.adapter.deck_unavailable = self.adapter.log_health != "live"
            self.adapter.log_valid_until = (
                self.last_event_at + self._stale_threshold() if self.last_event_at is not None else None
            )
            self.adapter.sync_revision()
            self._debug_inspect()
            if self.adapter.log_health != "live" or self.adapter.state.game_over:
                self.adapter.last_gated_summary = None
            return len(events)

    def notify_clients(self) -> None:
        """Wake waiting WebSocket listeners immediately after a control toggle."""
        self.next_poll.set()
        self.next_poll = asyncio.Event()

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
                self._debug_poll_exception(type(exc).__name__)
            # One shared tick per consumer cycle, including idle and failed reads.
            # Slow clients catch up to the latest state without queuing log data.
            self.next_poll.set()
            self.next_poll = asyncio.Event()
            await asyncio.sleep(self.watcher.interval)
