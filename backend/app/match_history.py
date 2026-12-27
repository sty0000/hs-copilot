"""Opt-in, local outcome counters. No board, raw log or model data belongs here."""
from __future__ import annotations

import re
import sqlite3

from app.game.matchup import PLAYABLE_CLASSES, OpeningMatchup

OUTCOMES = ("win", "loss", "tie", "unknown", "spectator")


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

    def configure(self, enabled: bool, matchups: bool | None = None, versions: bool | None = None) -> None:
        if type(enabled) is not bool or any(v is not None and type(v) is not bool for v in (matchups, versions)):
            raise ValueError("History settings must be booleans")
        if (matchups or versions) and not (enabled and self.enabled()):
            raise ValueError("Enable basic results before saving details")
        # A change to one optional setting cannot grant or revoke the other.
        if not enabled or not self.enabled():
            matchups = versions = False
        with self.db:
            self.db.execute("INSERT INTO tracker_settings VALUES(1, ?) "
                            "ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled", (enabled,))
            if matchups is not None:
                self.db.execute("INSERT INTO tracker_matchup_settings VALUES(1, ?) "
                                "ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled", (matchups,))
            if versions is not None:
                self.db.execute("INSERT INTO tracker_version_settings VALUES(1, ?) "
                                "ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled", (versions,))

    def record(self, key: str, outcome: str, matchup: OpeningMatchup | None = None,
               version: str | None = None) -> None:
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
                if (inserted.rowcount != 1 or outcome == "spectator" or not isinstance(matchup, OpeningMatchup)
                        or not _valid_class(matchup.own) or not _valid_class(matchup.opponent)
                        or (matchup.first is not None and type(matchup.first) is not bool)):
                    return
                if self._matchups_enabled():
                    self.db.execute("INSERT INTO tracker_matchups VALUES(?, ?, ?, ?)",
                                    (key, matchup.own, matchup.opponent, matchup.first))
                if type(version) is str and re.fullmatch("[0-9a-f]{64}", version) and self._versions_enabled():
                    self.db.execute("INSERT INTO tracker_versions VALUES(?, ?)", (key, version))
        except sqlite3.Error:
            # A storage failure must not interrupt the log consumer or leak the event.
            self.write_error = True

    def breakdown(self, version: str | None = None) -> dict:
        # A player can opt into version stats without saving opening matchups.
        if version is None:
            source = "tracker_matchups JOIN tracker_results USING(game_key) WHERE"
            params = ()
        else:
            source = ("tracker_versions JOIN tracker_results USING(game_key) "
                      "LEFT JOIN tracker_matchups USING(game_key) WHERE version_key=? AND")
            params = (version,)
        groups = self.db.execute(f"""
            SELECT own, opponent, went_first, SUM(outcome='win'), SUM(outcome='loss'),
                   SUM(outcome='tie'), SUM(outcome='unknown')
            FROM {source} outcome IN ('win','loss','tie','unknown')
            GROUP BY own, opponent, went_first ORDER BY own, opponent, went_first
        """, params)
        recent = self.db.execute(f"""
            SELECT own, opponent, went_first, outcome
            FROM {source} outcome IN ('win','loss','tie','unknown')
            ORDER BY tracker_results.rowid DESC LIMIT 10
        """, params)

        def rows(cursor, fields):
            for own, opponent, first, *values in cursor:
                if _valid_class(own) and _valid_class(opponent) and first in (0, 1, None):
                    yield {"own": own, "opponent": opponent, "first": None if first is None else bool(first),
                           **dict(zip(fields, values, strict=True))}

        return {"groups": list(rows(groups, ("win", "loss", "tie", "unknown"))),
                "recent": list(rows(recent, ("outcome",)))}

    def summary(self) -> dict:
        counts = dict.fromkeys(OUTCOMES, 0)
        for outcome, count in self.db.execute("SELECT outcome, COUNT(*) FROM tracker_results GROUP BY outcome"):
            if outcome in counts:
                counts[outcome] = count
        decisions = counts["win"] + counts["loss"]
        recent = self.db.execute("SELECT outcome FROM tracker_results ORDER BY rowid DESC LIMIT 10")
        enabled = self.enabled()
        recorded = self.db.execute("SELECT COUNT(*) FROM tracker_versions").fetchone()[0]
        return {"enabled": enabled, "counts": counts, "write_error": self.write_error,
                "win_rate": counts["win"] / decisions if decisions else None,
                "recent": [row[0] for row in recent if row[0] in counts],
                "matchups": {"enabled": enabled and self._matchups_enabled(), **self.breakdown()},
                "versions": {"enabled": enabled and self._versions_enabled(), "recorded": recorded}}
