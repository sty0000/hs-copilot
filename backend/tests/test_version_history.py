"""Opt-in version statistics through the local HTTP API and synthetic logs."""
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from app import main
from test_diagnostics import no_background_poll
from test_live_logs import append_log, queued_deck
from test_opening_matchups import game

HISTORY = "/api/tracker/history"
VERSION = HISTORY + "/version"
HEADERS = {"X-Local-History": "local"}
EMPTY = {"groups": [], "recent": []}


@pytest.fixture
def logs(tmp_path, monkeypatch):
    session = tmp_path / "Logs" / "Hearthstone_2026_01_01_01_00_00"
    session.mkdir(parents=True)
    monkeypatch.setenv("HS_LOGS_DIR", str(session.parent))
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(tmp_path / "profile"))
    # Ensure only explicit HTTP polls can split a batch.
    monkeypatch.setattr(main.LiveLogs, "run", no_background_poll)
    return session / "Power.log", session / "Decks.log"


def queue(minute, last):
    lines = queued_deck(f"01:{minute:02d}:00", last)
    lines[1] = lines[1].replace("demo", "PRIVATE_NAME")
    lines[2] = lines[2].replace(f"Deck ID: {last}", "Deck ID: 778899")
    return lines


def play(minute, **kwargs):
    lines = game(**kwargs)
    return ("".join(lines[:-1]).replace("01:02:03", f"01:{minute:02d}:00"),
            lines[-1].replace("01:02:03", f"01:{minute + 1:02d}:00"))


@contextmanager
def tracker():
    with TestClient(main.app) as c:
        c.post("/api/tracker/mode", json={"enabled": True}).raise_for_status()
        yield c


def configure(c, enabled=True, **options):
    response = c.post(HISTORY, headers=HEADERS, json={"enabled": enabled, **options})
    response.raise_for_status()
    return response.json()


def poll(c):
    c.post("/api/logs/poll").raise_for_status()
    response = c.get(HISTORY, headers=HEADERS)
    response.raise_for_status()
    for secret in ("PRIVATE", "778899", "game_key", code(30), code(31)):
        assert secret not in response.text
    return response.json()


def code(last):
    return queue(1, last)[-1].split()[-1]


def version(c, last):
    response = c.post(VERSION, headers=HEADERS, json={"deckstring": code(last)})
    response.raise_for_status()
    return response.json()


def test_local_version_lookup_requires_consent_to_record_and_cannot_change_state(logs):
    power, decks = logs
    with tracker() as c:
        assert poll(c)["versions"] == {"enabled": False, "recorded": 0}
        for headers in ({}, {**HEADERS, "Origin": "null"}, {**HEADERS, "Origin": "https://example.org"}):
            assert c.post(VERSION, headers=headers, json={"deckstring": code(30)}).status_code == 403
        assert c.post(HISTORY, headers=HEADERS, json={"enabled": True, "versions": True}).status_code == 409
        assert not configure(c)["versions"]["enabled"]
        assert c.post(HISTORY, headers=HEADERS, json={"enabled": True, "versions": 1}).status_code == 422
        append_log(decks, *queue(1, 30))
        append_log(power, *play(2))
        assert poll(c)["recent"] == ["win"]
        assert configure(c, versions=True)["versions"]["enabled"]
        assert not configure(c, matchups=False)["matchups"]["enabled"]

    with tracker() as c:
        assert poll(c)["versions"] == {"enabled": True, "recorded": 0}
        append_log(decks, *queue(4, 30))
        append_log(power, *play(5, result="TIED"))
        before = poll(c)
        assert before["versions"]["recorded"] == 1
        revision = c.get("/api/state").json()["state_revision"]
        bad = c.post(VERSION, headers=HEADERS, json={"deckstring": "PRIVATE_NOTE"})
        assert bad.status_code == 422 and "PRIVATE_NOTE" not in bad.text
        anonymous = dict(own=None, opponent=None, first=None)
        expected = {"groups": [dict(anonymous, win=0, loss=0, tie=1, unknown=0)],
                    "recent": [dict(anonymous, outcome="tie")]}
        assert version(c, 30) == expected and version(c, 31) == EMPTY
        assert c.get("/api/state").json()["state_revision"] == revision
        assert c.get(HISTORY, headers=HEADERS).json() == before
        assert configure(c, False)["versions"] == {"enabled": False, "recorded": 1}
        assert not configure(c)["versions"]["enabled"]
        assert version(c, 30) == expected


