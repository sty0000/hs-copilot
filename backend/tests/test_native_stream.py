"""Synthetic Power.log streams must not switch replay formats mid-game."""
import json

import pytest
from hearthstone.enums import GameTag

from app.analysis_state import AnalysisTicket
from app.routes_phase3a import state_snapshot
from test_live_logs import local_action, opening, record
from test_live_outcomes import COMPLETE, consumer, power, tag
from test_live_projection import scene
from test_tracker_checkpoints import check


START = "GAME_START match_id=PRIVATE\n"
DRAW = "DRAW player=me card_id=PRIVATE entity_id=101\n"
ATTACK = "ATTACK attacker=PRIVATE\n"
FINISH = "GAME_OVER match_id=PRIVATE result=loss\n"
JSON_START = '{"type":"GAME_START","match_id":"PRIVATE"}\n'
JSON_END = '{"event":"GAME_OVER","match_id":"PRIVATE","result":"loss"}\n'
INTRUSIONS = [
    START, JSON_START, "CREATE_GAME match_id=PRIVATE\n", DRAW, ATTACK,
    "GENERATE player=opponent entity_id=101 card_id=PRIVATE\n",
    "D 01:02:04.0000000 note type=DRAW card_id=PRIVATE entity_id=101\n",
    "DAMAGE player=me amount=8\n", "FATIGUE value=7\n", "GAME_OVER result=loss\n",
    JSON_END, '{"type":"DRAW","card_id":"PRIVATE"}\n', '{"type":"GAME_START",\n',
]


async def append(logs, power, *lines):
    with power.open("a", encoding="utf8") as handle:
        handle.writelines(lines)
    await logs.poll()
    assert logs.status()["status"] != "error"
    view = state_snapshot(logs.adapter, logs.modes)
    view["live_tracker"].pop("elapsed_seconds")
    assert "PRIVATE" not in json.dumps(view)
    return view


@pytest.mark.asyncio
@pytest.mark.parametrize("line", INTRUSIONS)
async def test_native_game_ignores_non_native_lines_without_touching_the_snapshot(power, line):
    results = []
    logs = consumer(results)
    logs.adapter.tracker_only = True
    before = await append(logs, power, *opening(), *local_action())
    assert before["tracker_only"] and before["analysis_request_id"] is None
    assert before["live_tracker"]["has_snapshot"] and before["hand"] == ["OWN"]
    assert await append(logs, power, line) == before
    assert not results


@pytest.mark.asyncio
@pytest.mark.parametrize("split", [False, True])
async def test_only_native_finishes_count_even_around_a_second_game(power, split):
    results = []
    logs = consumer(results)
    logs.adapter.tracker_only = True
    start = [*opening(), *local_action()]
    lines = [*start, START, DRAW, ATTACK, FINISH, tag(3, "WON"), COMPLETE, COMPLETE,
             JSON_START, JSON_END, *start, tag(3, "LOST"), COMPLETE]
    second = len(lines) - len(start) - 2
    lines[second:] = [line.replace("01:02:03", "01:05:03") for line in lines[second:]]
    for chunk in ([[line] for line in lines] if split else [lines]):
        view = await append(logs, power, *chunk)
        assert view["tracker_only"] and view["analysis_request_id"] is None
    assert view["game_over"] and view["hand"] == ["OWN"]
    assert await logs.poll() == 0
    assert [outcome for _, outcome in results] == ["win", "loss"]
    assert results[0][0] != results[1][0]


@pytest.mark.asyncio
async def test_foreign_lines_cannot_invalidate_a_live_request(power):
    # Exercise the request identity guard only. No routes or model are run.
    logs = consumer([])
    before = await append(logs, power, *scene())
    ticket = AnalysisTicket.begin(logs.adapter, before, "pending")
    unchanged = await append(logs, power, DRAW, ATTACK, JSON_START, JSON_END)
    assert unchanged["state_revision"] == before["state_revision"]
    assert unchanged["analysis_request_id"] == ticket.analysis_request_id
    assert logs.adapter.active_analysis is ticket
    changed = await append(logs, power, record("TAG_CHANGE Entity=3 tag=RESOURCES_USED value=1"))
    assert changed["state_revision"] > before["state_revision"]
    assert changed["analysis_request_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("start,finish", [(START, FINISH), (JSON_START, JSON_END)])
async def test_standalone_compact_replays_remain_available(power, start, finish):
    results = []
    logs = consumer(results)
    logs.adapter.tracker_only = True
    lines = [s.replace("PRIVATE", "SAMPLE") for s in (start, DRAW, ATTACK, finish)]
    view = await append(logs, power, *lines)
    assert view["game_over"] and view["hand"] == ["SAMPLE"]
    assert view["completed_steps"] == ["attack:SAMPLE", "game_over"]
    assert [outcome for _, outcome in results] == ["loss"]


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix,previous", [
    ([record("TAG_CHANGE Entity=1 tag=TURN value=3")], []),
    ([*opening(), *local_action(), record("RESET_GAME")], []),
    (["D 01:01:01.0000000 ================== Start Spectator Game\n",
      "D 01:01:02.0000000 ================== End Spectator Game\n"], ["spectator"]),
])
async def test_native_gap_waits_for_a_new_native_opening(power, prefix, previous):
    results = []
    logs = consumer(results)
    logs.adapter.tracker_only = True
    view = await append(logs, power, *prefix, JSON_START, DRAW, JSON_END)
    assert not view["hand"] and not view["live_tracker"]["has_snapshot"]
    assert [outcome for _, outcome in results] == previous
    view = await append(logs, power, *opening(), *local_action(), tag(3, "WON"), COMPLETE)
    assert view["game_over"] and view["hand"] == ["OWN"]
    assert [outcome for _, outcome in results] == [*previous, "win"]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    "TAG_CHANGE Entity=5 tag=ZONE value=",
    f"TAG_CHANGE Entity=5 tag={int(GameTag.CONTROLLER)} value=",
    "TAG_CHANGE Entity=5 tag=CONTROLLER value=2 trailing",
    "HIDE_ENTITY - Entity=6 tag=ZONE value=",
    "HIDE_ENTITY - Entity=6",
    "HIDE_ENTITY - Entity=6 tag=",
    "TAG_CHANGE\tEntity=6 tag=ZONE value=",
    "TAG_CHANGE Entity=6 tag=ZONE value=HAND tag=CONTROLLER value=1",
    "    tag=ZONE value=",
])
async def test_incomplete_zone_evidence_stops_scoring_until_the_next_native_game(power, body):
    results = []
    logs = consumer(results)
    logs.adapter.tracker_only = True
    await append(logs, power, *opening(), *local_action())
    with power.open("a", encoding="utf8") as handle:
        handle.writelines([record(body), tag(3, "WON"), COMPLETE, START, FINISH])
    await logs.poll()
    assert logs.status()["status"] == "error" and not results
    assert not logs.adapter.tracker_ready and logs.adapter.action_player == "unknown"
    fresh = [*opening(), *local_action(), tag(3, "LOST"), COMPLETE]
    await append(logs, power, *(s.replace("01:02:03", "01:06:03") for s in fresh))
    assert [outcome for _, outcome in results] == ["loss"]


