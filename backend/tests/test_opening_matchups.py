"""Only public opening heroes and a confirmed starter may enter matchup history."""
import json
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from app import main
from app.game import StreamingStateAdapter
from app.game.matchup import OpeningMatchup
from app.match_history import MatchHistory
from test_live_logs import entity, local_action, record
from test_live_outcomes import COMPLETE, tag
from test_mulligan_tracking import offer, send


def game(*, starter=(2,), opponent="HERO_01", own="TEST_SKIN", hero_zone="PLAY",
         hero_type="HERO", owner=1, turn=1, ack=True, before=(), after=(), result="WON"):
    return [
        record("CREATE_GAME"), record("GameEntity EntityID=1"),
        *([record(f"    tag=TURN value={turn}")] if turn is not None else []),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=11]"),
        record("    tag=HERO_ENTITY value=4"), record("    tag=MULLIGAN_STATE value=INPUT"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=2 lo=22]"),
        record("    tag=HERO_ENTITY value=5"), record("    tag=MULLIGAN_STATE value=INPUT"),
        record("    tag=CURRENT_PLAYER value=1"),
        *entity(4, opponent, CONTROLLER=owner, ZONE=hero_zone, CARDTYPE=hero_type),
        *entity(5, own, CLASS="MAGE", CONTROLLER=2, ZONE="PLAY", CARDTYPE="HERO"),
        *(line for eid in (6, 7, 8) for line in entity(eid, f"LOCAL_{eid}", CONTROLLER=2, ZONE="HAND")),
        *entity(9, "PRIVATE_HAND", CLASS="WARLOCK", CONTROLLER=1, ZONE="HAND", CARDTYPE="HERO"),
        *entity(10, "PRIVATE_DECK", CLASS="ROGUE", CONTROLLER=1, ZONE="DECK", CARDTYPE="HERO"),
        *(record(f"TAG_CHANGE Entity={eid} tag=FIRST_PLAYER value=1") for eid in starter),
        *before, *offer(2, 3, (6, 7, 8)), *([send(2)] if ack else []), *after, tag(3, result), COMPLETE,
    ]


@pytest.mark.parametrize("setup, expected", [
    ({}, OpeningMatchup("MAGE", "WARRIOR", False)),
    ({"starter": (3,), "opponent": "HERO_10"}, OpeningMatchup("MAGE", "DEMONHUNTER", True)),
    ({"starter": ()}, OpeningMatchup("MAGE", "WARRIOR", None)),
    ({"starter": (2, 3)}, OpeningMatchup("MAGE", "WARRIOR", None)),
    ({"after": [record("TAG_CHANGE Entity=2 tag=FIRST_PLAYER value=0")]}, OpeningMatchup("MAGE", "WARRIOR", None)),
    ({"hero_zone": "HAND"}, OpeningMatchup("MAGE", None, False)),
    ({"hero_type": "MINION"}, OpeningMatchup("MAGE", None, False)),
    ({"owner": 2}, OpeningMatchup("MAGE", None, False)),
    ({"own": "HERO_03", "opponent": "HERO_01_skin"}, OpeningMatchup(None, None, False)),
    ({"before": [record("TAG_CHANGE Entity=2 tag=HERO_ENTITY value=5")]}, OpeningMatchup(None, None, False)),
    ({"before": [record("TAG_CHANGE Entity=2 tag=HERO_ENTITY value=10")]}, OpeningMatchup("MAGE", None, False)),
    ({"before": [record("TAG_CHANGE Entity=2 tag=HERO_ENTITY value=9")]}, OpeningMatchup("MAGE", None, False)),
    ({"after": [record("TAG_CHANGE Entity=5 tag=CLASS value=PRIEST"),
                record("TAG_CHANGE Entity=2 tag=HERO_ENTITY value=9"),
                record("TAG_CHANGE Entity=4 tag=ZONE value=GRAVEYARD")]}, OpeningMatchup("MAGE", "WARRIOR", False)),
    ({"ack": False}, None),
    ({"turn": 7, "after": local_action()}, OpeningMatchup(None, None, False)),
])
def test_only_opening_player_heroes_and_unambiguous_first_player_are_used(setup, expected):
    adapter = StreamingStateAdapter()
    for line in game(**setup):
        assert adapter.matchup.result(adapter) is None
        adapter.consume_power_line(line)
    assert adapter.state.game_over and not adapter.parse_error
    assert adapter.matchup.result(adapter) == expected


