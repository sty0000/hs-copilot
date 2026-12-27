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
        """)

    def enabled(self) -> bool:
        row = self.db.execute("SELECT enabled FROM tracker_settings WHERE id=1").fetchone()
        return row is not None and row[0] == 1

    def _matchups_enabled(self) -> bool:
        row = self.db.execute("SELECT enabled FROM tracker_matchup_settings WHERE id=1").fetchone()
        return row is not None and row[0] == 1

    def configure(self, enabled: bool, matchups: bool = False) -> None:
        if type(enabled) is not bool or type(matchups) is not bool:
            raise ValueError("History settings must be booleans")
        if matchups and not (enabled and self.enabled()):
            raise ValueError("Enable basic results before saving matchups")
        with self.db:
            self.db.execute("INSERT INTO tracker_settings VALUES(1, ?) "
                            "ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled", (enabled,))
            self.db.execute("INSERT INTO tracker_matchup_settings VALUES(1, ?) "
                            "ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled", (matchups,))

    def record(self, key: str, outcome: str, matchup: OpeningMatchup | None = None) -> None:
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
                if (inserted.rowcount == 1 and outcome != "spectator" and isinstance(matchup, OpeningMatchup)
                        and _valid_class(matchup.own) and _valid_class(matchup.opponent)
                        and (matchup.first is None or type(matchup.first) is bool) and self._matchups_enabled()):
                    self.db.execute("INSERT INTO tracker_matchups VALUES(?, ?, ?, ?)",
                                    (key, matchup.own, matchup.opponent, matchup.first))
        except sqlite3.Error:
            # A storage failure must not interrupt the log consumer or leak the event.
            self.write_error = True

    def _matchup_summary(self) -> dict:
        groups = self.db.execute("""
            SELECT own, opponent, went_first, SUM(outcome='win'), SUM(outcome='loss'),
                   SUM(outcome='tie'), SUM(outcome='unknown')
            FROM tracker_matchups JOIN tracker_results USING(game_key)
            WHERE outcome IN ('win','loss','tie','unknown')
            GROUP BY own, opponent, went_first ORDER BY own, opponent, went_first
        """)
        recent = self.db.execute("""
            SELECT own, opponent, went_first, outcome
            FROM tracker_matchups JOIN tracker_results USING(game_key)
            WHERE outcome IN ('win','loss','tie','unknown')
            ORDER BY tracker_results.rowid DESC LIMIT 10
        """)

        def rows(cursor, fields):
            for own, opponent, first, *values in cursor:
                if _valid_class(own) and _valid_class(opponent) and first in (0, 1, None):
                    yield {"own": own, "opponent": opponent, "first": None if first is None else bool(first),
                           **dict(zip(fields, values, strict=True))}

        return {"enabled": self.enabled() and self._matchups_enabled(),
                "groups": list(rows(groups, ("win", "loss", "tie", "unknown"))),
                "recent": list(rows(recent, ("outcome",)))}

    def summary(self) -> dict:
        counts = dict.fromkeys(OUTCOMES, 0)
        for outcome, count in self.db.execute("SELECT outcome, COUNT(*) FROM tracker_results GROUP BY outcome"):
            if outcome in counts:
                counts[outcome] = count
        decisions = counts["win"] + counts["loss"]
        recent = self.db.execute("SELECT outcome FROM tracker_results ORDER BY rowid DESC LIMIT 10")
        return {"enabled": self.enabled(), "counts": counts, "write_error": self.write_error,
                "win_rate": counts["win"] / decisions if decisions else None,
                "recent": [row[0] for row in recent if row[0] in counts],
                "matchups": self._matchup_summary()}