@pytest.mark.parametrize("split", [False, True])
def test_same_deck_id_one_card_change_two_versions_and_replay(logs, split):
    power, decks = logs
    with tracker() as c:
        configure(c)
        configure(c, matchups=True)
        assert configure(c, versions=True)["matchups"]["enabled"]
        first, end = play(2)
        second, finish = play(5, result="LOST", opponent="HERO_03", starter=(3,))
        next_queue = queue(4, 31)
        append_log(decks, *queue(1, 30))
        append_log(power, first)
        if split:
            poll(c)
        append_log(decks, *next_queue[:-1])
        if split:
            assert poll(c)["recent"] == []
        append_log(power, end, second)
        if split:
            assert poll(c)["versions"]["recorded"] == 1
        append_log(decks, next_queue[-1])
        append_log(power, finish)
        stats = poll(c)
        assert stats["versions"]["recorded"] == 2 and stats["recent"] == ["loss", "win"]
        for last, opponent, first_player, result in ((30, "WARRIOR", False, "win"), (31, "ROGUE", True, "loss")):
            row = dict(own="MAGE", opponent=opponent, first=first_player)
            counts = dict(win=int(result == "win"), loss=int(result == "loss"), tie=0, unknown=0)
            assert version(c, last) == {"groups": [dict(row, **counts)], "recent": [dict(row, outcome=result)]}
    with tracker() as c:
        assert poll(c) == stats


@pytest.mark.parametrize("case", ["tied", "truncated", "invalid", "unbound", "untimed", "reversed"])
def test_unconfirmed_version_never_inherits_cancelled_selection(logs, case):
    power, decks = logs
    with tracker() as c:
        configure(c)
        configure(c, versions=True)
        latest = queue(3 if case == "tied" else 2, 31)
        if case == "truncated":
            latest.pop()
        elif case == "invalid":
            latest[-1] = latest[-1].replace(code(31), "AAEbad")
        elif case == "untimed":
            latest = [row.split(" ", 2)[-1] for row in latest]
        elif case == "reversed":
            latest = queue(0, 31)
        append_log(decks, *queue(1, 30), *latest)
        append_log(power, *play(3, ack=case != "unbound"))
        stats = poll(c)
        assert len(stats["recent"]) == 1 and stats["versions"]["recorded"] == 0
        assert version(c, 30) == version(c, 31) == EMPTY


def test_cold_read_matches_more_than_the_cross_poll_queue_limit(logs):
    power, decks = logs
    with tracker() as c:
        configure(c)
        configure(c, versions=True)
        for i in range(18):
            append_log(decks, *queue(1 + i * 3, 30 + i % 2))
            append_log(power, *play(2 + i * 3, result="LOST" if i % 2 else "WON"))
        assert poll(c)["versions"]["recorded"] == 18
        assert [row["outcome"] for row in version(c, 30)["recent"]] == ["win"] * 9
        assert [row["outcome"] for row in version(c, 31)["recent"]] == ["loss"] * 9


def test_queue_completed_after_settlement_cannot_relabel_either_game(logs):
    power, decks = logs
    with tracker() as c:
        configure(c)
        configure(c, versions=True)
        rows = queue(1, 30)
        append_log(decks, *rows[:-1])
        append_log(power, *play(2))
        assert poll(c)["versions"]["recorded"] == 0
        append_log(decks, rows[-1])
        append_log(power, *play(5, result="LOST"))
        assert poll(c)["versions"]["recorded"] == 0
    with tracker() as c:
        assert poll(c)["recent"] == ["loss", "win"]
        assert version(c, 30) == EMPTY


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("stamp,expected", [
    ("01:01:00", 1),            # same instant as the selection header
    ("01:02:59.999999999", 1),  # after start, still before settlement
    ("01:03:00", 0),
    ("01:03:00.000000001", 0),
    ("01:04:00", 0),
    ("01:00:59", 0),            # earlier than the header
    (None, 0),
])
def test_version_requires_a_confirmed_code_before_settlement(logs, split, stamp, expected):
    power, decks = logs
    rows = queue(1, 30)
    rows[-1] = (f"D {stamp} " if stamp else "") + rows[-1].split(" ", 2)[-1]
    with tracker() as c:
        configure(c)
        configure(c, versions=True)
        start, end = play(2)
        append_log(decks, *rows[:-1])
        append_log(power, start)
        if split:
            poll(c)
        append_log(decks, rows[-1])
        append_log(power, end)
        stats = poll(c)
        assert stats["recent"] == ["win"] and stats["versions"]["recorded"] == expected
        assert [row["outcome"] for row in version(c, 30)["recent"]] == ["win"] * expected
        assert poll(c) == stats


