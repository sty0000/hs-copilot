"""Synthetic Power and Decks cursors around the first game after spectating."""
import pytest

from app.game.replay_groups import split_games
from app.knowledge import KnowledgeStore
from test_live_logs import append_log, assert_no_odds, entity, local_action, opening, queued_deck
from test_live_outcomes import COMPLETE, tag
from test_version_history import EMPTY, configure, logs, play, poll, tracker, version


def marker(at, event):
    return f"D {at}.0000000 ================== {event}\n"


def watched_game():
    return [
        marker("01:01:00", "Start Spectator Game"),
        marker("01:01:01", "Begin Spectating 1st player"),
        *play(2, result="LOST"),
    ]


SWITCH = marker("01:03:30", "Begin Spectating 2nd player")
END = marker("01:04:00", "End Spectator Game")
WIN = (tag(3, "WON") + COMPLETE).replace("01:02:03", "01:07:00")


def own_opening():
    deck = [line for eid in range(7, 36) for line in entity(eid, "", CONTROLLER=2, ZONE="DECK")]
    return "".join(opening() + deck + local_action()).replace("01:02:03", "01:06:00")


@pytest.fixture
def session(logs, monkeypatch):
    def resolve(self, ids):
        return ["OWN" if i == 1 else f"C{i}" for i in ids]

    monkeypatch.setattr(KnowledgeStore, "resolve_deck_ids", resolve)
    return logs


def public_state(c):
    response = c.get("/api/state")
    response.raise_for_status()
    for hidden in ("PRIVATE_HAND", "PRIVATE_DECK", "LOCAL_", "ENEMY_HIDDEN", "SECRET_DECK"):
        assert hidden not in response.text
    state = response.json()
    assert state["tracker_only"]
    return state


def test_spectating_retires_previous_live_clock_and_deck_until_new_power(session):
    power, decks = session
    with tracker() as c:
        append_log(decks, *queued_deck("00:55:00", 30))
        append_log(power, own_opening().replace("01:06:00", "00:56:00"))
        poll(c)
        before = public_state(c)
        assert before["log_status"]["status"] == "live" and before["ranked_deck_id"] == "30"
        for boundary in [watched_game(), [SWITCH], [END]]:
            append_log(power, *boundary)
            poll(c)
            state = public_state(c)
            assert state["log_status"]["status"] == "waiting"
            assert state["log_status"]["last_event_at"] is None
            assert not state["hand"] and not state["ranked_deck_id"]
            assert_no_odds(state["live_tracker"]["remaining_deck"])
        append_log(decks, *queued_deck("01:05:00", 31))
        poll(c)
        assert not public_state(c)["ranked_deck_id"]
        append_log(power, own_opening())
        poll(c)
        after = public_state(c)
        assert after["log_status"]["status"] == "live" and after["ranked_deck_id"] == "31"


@pytest.mark.parametrize("ending", [
    "================== End Spectator Game\n",
    marker("00:59:00", "End Spectator Game"),
    END + marker("01:03:00", "End Spectator Mode"),
])
def test_missing_or_reversed_exit_clock_cannot_certify_a_selection(session, ending):
    power, decks = session
    with tracker() as c:
        append_log(decks, *queued_deck("01:05:00", 31))
        append_log(power, *watched_game(), SWITCH, ending, own_opening())
        poll(c)
        state = public_state(c)
        assert state["hand"] == ["OWN"] and state["ranked_deck_id"] is None
        assert_no_odds(state["live_tracker"]["remaining_deck"])


def test_similar_marker_does_not_end_spectating_and_publish_private_cards(session):
    power, _ = session
    with tracker() as c:
        append_log(power, *watched_game(), marker("01:04:00", "Invalid End Spectator Game"),
                   *play(5))
        poll(c)
        state = public_state(c)
        assert not state["hand"] and state["log_status"]["status"] == "waiting"
    assert not list(split_games(power.read_text(encoding="utf8").splitlines()))


