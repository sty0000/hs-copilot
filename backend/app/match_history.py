"""Opt-in, local outcome counters. No board, raw log or model data belongs here."""
from __future__ import annotations

import re
import sqlite3
from datetime import date

from app.deck.preview import version_key
from app.game.matchup import PLAYABLE_CLASSES, OpeningMatchup

OUTCOMES = ("win", "loss", "tie", "unknown", "spectator")
PERIODS = ("night", "morning", "afternoon", "evening")
FORMATS = frozenset({"standard", "wild", "classic", "twist"})
GAME_TYPES = frozenset({"ranked", "casual", "arena", "brawl", "vs_ai", "friendly"})


def _valid_day(value: str) -> bool:
    try:
        return type(value) is str and len(value) == 10 and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _valid_time(value) -> bool:
    return (isinstance(value, tuple) and len(value) == 2 and _valid_day(value[0])
            and type(value[1]) is int and 0 <= value[1] < len(PERIODS))


def _valid_class(value: str | None) -> bool:
    return value is None or (type(value) is str and value in PLAYABLE_CLASSES)


class MatchHistory:
    def __init__(self, connection: sqlite3.Connection):
        self.db = connection
        self.write_error = False
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS tracker_settings(
                id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL CHECK(enabled IN (0,1))
            );
            CREATE TABLE IF NOT EXISTS tracker_results(
                game_key TEXT PRIMARY KEY NOT NULL,
                outcome TEXT NOT NULL CHECK(outcome IN ('win','loss','tie','unknown','spectator'))
            );
            CREATE TABLE IF NOT EXISTS tracker_matchup_settings(
                id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL CHECK(enabled IN (0,1))
            );
            CREATE TABLE IF NOT EXISTS tracker_matchups(
                game_key TEXT PRIMARY KEY NOT NULL REFERENCES tracker_results(game_key),
                own TEXT, opponent TEXT, went_first INTEGER CHECK(went_first IN (0,1))
            );
            CREATE TABLE IF NOT EXISTS tracker_version_settings(
                id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL CHECK(enabled IN (0,1))
            );
            CREATE TABLE IF NOT EXISTS tracker_versions(
                game_key TEXT PRIMARY KEY NOT NULL REFERENCES tracker_results(game_key),
                version_key TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS tracker_by_version ON tracker_versions(version_key);
            CREATE TABLE IF NOT EXISTS tracker_time_settings(
                id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL CHECK(enabled IN (0,1))
            );
            CREATE TABLE IF NOT EXISTS tracker_times(
                game_key TEXT PRIMARY KEY NOT NULL REFERENCES tracker_results(game_key),
                session_day TEXT NOT NULL, period INTEGER NOT NULL CHECK(period BETWEEN 0 AND 3)
            );
            CREATE INDEX IF NOT EXISTS tracker_by_day ON tracker_times(session_day);
            CREATE TABLE IF NOT EXISTS tracker_modes(
                game_key TEXT PRIMARY KEY NOT NULL REFERENCES tracker_results(game_key),
                format_type TEXT, game_type TEXT
            );
            CREATE INDEX IF NOT EXISTS tracker_by_mode ON tracker_modes(format_type, game_type);
        """)

    def enabled(self) -> bool:
        row = self.db.execute("SELECT enabled FROM tracker_settings WHERE id=1").fetchone()
        return row is not None and row[0] == 1

    def _matchups_enabled(self) -> bool:
        row = self.db.execute("SELECT enabled FROM tracker_matchup_settings WHERE id=1").fetchone()
        return row is not None and row[0] == 1

    def _versions_enabled(self) -> bool:
        row = self.db.execute("SELECT enabled FROM tracker_version_settings WHERE id=1").fetchone()
        return row is not None and row[0] == 1

    def _times_enabled(self) -> bool:
        row = self.db.execute("SELECT enabled FROM tracker_time_settings WHERE id=1").fetchone()
        return row is not None and row[0] == 1

    def configure(self, enabled: bool, matchups: bool | None = None, versions: bool | None = None,
                  times: bool | None = None) -> None:
        if type(enabled) is not bool or any(v is not None and type(v) is not bool for v in (matchups, versions, times)):
            raise ValueError("History settings must be booleans")
        if (matchups or versions or times) and not (enabled and self.enabled()):
            raise ValueError("Enable basic results before saving details")
        # Changing one optional setting must leave the others alone.
        if not enabled or not self.enabled():
            matchups = versions = times = False
        with self.db:
            self.db.execute("INSERT INTO tracker_settings VALUES(1, ?) "
                            "ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled", (enabled,))
            if matchups is not None:
                self.db.execute("INSERT INTO tracker_matchup_settings VALUES(1, ?) "
                                "ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled", (matchups,))
            if versions is not None:
                self.db.execute("INSERT INTO tracker_version_settings VALUES(1, ?) "
                                "ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled", (versions,))
            if times is not None:
                self.db.execute("INSERT INTO tracker_time_settings VALUES(1, ?) "
                                "ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled", (times,))

    def record(self, key: str, outcome: str, matchup: OpeningMatchup | None = None,
               version: str | None = None, timing: tuple[str, int] | None = None,
               *, format_type: str | None = None, game_type: str | None = None) -> None:
        if type(key) is not str or not re.fullmatch("[0-9a-f]{64}", key) or outcome not in OUTCOMES:
            return
        try:
            if not self.enabled():
                return
            with self.db:
                inserted = self.db.execute(
                    "INSERT INTO tracker_results VALUES(?, ?) ON CONFLICT(game_key) DO NOTHING", (key, outcome)
                )
                # Never backfill details for a result recorded before consent.
                if inserted.rowcount != 1 or outcome == "spectator":
                    return
                fmt = format_type if format_type in FORMATS else None
                gtype = game_type if game_type in GAME_TYPES else None
                if fmt or gtype:
                    self.db.execute("INSERT INTO tracker_modes VALUES(?, ?, ?)", (key, fmt, gtype))
                if (not isinstance(matchup, OpeningMatchup)
                        or not _valid_class(matchup.own) or not _valid_class(matchup.opponent)
                        or (matchup.first is not None and type(matchup.first) is not bool)):
                    return
                if self._matchups_enabled():
                    self.db.execute("INSERT INTO tracker_matchups VALUES(?, ?, ?, ?)",
                                    (key, matchup.own, matchup.opponent, matchup.first))
                if type(version) is str and re.fullmatch("[0-9a-f]{64}", version) and self._versions_enabled():
                    self.db.execute("INSERT INTO tracker_versions VALUES(?, ?)", (key, version))
                if _valid_time(timing) and self._times_enabled():
                    self.db.execute("INSERT INTO tracker_times VALUES(?, ?, ?)", (key, *timing))
        except sqlite3.Error:
            # A storage failure must not interrupt the log consumer or leak the event.
            self.write_error = True

    def filtered(self, filters: dict) -> dict:
        """Apply all predicates before grouping and limiting the matching recent games."""
        allowed = {"deckstring", "since", "until", "period", "own", "opponent", "first", "format", "game_type"}
        if (not isinstance(filters, dict) or not filters.keys() <= allowed
                or any(type(v) is not str for v in filters.values())):
            raise ValueError("Invalid history filters")
        source = ("tracker_results LEFT JOIN tracker_matchups USING(game_key) "
                  "LEFT JOIN tracker_times USING(game_key) "
                  "LEFT JOIN tracker_modes USING(game_key)")
        params = []
        where = ["outcome IN ('win','loss','tie','unknown')"]
        if "deckstring" in filters:
            source += " JOIN tracker_versions USING(game_key)"
            params.append(version_key(filters["deckstring"]))
            where.append("version_key=?")
        for key, operator in (("since", ">="), ("until", "<=")):
            if key in filters:
                if not _valid_day(filters[key]):
                    raise ValueError("Invalid session date")
                where.append(f"session_day {operator} ?")
                params.append(filters[key])
        if "since" in filters and "until" in filters and filters["since"] > filters["until"]:
            raise ValueError("Reversed interval")
        if "period" in filters:
            if filters["period"] == "unknown":
                if "since" in filters or "until" in filters:
                    raise ValueError("Unrecorded times have no date")
                where.append("period IS NULL")
            else:
                where.append("period=?")
                params.append(PERIODS.index(filters["period"]))
        for key, column in (("own", "own"), ("opponent", "opponent"), ("first", "went_first")):
            if key not in filters:
                continue
            value = filters[key]
            if value == "unknown":
                where.append(f"{column} IS NULL")
            else:
                if key == "first":
                    value = ("second", "first").index(value)
                elif not _valid_class(value):
                    raise ValueError("Invalid class")
                where.append(f"{column}=?")
                params.append(value)
        for key, column, valid in (("format", "format_type", FORMATS), ("game_type", "game_type", GAME_TYPES)):
            if key not in filters:
                continue
            value = filters[key]
            if value == "unknown":
                where.append(f"{column} IS NULL")
            elif value in valid:
                where.append(f"{column}=?")
                params.append(value)
            else:
                raise ValueError(f"Invalid {key}")
        return self._breakdown(source + " WHERE " + " AND ".join(where), tuple(params), include_time=True)

    def breakdown(self, version: str | None = None) -> dict:
        # A player can opt into version stats without saving opening matchups.
        if version is None:
            source = "tracker_matchups JOIN tracker_results USING(game_key) WHERE"
            params = ()
        else:
            source = ("tracker_versions JOIN tracker_results USING(game_key) "
                      "LEFT JOIN tracker_matchups USING(game_key) WHERE version_key=? AND")
            params = (version,)
        return self._breakdown(source + " outcome IN ('win','loss','tie','unknown')", params)

    def _breakdown(self, source: str, params: tuple, *, include_time: bool = False) -> dict:
        groups = self.db.execute(f"""
            SELECT own, opponent, went_first, SUM(outcome='win'), SUM(outcome='loss'),
                   SUM(outcome='tie'), SUM(outcome='unknown')
            FROM {source}
            GROUP BY own, opponent, went_first ORDER BY own, opponent, went_first
        """, params)
        extra = ", session_day, period" if include_time else ""
        recent = self.db.execute(f"""
            SELECT own, opponent, went_first, outcome{extra}
            FROM {source}
            ORDER BY tracker_results.rowid DESC LIMIT 10
        """, params)

        def rows(cursor, fields):
            for own, opponent, first, *values in cursor:
                if _valid_class(own) and _valid_class(opponent) and first in (0, 1, None):
                    yield {"own": own, "opponent": opponent, "first": None if first is None else bool(first),
                           **dict(zip(fields, values, strict=True))}

        recent_rows = list(rows(recent, ("outcome", "session_day", "period") if include_time else ("outcome",)))
        if include_time:
            for row in recent_rows:
                if _valid_time((row["session_day"], row["period"])):
                    row["period"] = PERIODS[row["period"]]
                else:
                    row["session_day"] = row["period"] = None
        return {"groups": list(rows(groups, ("win", "loss", "tie", "unknown"))), "recent": recent_rows}

    def summary(self) -> dict:
        counts = dict.fromkeys(OUTCOMES, 0)
        for outcome, count in self.db.execute("SELECT outcome, COUNT(*) FROM tracker_results GROUP BY outcome"):
            if outcome in counts:
                counts[outcome] = count
        decisions = counts["win"] + counts["loss"]
        recent = self.db.execute("SELECT outcome FROM tracker_results ORDER BY rowid DESC LIMIT 10")
        enabled = self.enabled()
        recorded = self.db.execute("SELECT COUNT(*) FROM tracker_versions").fetchone()[0]
        timed = self.db.execute("SELECT COUNT(*) FROM tracker_times").fetchone()[0]
        return {"enabled": enabled, "counts": counts, "write_error": self.write_error,
                "win_rate": counts["win"] / decisions if decisions else None,
                "recent": [row[0] for row in recent if row[0] in counts],
                "matchups": {"enabled": enabled and self._matchups_enabled(), **self.breakdown()},
                "times": {"enabled": enabled and self._times_enabled(), "recorded": timed},
                "versions": {"enabled": enabled and self._versions_enabled(), "recorded": recorded}}