@pytest.mark.parametrize("late_index,prefix", [
    (1, "D 01:03:10 "), (2, "D 01:03:10 "), (3, "D 01:03:10 "),
    (1, "  D 01:03:10 "), (2, "D 01:03:10\t"), (2, "D 01:79:00 "),
])
def test_one_conflicting_queue_does_not_taint_the_next_finished_game(logs, late_index, prefix):
    power, decks = logs
    rows = queue(1, 30)
    rows[late_index] = prefix + rows[late_index].split(" ", 2)[-1]
    with tracker() as c:
        configure(c)
        configure(c, versions=True)
        append_log(decks, *rows, *queue(4, 31))
        append_log(power, *play(2), *play(5, result="LOST"))
        stats = poll(c)
        assert stats["recent"] == ["loss", "win"] and stats["versions"]["recorded"] == 1
        assert version(c, 30) == EMPTY
        assert [row["outcome"] for row in version(c, 31)["recent"]] == ["loss"]


@pytest.mark.parametrize("prefix", ["editor", "untimed", "compact", "gameplay"])
def test_preceding_lines_cannot_confuse_a_new_split_queue(logs, prefix):
    power, decks = logs
    with tracker() as c:
        configure(c)
        configure(c, versions=True)
        if prefix == "editor":
            append_log(decks, "D 01:00:00.0000000 Finished Editing Deck:\n")
        elif prefix == "untimed":
            append_log(decks, *(row.split(" ", 2)[-1].replace("778899", "123") for row in queue(0, 30)))
        elif prefix == "gameplay":
            append_log(power.with_name("LoadingScreen.log"), "Gameplay\n")
        else:
            append_log(decks, "selectedDeckId=123 DeckSize=30\n")
        start, end = play(2)
        selection = queue(1, 31)
        cut = 1 if prefix == "editor" else len(selection)
        append_log(decks, *selection[:cut])
        append_log(power, start)
        poll(c)
        if cut < len(selection):
            append_log(decks, *selection[cut:])
            poll(c)
        assert c.get("/api/state").json()["ranked_deck_id"] == "778899"
        assert c.get("/api/logs/status").json()["mode"] == "ranked"
        append_log(power, end)
        assert poll(c)["versions"]["recorded"] == 1
        assert version(c, 30) == EMPTY and version(c, 31)["recent"][0]["outcome"] == "win"


@pytest.mark.parametrize("prefix", ["compact", "untimed"])
@pytest.mark.parametrize("conflict", ["tie", "rollback"])
def test_rejected_queue_also_invalidates_earlier_replay_prefix(logs, prefix, conflict):
    power, decks = logs
    with tracker() as c:
        configure(c)
        configure(c, versions=True)
        if prefix == "compact":
            append_log(decks, "selectedDeckId=123 DeckSize=30\n", *["CardID=C\n"] * 30)
        else:
            append_log(decks, *(row.split(" ", 2)[-1] for row in queue(0, 30)))
        append_log(decks, *queue(2, 31))
        if conflict == "rollback":
            append_log(decks, *queue(1, 32))
        start, end = play(2)
        append_log(power, start)
        poll(c)
        snapshot = c.get("/api/state").json()
        assert snapshot["ranked_deck_id"] is None
        assert not snapshot["live_tracker"]["remaining_deck"]["exact"]
        append_log(power, end)
        assert poll(c)["versions"]["recorded"] == 0