@pytest.mark.parametrize("prefix,middle", [
    ([START, FINISH], []), ([JSON_START, JSON_END], []), ([DRAW], []),
    ([], [DRAW]), ([], [ATTACK]), ([], [START, FINISH]), ([], [JSON_START, JSON_END]),
    ([], [record("TAG_CHANGE Entity=5 tag=ZONE value=")]),
    ([], [record("TAG_CHANGE Entity=5 tag=ZONE")]),
    ([INTRUSIONS[6]], []), ([], [record("tag=ZONE value=")]),
    ([], [record("SHOW_ENTITY - Updating Entity=5")]),
    ([], [record("FULL_ENTITY - Creating ID=5")]),
    ([], [record("HIDE_ENTITY - Entity=5 tag=ZONE")]),
    ([], [record("TAG_CHANGE Entity=3 tag=PLAYSTATE value=WON trailing")]),
    ([], [record("TAG_CHANGE Entity=6 tag=ZONE value=HAND tag=CONTROLLER value=1")]),
    ([], [record("TAG_CHANGE\tEntity=6 tag=ZONE value=")]),
    ([], [record("HIDE_ENTITY - Entity=6 tag=ZONE value=")]),
    ([], [record("GameEntity EntityID=1x")]),
    ([], ["D 01:02:04.0000000 GameState.DebugPrintPower() TAG_CHANGE Entity=6 tag=ZONE value=DECK\n"]),
    ([], ["D 01:02:04.0000000 " + JSON_START]),
    ([], ["D 01:02:04.0000000 " + START]),
    ([], ["D 01:02:04.0000000 type=DRAW card_id=PRIVATE\n"]),
])
def test_native_audit_rejects_contamination_even_when_labels_still_match(check, prefix, middle):
    lines = [*prefix, *opening(), *local_action(), *middle, tag(3, "WON"), COMPLETE]
    # Ignore the ambiguous middle fields. A matching label must not hide
    # format switches or a damaged zone transition elsewhere in the file.
    outcomes = (["loss"] if FINISH in prefix or JSON_END in prefix else []) + ["win"]
    rc, report = check("".join(lines).encode(), [{"line": len(lines), "phase": "finished"}], outcomes)
    assert rc != 0 and "matched" not in report


def test_native_marker_cannot_authorize_a_compact_settlement(check):
    raw = (record("CREATE_GAME") + JSON_START + JSON_END).encode()
    rc, report = check(raw, [{"line": 3, "phase": "finished"}], ["loss"])
    assert rc != 0 and "matched" not in report


@pytest.mark.parametrize("last", [DRAW, JSON_START, record("TAG_CHANGE Entity=5 tag=ZONE")])
def test_audit_checks_the_suffix_after_the_last_label(check, last):
    lines = [*opening(), *local_action(), tag(3, "WON"), COMPLETE]
    rc, report = check(("".join(lines) + last).encode(), [{"line": len(lines), "phase": "finished"}], ["win"])
    assert rc != 0 and "matched" not in report


def test_native_audit_accepts_ordinary_noise_and_ignores_duplicate_streams(check):
    lines = ["\n", "D 01:02:02.0000000 startup type=info\n", *opening(), *local_action(),
             record("TAG_CHANGE Entity=5 tag=ZONE").replace("GameState.", "PowerTaskList."),
             tag(3, "WON"), COMPLETE]
    point = dict(line=len(lines), phase="finished", own_hand=1)
    rc, report = check("".join(lines).encode(), [point], ["win"])
    assert rc == 0 and report["matched"] == 3
