"""Opt-in tracker mismatch debug logger.

Default OFF: performs zero filesystem I/O and retains zero raw log lines until
explicitly enabled via the UI toggle or ``HS_COPILOT_DEBUG_LOG=1``.

When enabled, writes sanitized UTF-8 JSONL diagnostic snapshots to
``<data_dir>/debug_logs/tracker_debug_YYYYMMDD.jsonl`` on either:
1. Automatic consistency/parsing anomalies detected after a live log poll.
2. Explicit manual mismatch reports triggered from the overlay or dashboard.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import Counter, deque
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from hearthstone.enums import GameTag as T, Zone
from hslog import packets

from app.game.mechanics import expand_effective_deck
from .parsers import DecksLogParser

VALID_CATEGORIES = ("deck", "hand", "counter", "secret", "board", "other")
CATEGORY_LABELS: dict[str, str] = {
    "deck": "牌库/余牌",
    "hand": "手牌/抽牌",
    "counter": "计数/机制",
    "secret": "奥秘/排除",
    "board": "场面/攻防",
    "other": "其他异常",
}

MAX_NOTE_LENGTH = 400
_MAX_LINE_LENGTH = 512
_MID_PACKET_DEFER_LIMIT = 2

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_GAME_ACCOUNT_RE = re.compile(r"GameAccountId=\[[^\]]*\]")
_PLAYER_NAME_RE = re.compile(r"PlayerName=[^,\r\n\]]+")
_BATTLETAG_KV_RE = re.compile(r"BattleTag=[^,\s\]]+")
_PLAYER_KV_RE = re.compile(r"\bPlayer=.*?(?=\s+[A-Za-z_]+=|[\r\n\],]|$)")
_TAG_CHANGE_PLAYER_RE = re.compile(
    r"(\bTAG_CHANGE\s+Entity=)(?!GameEntity\s+tag=)(?!\d+\s+tag=)(?!\[)([^\[\r\n]+?)(\s+tag=)"
)
_BATTLETAG_RE = re.compile(r"(?<![A-Za-z0-9_])[^\s\[\]\"'=,:;#]{1,32}#\d{3,10}(?![A-Za-z0-9_])")
_WIN_USER_PATH_RE = re.compile(r"[A-Za-z]:[\\/]Users[\\/][^\\/\s\"'<>|]+", re.IGNORECASE)
_POSIX_USER_PATH_RE = re.compile(r"(?:/Users/|/home/)[^/\s\"'<>|]+")
_LOG_PREFIX_RE = re.compile(r"^([DIEW]\s+[\d:.]+\s+)(.*)$")

# Strict allowlist for safe structural Decks.log records (never emit custom deck titles).
_DECK_ID_RE = re.compile(r"^(?:#\s*)?Deck ID:\s*\d+$")
_DECKSTRING_RE = re.compile(r"^AA[A-Za-z0-9+/]{4,1024}={0,2}$")
_DECK_META_COMMENT_RE = re.compile(r"^#\s*(?:Class|Format|Year|职业|模式|标准|狂野|幻变|经典)\s*[:：].*", re.IGNORECASE)
_DECK_STRUCTURED_RE = re.compile(r"(?:selected|active|current)[_ ]?deck(?:id)?\s*[=:]|\bCardID=", re.IGNORECASE)
_DECK_NAME_KV_RE = re.compile(r"(\b(?:deck_?name|name)\s*[=:]\s*)[^,\r\n]+", re.IGNORECASE)
_SHARD_RE = re.compile(r"^tracker_debug_(\d{8})(?:_(\d{3}))?\.jsonl$")

# Entity & card identity patterns for enforcing public-information-only visibility on buffered Power.log lines.
_PACKET_HEADER_RE = re.compile(r"\b(?:FULL_ENTITY|SHOW_ENTITY|CHANGE_ENTITY)\b")
_ENTITY_ID_RE = re.compile(
    r"\b(?:Creating\s+ID=|Updating\s+Entity=|Entity=|(?<!\w)id=)(\d+)\b|\"entity_id\"\s*:\s*(\d+)"
)
_HAS_CARD_IDENTITY_RE = re.compile(r"\b(?:CardID|cardId)=[^\s\]]+|\bentityName=.*?\sid=\d+|\"card_?[Ii]d\"\s*:\s*\"[^\"]+\"")
_CARD_ID_UPPER_RE = re.compile(r"\bCardID=[^\s\]]+")
_CARD_ID_CAMEL_RE = re.compile(r"\bcardId=[^\s\]]+")
_ENTITY_NAME_RE = re.compile(r"\bentityName=.*?(?=\s+id=\d+)")
_JSON_CARD_ID_RE = re.compile(r"\"card_?[Ii]d\"\s*:\s*\"[^\"]+\"")
_PUBLIC_ZONE_IN_LINE_RE = re.compile(r"\bzone=(?:PLAY|GRAVEYARD)\b")


def env_debug_enabled() -> bool:
    raw = os.environ.get("HS_COPILOT_DEBUG_LOG", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def sanitize_note(note: str) -> str:
    cleaned = _CONTROL_RE.sub("", note).strip()
    return cleaned[:MAX_NOTE_LENGTH]


def _is_low_signal_power_line(line: str) -> bool:
    """Drop redundant PowerTaskList mirror lines and noisy Options target enumerations."""
    if "PowerTaskList." in line:
        return True
    if "DebugPrintOptions()" in line and " target " in line:
        return True
    return False


def _redact_common(text: str) -> str:
    text = _WIN_USER_PATH_RE.sub("<USER_DIR>", text)
    text = _POSIX_USER_PATH_RE.sub("<USER_DIR>", text)
    text = _GAME_ACCOUNT_RE.sub("GameAccountId=[REDACTED]", text)
    text = _PLAYER_NAME_RE.sub("PlayerName=<PLAYER>", text)
    text = _BATTLETAG_KV_RE.sub("BattleTag=<PLAYER>", text)
    text = _PLAYER_KV_RE.sub("Player=<PLAYER>", text)
    text = _TAG_CHANGE_PLAYER_RE.sub(r"\1<PLAYER>\3", text)
    text = _BATTLETAG_RE.sub("<PLAYER>", text)
    return text


def _redact_card_identity(text: str) -> str:
    """Replace card identities on concealed Power.log records with <CONCEALED>."""
    text = _CARD_ID_UPPER_RE.sub("CardID=<CONCEALED>", text)
    text = _CARD_ID_CAMEL_RE.sub("cardId=<CONCEALED>", text)
    text = _ENTITY_NAME_RE.sub("entityName=<CONCEALED>", text)
    text = _JSON_CARD_ID_RE.sub('"card_id":"<CONCEALED>"', text)
    return text


def _extract_entity_id(text: str) -> int | None:
    match = _ENTITY_ID_RE.search(text)
    if not match:
        return None
    raw = match.group(1) or match.group(2)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _extract_card_id(text: str) -> str | None:
    match = _CARD_ID_UPPER_RE.search(text)
    if match:
        val = match.group(0).split("=", 1)[1].strip()
        if val and val != "<CONCEALED>":
            return val
    match = _CARD_ID_CAMEL_RE.search(text)
    if match:
        val = match.group(0).split("=", 1)[1].strip()
        if val and val != "<CONCEALED>":
            return val
    return None


def _is_entity_identity_public(adapter: Any, eid: int | None, expected_card_id: str | None = None) -> bool:
    """Mirror StreamingStateAdapter's public-information visibility policy."""
    if adapter is None or eid is None:
        return False
    invalid_show = getattr(adapter, "_invalid_show", None)
    if invalid_show is not None:
        try:
            raw_ent = getattr(invalid_show, "entity", None)
            if raw_ent == eid or getattr(raw_ent, "id", None) == eid:
                return False
        except Exception:
            pass
    my_pid = getattr(adapter, "_my_player_id", None)
    if my_pid is None:
        return False
    concealed = getattr(adapter, "_concealed_ids", ())
    tags = getattr(adapter, "_entity_tags", {}).get(eid)
    if not tags:
        # Compact JSON replays may populate instances without _entity_tags.
        inst = getattr(getattr(adapter, "instances", None), "cards", {}).get(eid)
        if inst is None:
            return False
        if inst.controller == "me":
            return bool(inst.card_id) and (expected_card_id is None or inst.card_id == expected_card_id)
        return eid not in concealed and inst.zone in {"PLAY", "GRAVEYARD"}
    controller = tags.get(T.CONTROLLER)
    if controller is None:
        return False
    accepted_card = getattr(adapter, "_entity_cards", {}).get(eid)
    if expected_card_id is not None and accepted_card != expected_card_id:
        return False
    if controller == my_pid:
        return bool(accepted_card)
    return eid not in concealed and tags.get(T.ZONE) in (Zone.PLAY, Zone.GRAVEYARD)