@pytest.mark.parametrize("temporarily_offline", [False, True])
def test_same_session_power_rotation_stays_private_until_explicit_exit(session, monkeypatch, temporarily_offline):
    power, decks = session
    with tracker() as c:
        configure(c)
        append_log(power, *watched_game())
        assert not poll(c)["recent"]
        if temporarily_offline:
            with monkeypatch.context() as offline:
                offline.setattr("app.logs.watcher.newest_session", lambda root: None)
                assert not poll(c)["recent"]
                assert public_state(c)["log_status"]["status"] == "disconnected"
        # The replacement cursor may begin with a watched CREATE_GAME.
        power.write_text("".join(play(2)), encoding="utf8")
        saved = poll(c)
        watching = public_state(c)
        assert not saved["recent"] and not watching["hand"]
        assert watching["log_status"]["status"] == "waiting"
        append_log(power, END, own_opening())
        append_log(decks, *queued_deck("01:05:00", 31))
        assert not poll(c)["recent"]
        after = public_state(c)
        assert after["hand"] == ["OWN"] and after["ranked_deck_id"] == "31"


def test_a_new_session_does_not_inherit_spectator_mode(session):
    power, _ = session
    with tracker() as c:
        append_log(power, *watched_game())
        poll(c)
        new = power.parent.parent / "Hearthstone_2026_01_02_01_00_00"
        new.mkdir()
        append_log(new / "Power.log", own_opening())
        append_log(new / "Decks.log", *queued_deck("01:05:00", 31))
        poll(c)
        after = public_state(c)
        assert after["hand"] == ["OWN"] and after["ranked_deck_id"] == "31"


def test_older_directory_fallback_does_not_release_the_watched_session(session, monkeypatch):
    power, decks = session
    older = power.parent.parent / "Hearthstone_2025_12_31_23_00_00"
    older.mkdir()
    append_log(older / "Power.log", own_opening())
    with tracker() as c:
        configure(c)
        append_log(power, *watched_game())
        assert not poll(c)["recent"]
        with monkeypatch.context() as fallback:
            fallback.setattr("app.logs.watcher.newest_session", lambda root: older)
            poll(c)
        power.write_text("".join(play(2)), encoding="utf8")
        history = poll(c)
        assert not public_state(c)["hand"] and not history["recent"]
        append_log(power, END, own_opening())
        append_log(decks, *queued_deck("01:05:00", 31))
        poll(c)
        assert public_state(c)["ranked_deck_id"] == "31"


@pytest.mark.parametrize("encoding", ["utf8", "utf-8-sig"])
@pytest.mark.parametrize("reversed_exit", [False, True])
def test_replayed_watched_opening_before_known_exit_cannot_become_our_game(session, encoding, reversed_exit):
    power, decks = session
    with tracker() as c:
        configure(c)
        append_log(power, *watched_game(), END)
        if reversed_exit:
            append_log(power, marker("01:03:00", "End Spectator Mode"))
        assert poll(c)["recent"] == ["spectator"]
        power.write_text("".join(play(2)), encoding=encoding)
        history = poll(c)
        assert not public_state(c)["hand"] and history["recent"] == ["spectator"]
        append_log(power, own_opening())
        append_log(decks, *queued_deck("01:05:00", 31))
        poll(c)
        state = public_state(c)
        assert state["hand"] == ["OWN"]
        assert state["ranked_deck_id"] == (None if reversed_exit else "31")


def test_midnight_without_cursor_loss_keeps_own_perspective_but_not_exact_odds(session):
    power, decks = session
    with tracker() as c:
        append_log(power, *watched_game(), marker("23:59:58", "End Spectator Game"))
        poll(c)
        append_log(decks, *queued_deck("00:05:00", 31))
        append_log(power, own_opening().replace("01:06:00", "00:06:00"))
        poll(c)
        state = public_state(c)
        assert state["hand"] == ["OWN"] and state["ranked_deck_id"] is None
        assert_no_odds(state["live_tracker"]["remaining_deck"])


@pytest.mark.parametrize("fresh", [False, True])
def test_offline_after_exit_keeps_the_selection_lower_bound(session, monkeypatch, fresh):
    power, decks = session
    with tracker() as c:
        configure(c)
        configure(c, versions=True)
        append_log(decks, *queued_deck("01:00:00", 30))
        append_log(power, *watched_game(), END)
        assert poll(c)["recent"] == ["spectator"]
        with monkeypatch.context() as offline:
            offline.setattr("app.logs.watcher.newest_session", lambda root: None)
            poll(c)
        power.write_text(own_opening(), encoding="utf8")
        if fresh:
            append_log(decks, *queued_deck("01:05:00", 31))
        poll(c)
        state = public_state(c)
        assert state["ranked_deck_id"] == ("31" if fresh else None)
        assert state["live_tracker"]["remaining_deck"]["exact"] is fresh
        append_log(power, WIN)
        assert poll(c)["versions"]["recorded"] == int(fresh)
        assert version(c, 30) == EMPTY


