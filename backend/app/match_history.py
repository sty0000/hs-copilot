"""Opt-in, local outcome counters. No board, raw log or model data belongs here."""
from __future__ import annotations

import re
import sqlite3

OUTCOMES = ("win", "loss", "tie", "unknown", "spectator")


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
        """)

    def enabled(self) -> bool:
        row = self.db.execute("SELECT enabled FROM tracker_settings WHERE id=1").fetchone()
        return row is not None and row[0] == 1

    def configure(self, enabled: bool) -> None:
        with self.db:
            self.db.execute("INSERT INTO tracker_settings VALUES(1, ?) "
                            "ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled", (enabled,))

    def record(self, key: str, outcome: str) -> None:
        if not re.fullmatch("[0-9a-f]{64}", key) or outcome not in OUTCOMES:
            return
        try:
            if not self.enabled():
                return
            with self.db:
                self.db.execute("INSERT INTO tracker_results VALUES(?, ?) ON CONFLICT(game_key) DO NOTHING",
                                (key, outcome))
        except sqlite3.Error:
            # A storage failure must not interrupt the log consumer or leak the event.
            self.write_error = True

    def summary(self) -> dict:
        counts = dict.fromkeys(OUTCOMES, 0)
        for outcome, count in self.db.execute("SELECT outcome, COUNT(*) FROM tracker_results GROUP BY outcome"):
            if outcome in counts:
                counts[outcome] = count
        decisions = counts["win"] + counts["loss"]
        recent = self.db.execute("SELECT outcome FROM tracker_results ORDER BY rowid DESC LIMIT 10")
        return {"enabled": self.enabled(), "counts": counts, "write_error": self.write_error,
                "win_rate": counts["win"] / decisions if decisions else None,
                "recent": [row[0] for row in recent if row[0] in counts]}