def turn_tag(number):
    return record(f"TAG_CHANGE Entity=1 tag=TURN value={number}")


@pytest.mark.parametrize("initial", [0, None])
@pytest.mark.parametrize("ack_first", [True, False])
def test_early_mulligan_uses_the_first_public_snapshot_after_turn_one_and_ack(initial, ack_first):
    adapter = StreamingStateAdapter()
    after = [
        record("TAG_CHANGE Entity=5 tag=CLASS value=PRIEST"),
        record("TAG_CHANGE Entity=2 tag=HERO_ENTITY value=9"),
        *offer(3, 2, (9, 10, 11)),
    ]
    if not ack_first:
        after.append(turn_tag(1))
    after.extend([send(2), record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=DONE"),
                  record("TAG_CHANGE Entity=2 tag=MULLIGAN_STATE value=DONE"), *local_action()])
    if ack_first:
        after.append(turn_tag(1))
    for line in game(turn=initial, ack=False, after=[*after, turn_tag(2)]):
        if line == turn_tag(1):
            assert adapter.counters.numbered_turn is None
        adapter.consume_power_line(line)
    assert adapter.matchup.result(adapter) == OpeningMatchup("MAGE", "WARRIOR", False)


@pytest.mark.parametrize("setup", [
    {"turn": 0},
    {"turn": None, "after": [turn_tag(2), turn_tag(1)]},
    {"turn": 0, "ack": False, "after": [turn_tag(1), *local_action()]},
    {"turn": 2, "before": [turn_tag(0)], "after": [turn_tag(1)]},
    {"turn": 2, "before": [turn_tag(1)]},
    {"turn": 1, "before": [turn_tag(0)], "after": [turn_tag(1)]},
    {"turn": 0, "ack": False, "after": [turn_tag(1), turn_tag(2), turn_tag(1), send(2)]},
    {"turn": 0, "before": [*local_action()], "after": [turn_tag(1)]},
    {"turn": 0, "before": [record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=DONE"),
                            record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=INPUT")],
     "after": [turn_tag(1)]},
    {"turn": 1, "ack": False, "before": [record("TAG_CHANGE Entity=2 tag=MULLIGAN_STATE value=DONE"),
                                            record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=DONE")],
     "after": local_action()},
])
def test_missing_or_late_opening_evidence_keeps_only_the_starter(setup):
    adapter = StreamingStateAdapter()
    for line in game(**setup):
        adapter.consume_power_line(line)
    assert adapter.matchup.result(adapter) == OpeningMatchup(None, None, False)


@pytest.mark.parametrize("initial", [0, 1])
def test_other_player_finishing_first_does_not_close_the_local_opening(initial):
    adapter = StreamingStateAdapter()
    for line in game(turn=initial, before=[record("TAG_CHANGE Entity=2 tag=MULLIGAN_STATE value=DONE")],
                     after=[turn_tag(1)]):
        adapter.consume_power_line(line)
    assert adapter.matchup.result(adapter) == OpeningMatchup("MAGE", "WARRIOR", False)


@pytest.mark.parametrize("new_id", [None, 2, 3])
def test_reentering_mulligan_cannot_confirm_the_previous_offer(new_id):
    adapter = StreamingStateAdapter()
    after = [record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=DONE"),
             record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=INPUT")]
    if new_id is not None:
        after.extend(offer(new_id, 3, (6, 7, 8)))
    after.extend([send(new_id or 2), turn_tag(1)])
    for line in game(turn=0, ack=False, after=after):
        adapter.consume_power_line(line)
    if new_id == 3:
        assert adapter.matchup.result(adapter) == OpeningMatchup(None, None, False)
    else:
        assert adapter.awaiting_player and not adapter.state.hand
        assert adapter.matchup.result(adapter) is None


@pytest.mark.parametrize("eid", [9, 10])
@pytest.mark.parametrize("initial", [0, 1])
def test_identical_public_reveals_cannot_carry_private_classes_into_history(eid, initial):
    reveal = [
        record(f"SHOW_ENTITY - Updating Entity={eid} CardID=VISIBLE_SKIN"),
        record("    tag=ZONE value=PLAY"), record("    tag=CARDTYPE value=HERO"),
        record(f"TAG_CHANGE Entity=2 tag=HERO_ENTITY value={eid}"),
    ]
    summaries = []
    for hidden in ("WARLOCK", "PRIEST"):
        with closing(sqlite3.connect(":memory:")) as db:
            history = MatchHistory(db)
            history.configure(True)
            history.configure(True, matchups=True)
            adapter = StreamingStateAdapter()
            for line in game(turn=initial, before=reveal, after=[turn_tag(1)]):
                adapter.consume_power_line(line.replace("CLASS value=WARLOCK", "CLASS value=" + hidden)
                                           .replace("CLASS value=ROGUE", "CLASS value=" + hidden))
            assert not adapter.parse_error
            history.record("a" * 64, adapter.power_outcome(), adapter.matchup.result(adapter))
            summaries.append(history.summary()["matchups"])
    assert summaries[0] == summaries[1]
    assert summaries[0]["recent"] == [{"own": "MAGE", "opponent": None, "first": False, "outcome": "win"}]


def test_local_history_opt_in_two_games_in_one_poll_and_replay(tmp_path, monkeypatch):
    root = tmp_path / "Logs"
    session = root / "Hearthstone_2026_01_01_01_00_00"
    session.mkdir(parents=True)
    monkeypatch.setenv("HS_LOGS_DIR", str(root))
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(tmp_path / "profile"))
    monkeypatch.setattr(main.router, "complete", lambda *a, **kw: pytest.fail("unexpected model call"))
    url = "/api/tracker/history"
    headers = {"X-Local-History": "local"}
    both = {"enabled": True, "matchups": True}
    with TestClient(main.app) as c:
        assert c.post("/api/tracker/mode", json={"enabled": True}).is_success
        assert c.post(url, headers={**headers, "Origin": "null"}, json=both).status_code == 403
        assert c.post(url, headers=headers, json=both).status_code == 409
        assert c.post(url, headers=headers, json={"enabled": True}).is_success
        assert c.post(url, headers=headers, json={**both, "matchups": 1}).status_code == 422
        assert c.post(url, headers=headers, json=both).json()["matchups"]["enabled"]
        second = "".join(game(turn=0, after=[turn_tag(1)], starter=(3,), opponent="HERO_03",
                              result="LOST")).replace("01:02:03", "01:03:00")
        (session / "Power.log").write_text("".join(game()) + second, encoding="utf8")
        assert c.post("/api/logs/poll").is_success
        stats = c.get(url, headers=headers).json()
        assert stats["recent"] == ["loss", "win"]
        assert stats["matchups"]["recent"] == [
            {"own": "MAGE", "opponent": "ROGUE", "first": True, "outcome": "loss"},
            {"own": "MAGE", "opponent": "WARRIOR", "first": False, "outcome": "win"},
        ]
        assert not any(s in json.dumps(stats) for s in ("game_key", "PRIVATE", "TEST_SKIN", "HERO_", "LOCAL_"))
        assert "matchups" not in c.get("/api/state").json()
    with TestClient(main.app) as c:
        assert c.post("/api/logs/poll").is_success
        assert c.get(url, headers=headers).json() == stats
        assert not c.post(url, headers=headers, json={"enabled": False}).json()["matchups"]["enabled"]
        assert c.post(url, headers=headers, json={**both, "matchups": False}).status_code == 409
        assert not c.get(url, headers=headers).json()["enabled"]
