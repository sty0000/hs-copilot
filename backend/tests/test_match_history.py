"""Isolated opt-in history, without model inference or historical private inputs."""
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import main
from app.game.matchup import OpeningMatchup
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


@pytest.fixture
def db():
    connection = sqlite3.connect(":memory:")
    try:
        yield connection
    finally:
        connection.close()


def test_matchups_require_separate_consent_and_do_not_backfill_old_results(db):
    db.executescript("""
        CREATE TABLE tracker_settings(id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL);
        CREATE TABLE tracker_results(game_key TEXT PRIMARY KEY, outcome TEXT NOT NULL);
        INSERT INTO tracker_settings VALUES(1, 1);
    """)
    db.execute("INSERT INTO tracker_results VALUES(?, 'win')", ("a" * 64,))
    h = MatchHistory(db)
    opening = OpeningMatchup(own="MAGE", opponent="ROGUE", first=False)
    h.record("b" * 64, "tie", opening)
    assert h.summary()["matchups"] == {"enabled": False, "groups": [], "recent": []}
    assert all(len(row) == 2 for row in db.execute("SELECT * FROM tracker_results"))
    h.configure(True, matchups=True)
    h = MatchHistory(db)
    assert h.summary()["matchups"]["enabled"]
    for key in ("a", "b", "c"):
        h.record(key * 64, "loss", opening)
    h.record("c" * 64, "win", OpeningMatchup(own="PRIEST", opponent=None, first=True))
    assert h.summary()["recent"] == ["loss", "tie", "win"]
    recent = [{"own": "MAGE", "opponent": "ROGUE", "first": False, "outcome": "loss"}]
    assert h.summary()["matchups"]["recent"] == recent
    h.configure(False)
    h.record("d" * 64, "win", opening)
    assert not h.summary()["matchups"]["enabled"]
    with pytest.raises(ValueError):
        h.configure(True, matchups=True)
    assert not h.enabled()
    h.configure(True)
    with pytest.raises(ValueError):
        h.configure(False, matchups=True)
    h.record("e" * 64, "win", opening)
    assert h.summary()["recent"] == ["win", "loss", "tie", "win"]
    assert h.summary()["matchups"]["recent"] == recent


def test_matchup_counts_use_all_saved_details_and_recent_only_the_last_ten(db):
    h = MatchHistory(db)
    h.configure(True)
    h.configure(True, matchups=True)
    for i, result in enumerate(("win", "loss", "tie", "unknown") * 3):
        h.record(f"{i:064x}", result, OpeningMatchup(own="MAGE", opponent="ROGUE", first=True))
    h.record("a" * 64, "win", OpeningMatchup(own="MAGE", opponent="ROGUE", first=False))
    h.record("b" * 64, "loss", OpeningMatchup(own=None, opponent="DRUID", first=None))
    h.record("c" * 64, "spectator", OpeningMatchup(own="MAGE", opponent="ROGUE", first=True))
    h.record("d" * 64, "unknown")
    h.configure(True, matchups=False)
    h.record("e" * 64, "loss", OpeningMatchup(own="MAGE", opponent="ROGUE", first=True))
    stats = h.summary()["matchups"]
    assert not stats["enabled"]
    assert stats["groups"] == [
        dict(own=None, opponent="DRUID", first=None, win=0, loss=1, tie=0, unknown=0),
        dict(own="MAGE", opponent="ROGUE", first=False, win=1, loss=0, tie=0, unknown=0),
        dict(own="MAGE", opponent="ROGUE", first=True, win=3, loss=3, tie=3, unknown=3),
    ]
    assert [row["outcome"] for row in stats["recent"]] == ["loss", "win"] + ["unknown", "tie", "loss", "win"] * 2
    assert stats["recent"][0] == {"own": None, "opponent": "DRUID", "first": None, "outcome": "loss"}
    assert "a" * 64 not in str(stats)