def sanitize_log_line(line: str, *, source: str = "Power.log") -> str:
    """Strip control characters and redact account/player/deck-name/host-path identifiers."""
    text = line.lstrip("\ufeff").replace("\r", " ").replace("\n", " ")
    text = _CONTROL_RE.sub("", text).strip()
    if not text:
        return ""
    if source == "Decks.log":
        prefix_match = _LOG_PREFIX_RE.match(text)
        prefix = prefix_match.group(1) if prefix_match else ""
        body = (prefix_match.group(2) if prefix_match else text).strip()
        if not body:
            return ""
        if body in {DecksLogParser.QUEUE_HEADER, "EndDeck"} or _DECK_ID_RE.fullmatch(body) or _DECKSTRING_RE.fullmatch(body):
            text = f"{prefix}{body}"
        elif _DECK_META_COMMENT_RE.fullmatch(body):
            text = f"{prefix}{body}"
        elif _DECK_STRUCTURED_RE.search(body):
            text = f"{prefix}{_DECK_NAME_KV_RE.sub(r'\1<DECK_NAME>', body)}"
        elif body.startswith("{"):
            try:
                parsed = json.loads(body)
            except (json.JSONDecodeError, TypeError):
                parsed = None
            if isinstance(parsed, dict):
                for key in ("name", "deckName", "deck_name"):
                    if key in parsed and parsed[key]:
                        parsed[key] = "<DECK_NAME>"
                text = f"{prefix}{json.dumps(parsed, ensure_ascii=False, separators=(',', ':'))}"
            else:
                text = f"{prefix}<DECK_NAME>"
        else:
            # Allowlist policy: any free-form Decks.log line (bare deck name after
            # Finding/Editing/Deleted headers or ### custom title) is redacted.
            text = f"{prefix}<DECK_NAME>"
    text = _redact_common(text)
    if len(text) > _MAX_LINE_LENGTH:
        return text[:_MAX_LINE_LENGTH] + "…"
    return text


