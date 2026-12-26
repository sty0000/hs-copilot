import logging

import pytest
from fastapi.testclient import TestClient

from app import coach_log, main
from test_powerlog_diff import block, change, entity, record
from test_replay_coach import game


@pytest.fixture
def console(monkeypatch, tmp_path):
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(tmp_path / "profile"))
    monkeypatch.setenv("HS_LOGS_DIR", str(tmp_path / "logs"))
    with TestClient(main.app) as client:
        stamp = client.get("/api/tracker/mode").json()

        def review(lines, number=1, **headers):
            data = "".join(lines).encode("utf8")
            return client.post("/api/coach/log", content=data, headers={
                "content-type": "application/octet-stream", "x-game-number": str(number),
                "x-local-coach": stamp["service_id"], "x-mode-epoch": str(stamp["mode_epoch"]), **headers})

        yield client, review


def test_selected_game_only_without_history_or_logging_private_data(console, caplog):
    client, review = console
    private = entity(8, "HIDDEN_PRIVATE", 2, zone="DECK")
    data = [record("TAG_CHANGE Entity=1 tag=STATE value=COMPLETE"),
            *game(before=[change(7, "TAUNT", 1)], target=7), *game(before=private)]
    with caplog.at_level(logging.WARNING):
        result = review(data, 2)
    assert result.status_code == 200
    report = result.json()
    assert report["game"] == report["lessons"][0]["game"] == 2
    assert report["attacks"] == 1 and not report["skipped"]
    for key in ("HIDDEN_PRIVATE", "GameAccountId", "SOLDIER", "FULL_ENTITY"):
        assert key not in result.text + caplog.text
    assert not client.get("/api/state").json()["hand"]


def test_reject_missing_ambiguous_and_incomplete_games(console):
    _, review = console
    for data, number in [(game(), 2), (game(), 0), (game() + game(), 1), (game(complete=False), 1),
                         (game() + [record("broken PRIVATE")], 1)]:
        result = review(data, number)
        assert result.status_code == 422 and "PRIVATE" not in result.text


def test_reset_or_a_new_action_after_settlement_cannot_extend_the_selected_game(console):
    _, review = console
    assert review(game(after=[record("RESET_GAME")])).status_code == 422
    assert review(game() + block("ATTACK", 6, 5, change(5, "DAMAGE", 7))).status_code == 422
    assert review(game() + [change(2, "PLAYSTATE", "WON")]).json()["attacks"] == 1


def test_mode_origin_length_and_restart_guard_before_parsing(console, monkeypatch):
    client, review = console
    monkeypatch.setattr(coach_log, "selected_game", lambda *_: pytest.fail("must not parse"))
    for origin in ("null", "https://example.org"):
        assert review(game(), origin=origin).status_code == 403
    assert review(game(), **{"x-local-coach": "old"}).status_code == 403
    assert review(game(), **{"content-length": str(coach_log.MAX_BYTES + 1)}).status_code == 413
    assert review(game(), **{"content-length": "2"}).status_code == 422
    assert client.post("/api/tracker/mode", json={"enabled": True}).status_code == 200
    assert review(game(), **{"x-mode-epoch": "1"}).status_code == 409
    assert client.post("/api/tracker/mode", json={"enabled": False}).status_code == 200
    assert review(game()).status_code == 409


def test_mode_switch_during_parse_suppresses_raw_warnings_and_cancels_lessons(console, monkeypatch, caplog):
    _, review = console
    original = coach_log.parse_powerlog

    def interrupted(lines, *, check):
        logging.warning("PRIVATE_ERROR")
        main.adapter.mode_epoch += 1
        return original(lines, check=check)

    monkeypatch.setattr(coach_log, "parse_powerlog", interrupted)
    previous = list(logging.root.filters)
    result = review(game())
    assert result.status_code == 409 and "PRIVATE_ERROR" not in caplog.text + result.text
    assert logging.root.filters == previous


def test_active_review_blocks_a_second_job(console):
    _, review = console
    with coach_log._busy:
        assert review(game()).status_code == 409
    assert review(game()).status_code == 200
