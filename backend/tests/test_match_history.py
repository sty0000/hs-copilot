"""Isolated opt-in history, without model inference or historical private inputs."""
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import main
from app.match_history import MatchHistory

URL = "/api/tracker/history"
HEADERS = {"X-Local-History": "local"}


@pytest.fixture
def log(tmp_path, monkeypatch):
    logs = tmp_path / "Logs"
    session = logs / "Hearthstone_2026_01_01_01_00_00"
    session.mkdir(parents=True)
    monkeypatch.setenv("HS_LOGS_DIR", str(logs))
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(tmp_path / "profile"))

    def forbidden(*args, **kwargs):
        pytest.fail("A basic match result must never schedule a review or invoke a model")

    monkeypatch.setattr(main, "schedule_game_over_review", forbidden)
    monkeypatch.setattr(main.router, "complete", forbidden)
    return session / "Power.log"


def test_settings_and_results_only_accept_local_dashboard(log):
    with TestClient(main.app) as c:
        for headers in ({}, {**HEADERS, "Origin": "null"}, {**HEADERS, "Origin": "https://example.org"}):
            assert c.get(URL, headers=headers).status_code == 403
            assert c.post(URL, headers=headers, json={"enabled": True}).status_code == 403
        assert c.post(URL, headers=HEADERS, json={"enabled": "false"}).status_code == 422
        assert not c.get(URL, headers=HEADERS).json()["enabled"]
        assert c.post(URL, headers={**HEADERS, "Origin": "http://localhost:5173"},
                      json={"enabled": True}).json()["enabled"]


def test_two_games_in_one_poll_replay_truncate_and_disable(log):
    games = ("GAME_START match_id=private-one\nGAME_OVER result=win\n"
             "GAME_START match_id=private-two\nGAME_OVER result=loss\n")
    with TestClient(main.app) as c:
        assert c.post("/api/tracker/mode", json={"enabled": True}).status_code == 200
        assert c.post(URL, headers=HEADERS, json={"enabled": True}).json()["win_rate"] is None
        log.write_text(games, encoding="utf8")
        assert c.post("/api/logs/poll").status_code == 200
        before = c.get(URL, headers=HEADERS).json()
        assert before["recent"] == ["loss", "win"] and before["win_rate"] == 0.5
        assert "private" not in str(before)
        assert main.store.match_history() == []
        rows = main.store.connection.execute("SELECT * FROM tracker_results").fetchall()
        assert len(rows) == 2
        assert all(len(row) == 2 and len(row[0]) == 64 and "private" not in row[0] for row in rows)

    with TestClient(main.app) as c:
        c.post("/api/logs/poll")
        assert c.get(URL, headers=HEADERS).json() == before
        log.write_text("GAME_START match_id=unfinished\n", encoding="utf8")
        c.post("/api/logs/poll")
        log.write_text(games + "GAME_START match_id=three\nGAME_OVER\n", encoding="utf8")
        c.post("/api/logs/poll")
        stats = c.get(URL, headers=HEADERS).json()
        assert stats["recent"] == ["unknown", "loss", "win"] and stats["win_rate"] == 0.5
        assert not c.post(URL, headers=HEADERS, json={"enabled": False}).json()["enabled"]

    log.write_text("GAME_START match_id=four\nGAME_OVER result=tie\n", encoding="utf8")
    with TestClient(main.app) as c:
        c.post("/api/logs/poll")
        assert c.get(URL, headers=HEADERS).json() == {**stats, "enabled": False}


def test_default_off_known_denominator_unique_keys_and_storage_failure():
    db = sqlite3.connect(":memory:")
    try:
        history = MatchHistory(db)
        history.record("a" * 64, "loss")
        history.configure(True)
        history.record("raw-name", "loss")
        history.record("a" * 64, "nonpublic")
        for i, outcome in enumerate(("spectator", "tie", "unknown")):
            history.record(f"{i:064x}", outcome)
        assert history.summary()["win_rate"] is None
        history.record("a" * 64, "win")
        history.record("a" * 64, "loss")
        assert history.summary()["win_rate"] == 1
        assert history.summary()["counts"] == {"win": 1, "loss": 0, "tie": 1, "unknown": 1, "spectator": 1}
        db.execute("PRAGMA query_only = ON")
        history.record("b" * 64, "loss")
        assert history.summary()["write_error"]
        assert len(history.summary()["recent"]) == 4
    finally:
        db.close()