@pytest.mark.parametrize("delivery", ["batch", "split"])
@pytest.mark.parametrize("reason", ["exit", "code", "valid"])
def test_watch_clock_and_code_must_not_run_backwards(session, delivery, reason):
    power, decks = session
    ending = marker("01:01:30", "End Spectator Game") if reason == "exit" else END
    selection = queued_deck("01:02:30" if reason == "exit" else "01:05:00", 31)
    if reason != "exit":
        selection[-1] = selection[-1].replace("01:05:00", "01:03:59" if reason == "code" else "01:06:15")
    with tracker() as c:
        configure(c)
        configure(c, versions=True)
        append_log(power, *watched_game(), ending, own_opening())
        append_log(decks, *selection[:-1])
        if delivery == "split":
            poll(c)
        append_log(decks, selection[-1])
        poll(c)
        state = public_state(c)
        valid = reason == "valid"
        assert state["ranked_deck_id"] == ("31" if valid else None)
        assert state["live_tracker"]["remaining_deck"]["exact"] is valid
        append_log(power, WIN)
        assert poll(c)["versions"]["recorded"] == int(valid)


@pytest.mark.parametrize("delivery", ["batch", "split", "decks_first", "late", "mode_exit"])
def test_first_own_game_restores_only_the_fresh_deck_and_records_its_version(session, delivery):
    power, decks = session
    selection = queued_deck("01:05:00", 31)
    with tracker() as c:
        configure(c)
        configure(c, versions=True)
        append_log(power, *watched_game())
        if delivery == "decks_first":
            append_log(decks, *selection)
        if delivery != "batch":
            assert poll(c)["recent"] == []
            watching = public_state(c)
            assert not watching["hand"] and not watching["live_tracker"]["draw_odds"]
            assert_no_odds(watching["live_tracker"]["remaining_deck"])
        append_log(power, SWITCH, END)
        if delivery == "mode_exit":
            append_log(power, marker("01:04:01", "End Spectator Mode"))
        if delivery == "split":
            assert poll(c)["recent"] == ["spectator"]
        if delivery not in ("decks_first", "late"):
            append_log(decks, *selection)
        if delivery == "split":
            poll(c)
        append_log(power, own_opening())
        if delivery == "late":
            poll(c)
            assert_no_odds(public_state(c)["live_tracker"]["remaining_deck"])
            append_log(decks, *selection)
        assert poll(c)["recent"] == ["spectator"]
        state = public_state(c)
        assert state["hand"] == ["OWN"] and state["ranked_deck_id"] == "31"
        live = state["live_tracker"]
        deck = live["remaining_deck"]
        assert deck["exact"] and deck["deck_size"] == 29
        assert {row["card_id"] for row in deck["cards"]} == {f"C{i}" for i in (*range(2, 30), 31)}
        assert all(row["next_draw"] == pytest.approx(1 / 29) for row in deck["cards"])
        assert all(row["within_draws"] == pytest.approx(3 / 29) for row in deck["cards"])
        assert live["draw_odds"]["1"]["3"] == pytest.approx(3 / 29)
        append_log(power, WIN)
        stats = poll(c)
        assert stats["recent"] == ["win", "spectator"] and stats["versions"]["recorded"] == 1
        saved = version(c, 31)
        assert [row["outcome"] for row in saved["recent"]] == ["win"]
    with tracker() as c:
        assert poll(c) == stats and version(c, 31) == saved


@pytest.mark.parametrize("selection", [None, "01:03:59", "01:04:00", "01:06:00", "01:06:01"])
def test_first_own_game_rejects_stale_tied_and_future_selections(session, selection):
    power, decks = session
    with tracker() as c:
        configure(c)
        configure(c, versions=True)
        append_log(decks, *queued_deck("01:00:30", 30))
        if selection:
            append_log(decks, *queued_deck(selection, 31))
        append_log(power, *watched_game(), SWITCH, END, own_opening())
        assert poll(c)["recent"] == ["spectator"]
        state = public_state(c)
        assert state["hand"] == ["OWN"] and state["ranked_deck_id"] is None
        live = state["live_tracker"]
        assert not live["remaining_deck"]["cards"] and not live["draw_odds"]
        assert_no_odds(live["remaining_deck"])
        append_log(power, WIN)
        stats = poll(c)
        assert stats["recent"] == ["win", "spectator"] and stats["versions"]["recorded"] == 0
        assert version(c, 30) == version(c, 31) == EMPTY