def _is_mid_packet(adapter: Any) -> bool:
    if getattr(adapter, "_active_inline_entity", None) is not None:
        return True
    parser = getattr(adapter, "_hslog_parser", None)
    ps = getattr(parser, "_parsing_state", None) if parser is not None else None
    return isinstance(getattr(ps, "current_block", None), (packets.Block, packets.SubSpell))


def _effective_deck_ids(adapter: Any, mode_adapter: Any) -> list[str]:
    deck = mode_adapter.state.decks
    return expand_effective_deck(
        deck.card_ids,
        deck.sideboard_dbfs,
        deck.sideboard_cards,
        live_deck_hint=adapter.opening_deck_count or adapter.public_deck_size,
    )


def _deck_diagnostics(
    adapter: Any,
    mode_adapter: Any,
    *,
    log_status: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], Counter[str], list[int], bool, list[str]]:
    deck = mode_adapter.state.decks
    effective_ids = _effective_deck_ids(adapter, mode_adapter)
    counts, unknown_eids, inst_exact = adapter.instances.remaining_detailed(effective_ids)
    size = adapter.public_deck_size
    if log_status is not None and "status" in log_status:
        fresh = log_status.get("status") == "live" and not adapter.deck_unavailable
    else:
        fresh = (
            adapter.log_health in (None, "live")
            and not adapter.deck_unavailable
            and (adapter.log_valid_until is None or time.time() < adapter.log_valid_until)
        )
    exact = (
        not adapter.manual_reference
        and not adapter.instances.unknown_original
        and not adapter.instances.unknown_transfer
        and inst_exact
        and size is not None
        and bool(effective_ids)
        and deck.complete
        and fresh
        and sum(counts.values()) + len(unknown_eids) == size
        and adapter.tracker_ready
    )
    unassigned = sorted({z.name for z in adapter._unassigned_zones.values()})
    if adapter.instances.unassigned("DECK") and "DECK" not in unassigned:
        unassigned.append("DECK")
    if adapter.instances.unassigned("HAND") and "HAND" not in unassigned:
        unassigned.append("HAND")
    unassigned.sort()
    diag = {
        "complete": bool(deck.complete),
        "received": len(deck.dbf_ids or deck.card_ids),
        "expected_size": deck.expected_size,
        "effective_size": len(effective_ids),
        "public_deck_size": size,
        "known_remaining": sum(counts.values()) if effective_ids else None,
        "unknown_generated_count": len(unknown_eids),
        "exact": exact,
        "unknown_original": bool(adapter.instances.unknown_original),
        "unknown_transfer": bool(adapter.instances.unknown_transfer),
        "ambiguous": bool(adapter.instances.ambiguous),
        "manual_reference": bool(adapter.manual_reference),
        "tracker_ready": bool(adapter.tracker_ready),
        "has_zone_snapshot": bool(adapter.has_zone_snapshot),
        "parse_error": bool(adapter.parse_error),
        "awaiting_player": bool(adapter.awaiting_player),
        "unassigned_zones": unassigned,
        "log_health": adapter.log_health,
        "deck_unavailable": bool(adapter.deck_unavailable),
        "opening_deck_count": int(adapter.opening_deck_count),
    }
    return diag, counts, unknown_eids, inst_exact, effective_ids


def _fallback_public_snapshot(adapter: Any, mode_adapter: Any) -> dict[str, Any]:
    state = adapter.state
    return {
        "match_id": state.match_id,
        "turn": state.turn,
        "mana": state.mana,
        "hero_health": state.hero_health,
        "opponent_health": state.opponent_health,
        "deck_size": adapter.public_deck_size,
        "opponent_deck_size": adapter.public_opponent_deck_size,
        "game_mode": mode_adapter.state.mode,
        "ranked_deck_id": state.ranked_deck_id or mode_adapter.state.decks.ranked_deck_id,
        "game_over": state.game_over,
        "hand": [card.card_id for card in state.hand],
        "board": [card.card_id for card in state.board],
        "opponent_board": [card.card_id for card in state.opponent_board],
        "own_played_count": len(getattr(state, "own_played_cards", state.played_cards)),
        "opponent_played_count": len(getattr(state, "opponent_played_cards", [])),
        "live_tracker": adapter.counters.snapshot(adapter),
    }