def test_bad_matchup_data_cannot_replace_or_leak_into_basic_results(db):
    h = MatchHistory(db)
    h.configure(True)
    h.configure(True, matchups=True)
    for i, malformed in enumerate([
        OpeningMatchup(own="private-name", opponent=None, first=None),
        OpeningMatchup(own=None, opponent="NEUTRAL", first=True),
        OpeningMatchup(own=None, opponent=None, first=1),
        {"own": "MAGE", "opponent": "ROGUE", "first": True},
    ]):
        h.record(f"{i:064x}", "win", malformed)
    assert h.summary()["counts"]["win"] == 4
    assert db.execute("SELECT * FROM tracker_matchups").fetchall() == []
    db.execute("INSERT INTO tracker_matchups VALUES(?, 'private-name', NULL, NULL)", ("0" * 64,))
    assert h.summary()["matchups"] == {"enabled": True, "groups": [], "recent": []}


def test_matchup_write_failure_rolls_back_result_for_retry(db):
    h = MatchHistory(db)
    h.configure(True)
    h.configure(True, matchups=True)
    db.execute("""CREATE TRIGGER reject_details BEFORE INSERT ON tracker_matchups
                  BEGIN SELECT RAISE(ABORT, 'test failure'); END""")
    h.record("a" * 64, "win", OpeningMatchup(own="DRUID", opponent=None, first=True))
    stats = h.summary()
    assert stats["write_error"] and not stats["recent"] and not stats["matchups"]["recent"]
    h.record("a" * 64, "win")
    assert h.summary()["recent"] == ["win"]


def test_version_failure_is_atomic_and_invalid_or_spectator_keys_are_not_saved(db):
    history = MatchHistory(db)
    history.configure(True)
    history.configure(True, matchups=True, versions=True)
    perspective = OpeningMatchup("MAGE", None, True)
    version = "c" * 64
    db.execute("""CREATE TRIGGER reject_version BEFORE INSERT ON tracker_versions
                  BEGIN SELECT RAISE(ABORT, 'test failure'); END""")
    history.record("1" * 64, "win", perspective, version)
    stats = history.summary()
    assert stats["write_error"] and not stats["recent"] and not stats["matchups"]["recent"]
    history.record("2" * 64, "win", perspective, "private")
    history.record("3" * 64, "spectator", perspective, version)
    history.record("4" * 64, "unknown", None, version)
    assert history.summary()["recent"] == ["unknown", "spectator", "win"]
    assert not history.summary()["versions"]["recorded"]


def test_time_is_independent_and_only_valid_immutable_rows_are_dated(db):
    history = MatchHistory(db)
    perspective = OpeningMatchup("MAGE", None, True)
    timing = ("2024-02-29", 1)
    history.configure(True)
    history.record("a" * 64, "win", perspective, timing=timing)
    history.configure(True, times=True)
    history.record("a" * 64, "win", perspective, timing=timing)
    for i, invalid in enumerate([("2023-02-29", 1), ("private", 1), (timing[0], False),
                                 (timing[0], 4), timing[0], None]):
        history.record(f"{i:064x}", "loss", perspective, timing=invalid)
    history.record("b" * 64, "tie", perspective, timing=timing)
    history.record("b" * 64, "loss", perspective, timing=("2024-03-01", 2))
    history.record("c" * 64, "spectator", perspective, timing=timing)
    history.record("d" * 64, "unknown", None, timing=timing)
    assert history.summary()["times"] == {"enabled": True, "recorded": 1}
    assert history.filtered({"period": "morning"})["recent"] == [
        dict(own=None, opponent=None, first=None, outcome="tie", session_day=timing[0], period="morning")
    ]
    assert len(history.filtered({"period": "unknown"})["recent"]) == 8
    assert history.filtered({"since": "2024-03-01"})["groups"] == []
    assert history.filtered({"until": "2024-02-28"})["groups"] == []


def test_time_write_failure_rolls_back_all_consent_fields_and_result(db):
    history = MatchHistory(db)
    history.configure(True)
    history.configure(True, matchups=True, versions=True, times=True)
    db.execute("""CREATE TRIGGER reject_time BEFORE INSERT ON tracker_times
                  BEGIN SELECT RAISE(ABORT, 'test failure'); END""")
    history.record("a" * 64, "win", OpeningMatchup("MAGE", None, True), "b" * 64, ("2026-01-01", 0))
    stats = history.summary()
    assert stats["write_error"] and not stats["recent"] and not stats["matchups"]["recent"]
    assert not stats["times"]["recorded"] and not stats["versions"]["recorded"]
