"""Opt-in session dates and coarse finish periods through isolated HTTP replay."""
import pytest

from test_version_history import (
    EMPTY, HEADERS, HISTORY, append_log, code, configure, logs, play, poll, queue, tracker,
)

FILTER = HISTORY + "/filter"
DAY = "2026-01-01"
ANONYMOUS = dict(own=None, opponent=None, first=None)


def filtered(c, **filters):
    response = c.post(FILTER, headers=HEADERS, json=filters)
    response.raise_for_status()
    for secret in ("PRIVATE", "778899", "game_key", "Hearthstone_", "Power.log", code(30), code(31)):
        assert secret not in response.text
    return response.json()


def test_time_consent_is_independent_and_replay_does_not_backfill(logs):
    power, _ = logs
    with tracker() as c:
        assert poll(c)["times"] == {"enabled": False, "recorded": 0}
        assert c.post(HISTORY, headers=HEADERS, json={"enabled": True, "times": True}).status_code == 409
        assert not configure(c)["times"]["enabled"]
        assert c.post(HISTORY, headers=HEADERS, json={"enabled": True, "times": 1}).status_code == 422
        append_log(power, *play(2))
        assert poll(c)["recent"] == ["win"]
        configure(c, times=True)
    with tracker() as c:
        assert poll(c)["times"] == {"enabled": True, "recorded": 0}
        append_log(power, *play(4, result="TIED"))
        assert poll(c)["times"]["recorded"] == 1
        configure(c, matchups=True, versions=True)
        off = configure(c, False)
        assert not any(off[key]["enabled"] for key in ("times", "versions", "matchups"))
        assert not configure(c)["times"]["enabled"]
        append_log(power, *play(6, result="LOST"))
        assert poll(c)["times"] == {"enabled": False, "recorded": 1}
        rows = filtered(c)["recent"]
        assert rows == [
            dict(ANONYMOUS, outcome="loss", session_day=None, period=None),
            dict(ANONYMOUS, outcome="tie", session_day=DAY, period="night"),
            dict(ANONYMOUS, outcome="win", session_day=None, period=None),
        ]
        assert filtered(c, period="unknown")["recent"] == [rows[0], rows[2]]
        assert filtered(c, since=DAY, until=DAY)["recent"] == [rows[1]]


def test_same_clock_in_two_sessions_keeps_both_dates_on_restart(logs):
    power, _ = logs
    with tracker() as c:
        configure(c)
        configure(c, times=True)
        append_log(power, *play(2))
        assert poll(c)["times"]["recorded"] == 1
        next_day = power.parent.parent / "Hearthstone_2026_01_02_01_00_00" / "Power.log"
        next_day.parent.mkdir()
        append_log(next_day, *play(2, result="LOST"))
        assert poll(c)["times"]["recorded"] == 2
    with tracker() as c:
        assert poll(c)["times"]["recorded"] == 2
        for day, result in [(DAY, "win"), ("2026-01-02", "loss")]:
            assert filtered(c, since=day, until=day)["recent"] == [
                dict(ANONYMOUS, outcome=result, session_day=day, period="night")
            ]


def test_period_uses_complete_clock_even_after_midnight_without_matchups(logs):
    power, _ = logs
    cases = [
        ("05:50:00", "05:59:59", "night"), ("05:59:59", "06:00:00", "morning"),
        ("11:50:00", "11:59:59", "morning"), ("11:59:59", "12:00:00", "afternoon"),
        ("17:50:00", "17:59:59", "afternoon"), ("17:59:59", "18:00:00", "evening"),
        ("23:50:00", "23:59:59", "evening"), ("23:59:59", "00:00:00", "night"),
    ]
    with tracker() as c:
        configure(c)
        configure(c, times=True)
        for opened, finished, _ in cases:
            start, end = play(2)
            append_log(power, start.replace("01:02:00", opened), end.replace("01:03:00", finished))
        assert poll(c)["times"]["recorded"] == len(cases)
        assert filtered(c, own="unknown", opponent="unknown", first="unknown")["recent"] == [
            dict(ANONYMOUS, outcome="win", session_day=DAY, period=period)
            for _, _, period in reversed(cases)
        ]
        assert filtered(c, own="MAGE") == filtered(c, since="2026-01-02") == EMPTY


@pytest.mark.parametrize("missing", ["date", "clock", "binding"])
def test_incomplete_time_evidence_is_not_inferred(logs, missing):
    power, _ = logs
    if missing == "date":
        power = power.parent.parent / "Hearthstone_2026_02_30_01_00_00" / "Power.log"
        power.parent.mkdir()
    with tracker() as c:
        configure(c)
        configure(c, times=True)
        start, end = play(2, ack=missing != "binding")
        # Keep the Power record parseable, but outside the supported log clock precision.
        append_log(power, start, end.replace(".0000000", ".0000000000") if missing == "clock" else end)
        assert poll(c)["times"]["recorded"] == 0
        assert filtered(c, period="unknown")["recent"] == [
            dict(ANONYMOUS, outcome="unknown" if missing == "binding" else "win", session_day=None, period=None)
        ]


def test_combined_filters_precede_recent_limit_and_exclude_spectating(logs):
    power, decks = logs
    with tracker() as c:
        configure(c)
        configure(c, times=True, matchups=True, versions=True)
        append_log(decks, *queue(1, 30), *queue(4, 31))
        append_log(power, *play(2), *play(5))
        for minute in range(7, 27, 2):
            append_log(power, *play(minute, result="LOST", opponent="HERO_03", starter=(3,)))
        marker = "D 01:30:00.0000000 ================== "
        append_log(power, marker + "Start Spectator Game\n", marker + "Begin Spectating 1st player\n",
                   *play(31), marker.replace("01:30", "01:33") + "End Spectator Game\n")
        assert poll(c)["times"]["recorded"] == 12
        revision = c.get("/api/state").json()["state_revision"]
        assert [row["outcome"] for row in filtered(c)["recent"]] == ["loss"] * 10
        query = dict(deckstring=code(30), since=DAY, until=DAY, period="night",
                     own="MAGE", opponent="WARRIOR", first="second")
        row = dict(own="MAGE", opponent="WARRIOR", first=False)
        assert filtered(c, **query) == {
            "groups": [dict(row, win=1, loss=0, tie=0, unknown=0)],
            "recent": [dict(row, outcome="win", session_day=DAY, period="night")],
        }
        for key, value in dict(period="evening", own="ROGUE", opponent="ROGUE", first="first").items():
            assert filtered(c, **{**query, key: value}) == EMPTY
        assert c.get("/api/state").json()["state_revision"] == revision


def test_filters_require_local_access_and_reject_invalid_values_without_echo(logs):
    with tracker() as c:
        for headers in ({}, {**HEADERS, "Origin": "null"}, {**HEADERS, "Origin": "https://example.org"}):
            assert c.post(FILTER, headers=headers, json={}).status_code == 403
        for payload in ([], {"since": "2026-02-29"}, {"until": "20260101"},
                        {"since": DAY, "until": "2025-12-31"}, {"period": "unknown", "since": DAY},
                        {"period": "dawn"}, {"own": "mage"}, {"opponent": "PRIVATE"},
                        {"first": False}, {"deckstring": "PRIVATE"}, {"extra": "PRIVATE"}):
            response = c.post(FILTER, headers=HEADERS, json=payload)
            assert response.status_code == 422 and "PRIVATE" not in response.text
        assert filtered(c) == EMPTY