class TrackerDebugLogger:
    """Bounded, opt-in JSONL diagnostic logger for tracker mismatch analysis."""

    def __init__(
        self,
        *,
        log_dir: Path | Callable[[], Path] | None = None,
        enabled: bool = False,
        app_version: str = "0.2.0-rc.1",
        snapshot_builder: Callable[[Any, Any], dict[str, Any]] | None = None,
        max_recent_lines: int = 160,
        max_recent_events: int = 30,
        max_file_bytes: int = 5 * 1024 * 1024,
        max_daily_bytes: int = 20 * 1024 * 1024,
        retry_backoff_seconds: float = 5.0,
    ) -> None:
        self._lock = threading.Lock()
        self._log_dir = log_dir
        self._enabled = bool(enabled)
        self._app_version = app_version
        self._snapshot_builder = snapshot_builder
        self._max_recent_lines = max(16, int(max_recent_lines))
        self._max_recent_events = max(5, int(max_recent_events))
        self._max_file_bytes = max(1024, int(max_file_bytes))
        self._max_daily_bytes = max(self._max_file_bytes, int(max_daily_bytes))
        self._retry_backoff_seconds = max(0.0, float(retry_backoff_seconds))

        self._line_seq = 0
        self._event_seq = 0
        self._recent_lines: deque[dict[str, Any]] = deque(maxlen=self._max_recent_lines)
        self._pending_entity_entry: dict[str, Any] | None = None
        self._recent_events: deque[dict[str, Any]] = deque(maxlen=self._max_recent_events)
        self._seen_signatures: set[tuple[Any, ...]] = set()
        self._retry_after: dict[tuple[Any, ...], float] = {}
        self._current_scope: tuple[int, str | None] | None = None
        self._was_exact = False
        self._mid_packet_streak = 0
        self._auto_count = 0
        self._manual_count = 0
        self._dropped_count = 0
        self._last_log_file: str | None = None
        self._last_write_error: str | None = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    def configure(
        self,
        *,
        log_dir: Path | Callable[[], Path] | None = None,
        enabled: bool | None = None,
        snapshot_builder: Callable[[Any, Any], dict[str, Any]] | None = None,
        reset_history: bool = False,
        clear_log_dir: bool = False,
    ) -> None:
        with self._lock:
            if clear_log_dir:
                self._log_dir = None
            elif log_dir is not None:
                self._log_dir = log_dir
            if snapshot_builder is not None:
                self._snapshot_builder = snapshot_builder
            if reset_history:
                self._recent_events.clear()
                self._auto_count = 0
                self._manual_count = 0
                self._dropped_count = 0
                self._last_log_file = None
                self._last_write_error = None
                self._line_seq = 0
                self._event_seq = 0
            if enabled is not None:
                self._set_enabled_locked(bool(enabled))

    def set_enabled(self, enabled: bool) -> bool:
        with self._lock:
            self._set_enabled_locked(bool(enabled))
            return self._enabled

    def _set_enabled_locked(self, enabled: bool) -> None:
        changed = self._enabled != enabled
        self._enabled = enabled
        if not enabled:
            self._recent_lines.clear()
            self._pending_entity_entry = None
            self._seen_signatures.clear()
            self._retry_after.clear()
            self._current_scope = None
            self._was_exact = False
            self._mid_packet_streak = 0
            self._last_write_error = None
        elif changed:
            self._pending_entity_entry = None
            self._seen_signatures.clear()
            self._retry_after.clear()
            self._current_scope = None
            self._was_exact = False
            self._mid_packet_streak = 0
            self._last_write_error = None

    def _resolve_log_dir(self) -> Path:
        if callable(self._log_dir):
            return Path(self._log_dir())
        if self._log_dir is not None:
            return Path(self._log_dir)
        from app.knowledge.paths import get_database_path
        return get_database_path().parent / "debug_logs"

    def _finalize_pending_entity_locked(self, adapter: Any, *, force: bool = False) -> None:
        pending = self._pending_entity_entry
        if pending is None or adapter is None:
            return
        eid = pending.get("eid")
        if not force and getattr(adapter, "_active_inline_entity", None) == eid:
            # Inline packet still receiving trailing tags; only finalize once the packet ends.
            return
        # Inline entity packet has closed: confirm or scrub based on final adapter visibility.
        if not pending.get("scrubbed"):
            if _is_entity_identity_public(adapter, eid, pending.get("expected_card_id")):
                pending["confirmed_public"] = True
            else:
                pending["line"] = _redact_card_identity(pending["line"])
                pending["scrubbed"] = True
        self._pending_entity_entry = None

    def observe_line(
        self,
        source: str,
        line: str,
        *,
        spectating: bool = False,
        adapter: Any = None,
    ) -> None:
        if not self._enabled or spectating or not line.lstrip("\ufeff").strip():
            return
        if source == "Power.log" and _is_low_signal_power_line(line):
            return
        with self._lock:
            if not self._enabled:
                return
            cleaned = sanitize_log_line(line, source=source)
            if not cleaned:
                return
            is_header = source == "Power.log" and bool(_PACKET_HEADER_RE.search(cleaned))
            if source == "Power.log" and adapter is not None:
                self._finalize_pending_entity_locked(adapter, force=is_header)
            entry: dict[str, Any] = {"seq": 0, "src": source, "line": cleaned}
            if source == "Power.log" and _HAS_CARD_IDENTITY_RE.search(cleaned):
                eid = _extract_entity_id(cleaned)
                expected_card_id = _extract_card_id(cleaned)
                if adapter is not None:
                    if is_header:
                        # Defer final public confirmation until trailing tags of this packet complete,
                        # so PLAY reveals stay readable while hidden/disputed reveals are scrubbed.
                        entry["eid"] = eid
                        entry["expected_card_id"] = expected_card_id
                        entry["confirmed_public"] = False
                        self._pending_entity_entry = entry
                    elif _is_entity_identity_public(adapter, eid, expected_card_id):
                        entry["confirmed_public"] = True
                    else:
                        cleaned = _redact_card_identity(cleaned)
                        entry["line"] = cleaned
                        entry["scrubbed"] = True
                else:
                    entry["eid"] = eid
                    entry["expected_card_id"] = expected_card_id
                    entry["confirmed_public"] = False
            self._line_seq += 1
            entry["seq"] = self._line_seq
            self._recent_lines.append(entry)

    def _public_recent_lines_locked(self, adapter: Any) -> list[dict[str, Any]]:
        """Project buffered lines to public-only records, scrubbing any unconfirmed/concealed identities."""
        self._finalize_pending_entity_locked(adapter)
        projected: list[dict[str, Any]] = []
        for entry in self._recent_lines:
            line = entry["line"]
            if (
                entry["src"] == "Power.log"
                and not entry.get("confirmed_public")
                and not entry.get("scrubbed")
                and _HAS_CARD_IDENTITY_RE.search(line)
            ):
                eid = entry.get("eid")
                if not _is_entity_identity_public(adapter, eid, entry.get("expected_card_id")) and not (
                    eid is None and _PUBLIC_ZONE_IN_LINE_RE.search(line)
                ):
                    line = _redact_card_identity(line)
            projected.append({"seq": entry["seq"], "src": entry["src"], "line": line})
        return projected

    def _reset_match_scope_locked(self, draw_epoch: int, match_id: str | None) -> tuple[int, str | None]:
        scope = (draw_epoch, match_id)
        if scope != self._current_scope:
            self._current_scope = scope
            self._seen_signatures.clear()
            self._retry_after.clear()
            self._was_exact = False
            self._mid_packet_streak = 0
        return scope

    def _build_snapshot(self, adapter: Any, mode_adapter: Any) -> dict[str, Any]:
        if self._snapshot_builder is not None:
            try:
                return self._snapshot_builder(adapter, mode_adapter)
            except Exception:
                pass
        return _fallback_public_snapshot(adapter, mode_adapter)

    def _select_target_file_locked(self, directory: Path, day_stamp: str, payload_bytes: int) -> Path | None:
        """Select strictly chronological daily shard (never jump back to an older shard)."""
        base_name = f"tracker_debug_{day_stamp}"
        shards: list[tuple[int, Path]] = []
        total_bytes = 0
        for item in directory.glob(f"{base_name}*.jsonl"):
            match = _SHARD_RE.fullmatch(item.name)
            if not match or match.group(1) != day_stamp:
                continue
            index = int(match.group(2)) if match.group(2) is not None else 0
            shards.append((index, item))
            try:
                total_bytes += item.stat().st_size
            except OSError:
                continue
        if total_bytes + payload_bytes > self._max_daily_bytes:
            return None
        if not shards:
            return directory / f"{base_name}.jsonl"
        highest_index, latest_path = max(shards, key=lambda pair: pair[0])
        try:
            if latest_path.stat().st_size + payload_bytes <= self._max_file_bytes:
                return latest_path
        except OSError:
            return latest_path
        next_index = highest_index + 1
        if next_index > 999:
            return None
        return directory / f"{base_name}_{next_index:03d}.jsonl"

    def _write_record_locked(
        self,
        *,
        adapter: Any,
        kind: str,
        reason: str,
        category: str,
        summary: str,
        note: str,
        details: dict[str, Any],
        deck_diag: dict[str, Any],
        log_status: dict[str, Any] | None,
        snapshot: dict[str, Any],
        match_id: str | None,
        turn: int | None,
        raise_on_limit: bool = False,
    ) -> dict[str, Any] | None:
        now = datetime.now(timezone.utc)
        day_stamp = now.strftime("%Y%m%d")
        self._event_seq += 1
        event_id = f"{now.strftime('%Y%m%dT%H%M%SZ')}-{self._event_seq:04d}"
        record = {
            "schema_version": 1,
            "event_id": event_id,
            "recorded_at": now.isoformat().replace("+00:00", "Z"),
            "app_version": self._app_version,
            "kind": kind,
            "reason": reason,
            "category": category,
            "summary": summary,
            "note": note,
            "match_id": match_id,
            "turn": turn,
            "details": details,
            "deck_diagnostics": deck_diag,
            "log_status": log_status or {},
            "snapshot": snapshot,
            "recent_lines": self._public_recent_lines_locked(adapter),
        }
        serialized = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        payload_bytes = len(serialized.encode("utf-8"))

        directory = self._resolve_log_dir()
        try:
            directory.mkdir(parents=True, exist_ok=True)
            target = self._select_target_file_locked(directory, day_stamp, payload_bytes)
            if target is None:
                self._dropped_count += 1
                self._last_write_error = "daily_limit_reached"
                if raise_on_limit:
                    raise OverflowError("今日 Debug 日志已达体积上限，请清理后再记录")
                return None
            with target.open("a", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
        except OverflowError:
            raise
        except OSError as exc:
            self._dropped_count += 1
            self._last_write_error = type(exc).__name__
            logging.warning("Tracker debug log write failed (%s)", type(exc).__name__)
            if raise_on_limit:
                raise
            return None

        self._last_write_error = None
        self._last_log_file = target.name
        if kind == "auto":
            self._auto_count += 1
        else:
            self._manual_count += 1

        event_summary = {
            "event_id": event_id,
            "recorded_at": record["recorded_at"],
            "kind": kind,
            "reason": reason,
            "category": category,
            "summary": summary,
            "note": note,
            "match_id": match_id,
            "turn": turn,
            "log_file": target.name,
            "log_rel_path": f"debug_logs/{target.name}",
        }
        self._recent_events.appendleft(event_summary)
        return event_summary

    def inspect_poll(
        self,
        adapter: Any,
        mode_adapter: Any,
        *,
        log_status: dict[str, Any],
        poll_error: bool = False,
    ) -> list[dict[str, Any]]:
        """Inspect current live tracker state and log deduplicated mismatch anomalies."""
        if not self._enabled:
            return []
        with self._lock:
            if not self._enabled:
                return []
            self._finalize_pending_entity_locked(adapter)
            state = adapter.state
            match_id = state.match_id
            scope = self._reset_match_scope_locked(int(getattr(adapter, "draw_epoch", 0)), match_id)

            deck_diag, counts, unknown_eids, inst_exact, effective_ids = _deck_diagnostics(
                adapter, mode_adapter, log_status=log_status
            )
            deck = mode_adapter.state.decks
            size = adapter.public_deck_size
            anomalies: list[tuple[tuple[Any, ...], str, str, str, dict[str, Any]]] = []

            if adapter.parse_error:
                anomalies.append((
                    ("parse_error", scope),
                    "parse_error",
                    "other",
                    "Power.log 解析异常（parse_error）",
                    {"log_status": log_status.get("status")},
                ))
            if poll_error:
                anomalies.append((
                    ("poll_error", scope),
                    "poll_error",
                    "other",
                    "日志轮询处理异常（poll_error）",
                    {"log_status": log_status.get("status")},
                ))

            active_live = (
                not state.game_over
                and not adapter.awaiting_player
                and not getattr(adapter, "_spectating", False)
                and log_status.get("status") == "live"
            )

            mid_packet = _is_mid_packet(adapter)
            if mid_packet:
                self._mid_packet_streak += 1
            else:
                self._mid_packet_streak = 0

            deck_exact_lost_sig: tuple[Any, ...] | None = None
            clear_was_exact_without_lost_event = False

            # Defer consistency checks when Power.log flushed mid-entity/mid-block
            # across a poll boundary; still evaluate if stuck for > _MID_PACKET_DEFER_LIMIT polls.
            if active_live and (not mid_packet or self._mid_packet_streak > _MID_PACKET_DEFER_LIMIT):
                was_exact = self._was_exact
                specific_deck_reasons: set[str] = set()

                if (
                    not adapter.manual_reference
                    and adapter.tracker_ready
                    and deck.complete
                    and bool(effective_ids)
                    and size is not None
                    and not deck_diag["unknown_original"]
                    and not deck_diag["unknown_transfer"]
                ):
                    derived = sum(counts.values()) + len(unknown_eids)
                    if derived != size:
                        specific_deck_reasons.add("size_mismatch")
                        anomalies.append((
                            ("deck_size_mismatch", scope, size, sum(counts.values()), len(unknown_eids)),
                            "deck_size_mismatch",
                            "deck",
                            f"牌库张数对不上：公开牌库 {size} 张，推导余牌 {sum(counts.values())} + 未知衍生 {len(unknown_eids)} 张",
                            {
                                "public_deck_size": size,
                                "known_remaining": sum(counts.values()),
                                "unknown_generated_count": len(unknown_eids),
                                "was_exact": was_exact,
                            },
                        ))

                if not adapter.manual_reference and deck.complete and bool(effective_ids):
                    eff_counts = Counter(effective_ids)
                    known_originals = Counter(
                        c.original_id for c in adapter.instances.cards.values()
                        if c.original_owner == "me" and c.origin == "deck" and c.original_id
                    )
                    if not (known_originals <= eff_counts):
                        specific_deck_reasons.add("overdrawn_copies")
                        excess = {
                            cid: known_originals[cid] - eff_counts[cid]
                            for cid in sorted(known_originals)
                            if known_originals[cid] > eff_counts[cid]
                        }
                        anomalies.append((
                            ("deck_overdrawn_copies", scope, tuple(sorted(excess.items()))),
                            "deck_overdrawn_copies",
                            "deck",
                            "原始牌库副本数超限：" + "、".join(f"{k}(+{v})" for k, v in excess.items()),
                            {"excess_copies": excess, "was_exact": was_exact},
                        ))

                if adapter.manual_reference:
                    self._was_exact = False
                elif deck_diag["exact"]:
                    self._was_exact = True
                elif was_exact:
                    reasons: list[str] = []
                    if deck_diag["unknown_original"]:
                        reasons.append("unknown_original")
                    if deck_diag["unknown_transfer"]:
                        reasons.append("unknown_transfer")
                    if deck_diag["ambiguous"]:
                        reasons.append("ambiguous_instance")
                    if not deck.complete or not effective_ids:
                        reasons.append("deck_incomplete")
                    if size is None:
                        reasons.append("deck_size_unavailable")
                    if "overdrawn_copies" in specific_deck_reasons:
                        reasons.append("overdrawn_copies")
                    if "size_mismatch" in specific_deck_reasons:
                        reasons.append("size_mismatch")
                    if not adapter.tracker_ready:
                        reasons.append("tracker_not_ready")
                    if not inst_exact and not reasons:
                        reasons.append("unreliable_remaining")
                    if not reasons:
                        reasons.append("exact_lost")
                    reasons_key = tuple(sorted(set(reasons)))
                    if not (specific_deck_reasons and set(reasons_key) <= specific_deck_reasons):
                        deck_exact_lost_sig = ("deck_exact_lost", scope, reasons_key)
                        anomalies.append((
                            deck_exact_lost_sig,
                            "deck_exact_lost",
                            "deck",
                            f"牌库精确计数降级：{'、'.join(reasons_key)}",
                            {"reasons": list(reasons_key)},
                        ))
                    else:
                        clear_was_exact_without_lost_event = True

                if adapter.has_zone_snapshot and deck_diag["unassigned_zones"]:
                    zones = tuple(deck_diag["unassigned_zones"])
                    anomalies.append((
                        ("unassigned_zone", scope, zones),
                        "unassigned_zone",
                        "board",
                        f"存在未归属控制者的区域实体：{'、'.join(zones)}",
                        {"unassigned_zones": list(zones)},
                    ))

                if adapter.tracker_ready:
                    pending_draws = getattr(adapter, "_pending_draws", ())
                    named_hand_instances = sum(
                        1 for c in adapter.instances.cards.values()
                        if c.zone == "HAND" and c.controller == "me" and c.card_id
                        and c.entity_id not in pending_draws
                    )
                    own_hand_state = len(state.hand)
                    if named_hand_instances != own_hand_state:
                        anomalies.append((
                            ("own_hand_mismatch", scope, named_hand_instances, own_hand_state),
                            "own_hand_mismatch",
                            "hand",
                            f"己方手牌计数对不上：已知实例 {named_hand_instances} 张，可见手牌 {own_hand_state} 张",
                            {"named_hand_instances": named_hand_instances, "state_hand_len": own_hand_state},
                        ))

                    own_played_len = len(getattr(state, "own_played_cards", state.played_cards))
                    opp_played_len = len(getattr(state, "opponent_played_cards", []))
                    own_hist_len = sum(1 for _, side, _ in adapter.counters.plays if side == "me")
                    opp_hist_len = sum(1 for _, side, _ in adapter.counters.plays if side == "opponent")
                    if own_played_len != own_hist_len or opp_played_len != opp_hist_len:
                        anomalies.append((
                            ("played_history_mismatch", scope, own_played_len, own_hist_len, opp_played_len, opp_hist_len),
                            "played_history_mismatch",
                            "counter",
                            f"出牌历史与统计不一致：己方 {own_played_len}/{own_hist_len}，对手 {opp_played_len}/{opp_hist_len}",
                            {
                                "own_played_len": own_played_len,
                                "own_history_len": own_hist_len,
                                "opponent_played_len": opp_played_len,
                                "opponent_history_len": opp_hist_len,
                            },
                        ))

            now_mono = time.monotonic()
            new_anomalies = [
                item for item in anomalies
                if item[0] not in self._seen_signatures and now_mono >= self._retry_after.get(item[0], 0.0)
            ]
            if not new_anomalies:
                if clear_was_exact_without_lost_event:
                    self._was_exact = False
                return []

            snapshot = self._build_snapshot(adapter, mode_adapter)
            written: list[dict[str, Any]] = []
            written_sigs: set[tuple[Any, ...]] = set()
            for signature, reason, category, summary, details in new_anomalies:
                entry = self._write_record_locked(
                    adapter=adapter,
                    kind="auto",
                    reason=reason,
                    category=category,
                    summary=summary,
                    note="",
                    details=details,
                    deck_diag=deck_diag,
                    log_status=log_status,
                    snapshot=snapshot,
                    match_id=match_id,
                    turn=state.turn,
                )
                if entry is not None:
                    self._seen_signatures.add(signature)
                    self._retry_after.pop(signature, None)
                    written_sigs.add(signature)
                    written.append(entry)
                else:
                    self._retry_after[signature] = time.monotonic() + self._retry_backoff_seconds

            if (deck_exact_lost_sig is not None and deck_exact_lost_sig in written_sigs) or (
                clear_was_exact_without_lost_event and written
            ):
                self._was_exact = False
            return written

    def record_poll_exception(
        self,
        exc_type: str,
        adapter: Any,
        mode_adapter: Any,
        *,
        log_status: dict[str, Any],
    ) -> dict[str, Any] | None:
        if not self._enabled:
            return None
        with self._lock:
            if not self._enabled:
                return None
            state = adapter.state
            match_id = state.match_id
            scope = self._reset_match_scope_locked(int(getattr(adapter, "draw_epoch", 0)), match_id)
            sig = ("poll_exception", scope, exc_type)
            now_mono = time.monotonic()
            if sig in self._seen_signatures or now_mono < self._retry_after.get(sig, 0.0):
                return None
            deck_diag, _, _, _, _ = _deck_diagnostics(adapter, mode_adapter, log_status=log_status)
            snapshot = self._build_snapshot(adapter, mode_adapter)
            entry = self._write_record_locked(
                adapter=adapter,
                kind="auto",
                reason="poll_exception",
                category="other",
                summary=f"日志轮询任务抛出异常：{exc_type}",
                note="",
                details={"exception_type": exc_type},
                deck_diag=deck_diag,
                log_status=log_status,
                snapshot=snapshot,
                match_id=match_id,
                turn=state.turn,
            )
            if entry is not None:
                self._seen_signatures.add(sig)
                self._retry_after.pop(sig, None)
            else:
                self._retry_after[sig] = time.monotonic() + self._retry_backoff_seconds
            return entry

    def record_manual(
        self,
        adapter: Any,
        mode_adapter: Any,
        *,
        category: str = "other",
        note: str = "",
        log_status: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if category not in VALID_CATEGORIES:
            raise ValueError(f"无效的异常分类：{category}")
        if not isinstance(note, str):
            raise ValueError("备注必须为字符串")
        if len(note) > MAX_NOTE_LENGTH:
            raise ValueError(f"备注不能超过 {MAX_NOTE_LENGTH} 字")
        cleaned_note = sanitize_note(note)
        with self._lock:
            if not self._enabled:
                raise RuntimeError("请先开启记牌 Debug 开关")
            state = adapter.state
            deck_diag, _, _, _, _ = _deck_diagnostics(adapter, mode_adapter, log_status=log_status)
            snapshot = self._build_snapshot(adapter, mode_adapter)
            label = CATEGORY_LABELS[category]
            summary = f"手动标记（{label}）" + (f"：{cleaned_note[:40]}" if cleaned_note else "")
            entry = self._write_record_locked(
                adapter=adapter,
                kind="manual",
                reason="manual_report",
                category=category,
                summary=summary,
                note=cleaned_note,
                details={"category_label": label},
                deck_diag=deck_diag,
                log_status=log_status,
                snapshot=snapshot,
                match_id=state.match_id,
                turn=state.turn,
                raise_on_limit=True,
            )
            assert entry is not None
            return entry

    def status(self, *, service_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self._enabled,
                "log_file": self._last_log_file,
                "log_rel_path": f"debug_logs/{self._last_log_file}" if self._last_log_file else "debug_logs/",
                "auto_count": self._auto_count,
                "manual_count": self._manual_count,
                "dropped_count": self._dropped_count,
                "last_error": self._last_write_error,
                "recent_lines_buffered": len(self._recent_lines),
                "recent_events": list(self._recent_events)[:20],
                **({"service_id": service_id} if service_id is not None else {}),
            }
