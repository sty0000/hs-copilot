"""Only confirmed live boundaries yield an opaque key and a public outcome."""
import re

import pytest

from app.game import StreamingStateAdapter
from app.logs import HearthstoneLogWatcher, LogModeAdapter
from app.logs.live import LiveLogs
from test_live_logs import local_action, opening, record


@pytest.fixture
def power(tmp_path, monkeypatch):
    monkeypatch.setenv("HS_LOGS_DIR", str(tmp_path))
    session = tmp_path / "Hearthstone_2026_01_01_01_00_00"
    session.mkdir()
    return session / "Power.log"


def consumer(results):
    return LiveLogs(HearthstoneLogWatcher(), StreamingStateAdapter(), LogModeAdapter(),
                    on_finish=lambda key, result: results.append((key, result)))


def tag(entity, value):
    return record(f"TAG_CHANGE Entity={entity} tag=PLAYSTATE value={value}")


COMPLETE = record("TAG_CHANGE Entity=1 tag=STATE value=COMPLETE")


@pytest.mark.asyncio
@pytest.mark.parametrize("bound,tags,expected", [
    (True, [tag(3, "WON"), tag(2, "LOST")], "win"),
    (True, [tag(3, "LOST")], "loss"),
    (True, [tag(3, "TIED"), tag(2, "TIED")], "tie"),
    (True, [tag(2, "WON")], "unknown"),
    (False, [tag(3, "WON")], "unknown"),
    (True, [tag(3, "WON"), tag(3, "LOST")], "unknown"),
    (True, [tag(3, "WON"), tag(2, "WON")], "unknown"),
])
async def test_only_bound_unambiguous_playstate_at_confirmed_end(power, bound, tags, expected):
    results = []
    logs = consumer(results)
    power.write_text("".join(opening() + (local_action() if bound else []) + tags) +
                     COMPLETE.replace("GameState.", "PowerTaskList.") + "GAME_OVER result=win\n",
                     encoding="utf8")
    await logs.poll()
    assert not results
    with power.open("a", encoding="utf8") as handle:
        handle.write(COMPLETE + tag(3, "LOST") + COMPLETE)
    await logs.poll()
    assert [outcome for _, outcome in results] == [expected]
    assert re.fullmatch("[a-f0-9]{64}", results[0][0])


@pytest.mark.asyncio
async def test_game_end_is_distinct_from_log_age_and_clears_on_next_opening(power, monkeypatch):
    results = []
    logs = consumer(results)
    logs.adapter.tracker_only = True
    power.write_text("".join([*opening(), *local_action(), tag(3, "WON")]), encoding="utf8")
    await logs.poll()
    assert "ended" not in logs.status()  # A player tag alone does not close a game.
    with power.open("a", encoding="utf8") as stream:
        stream.write(COMPLETE)
    await logs.poll()
    status = logs.status()
    assert status["status"] == "live" and status["ended"] is True
    with monkeypatch.context() as clock:
        clock.setattr("app.logs.live.time.time", lambda: status["last_event_at"] + status["stale_after_seconds"])
        assert logs.status() == {**status, "status": "stale"}
        clock.setattr(logs, "_connected", False)
        assert "ended" not in logs.status()
        clock.setattr(logs, "_connected", True)
        clock.setattr(logs.adapter, "parse_error", True)
        assert "ended" not in logs.status()
    with power.open("a", encoding="utf8") as stream:
        stream.writelines([*opening(), *local_action()])
    await logs.poll()
    assert logs.status()["status"] == "live" and "ended" not in logs.status()
    assert [outcome for _, outcome in results] == ["win"]


@pytest.mark.asyncio
async def test_power_clock_survives_restart_and_replay_of_second_game_alone(power):
    first = "".join(opening() + local_action() + [tag(3, "WON"), COMPLETE])
    second = first.replace("01:02:03", "01:12:45").replace("WON", "LOST")
    results = []
    logs = consumer(results)
    power.write_text(first + second, encoding="utf8")
    await logs.poll()
    assert [outcome for _, outcome in results] == ["win", "loss"]
    assert results[0][0] != results[1][0]
    power.write_text(second, encoding="utf8")
    await logs.poll()
    await consumer(results).poll()
    assert results[1] == results[2] == results[3]


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [
    "MATCH_END match_id=A result=loss",
    "GAME_OVER matchId=A player=opponent result=win",
    "GAME_END match_id=B matchId=A result=loss",
    '{"type":"GAME_OVER","match_id":"A","player":null}',
    '{"type":"GAME_OVER","match_id":{},"result":"loss"}',
])
async def test_stray_end_cannot_close_the_next_game(power, stale):
    results = []
    logs = consumer(results)
    power.write_text(f"GAME_START match_id=B\n{stale}\n", encoding="utf8")
    await logs.poll()
    assert not logs.adapter.state.game_over and not results
    with power.open("a", encoding="utf8") as handle:
        handle.write("GAME_OVER matchId=B result=win\n")
    await logs.poll()
    assert [outcome for _, outcome in results] == ["win"]


@pytest.mark.asyncio
async def test_missing_start_incomplete_mismatched_and_duplicate_ends(power):
    results = []
    power.write_text(
        'GAME_OVER result=win\nGAME_START\nGAME_END result=loss\n'
        'GAME_START match_id=partial\nGAME_START match_id=next\nMATCH_END match_id=partial result=loss\n'
        '{"type":"MATCH_START","matchId":"a"}\n{"event":"MATCH_END","matchId":"a","result":"TIED"}\n'
        'GAME_OVER result=loss\nCREATE_GAME match_id=b\nGAME_OVER result=invalid\n'
        'GAME_START match_id=c\nGAME_OVER result=win player=opponent\n'
        '{"type":"GAME_START","match_id":"d"}\n{"type":"GAME_OVER","result":"win","controller":null}\n'
        'GAME_START match_id=e\nGAME_OVER result=loss player=me controller=opponent\n'
        'GAME_START match_id=unfinished\n', encoding="utf8")
    logs = consumer(results)
    await logs.poll()
    assert [outcome for _, outcome in results] == ["tie", "unknown", "unknown", "unknown", "unknown"]
    power.write_text("GAME_OVER result=loss\n", encoding="utf8")
    await logs.poll()
    assert len(results) == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ['{"hidden":"private"}', '["private"]', 'true'])
async def test_invalid_json_match_id_does_not_leak_or_reuse_prior_start(power, value):
    results = []
    logs = consumer(results)
    power.write_text('GAME_START match_id=previous\n{"type":"GAME_START","match_id":' + value +
                     '}\nGAME_OVER result=win\n', encoding="utf8")
    await logs.poll()
    assert not results and logs.adapter.state.match_id is None
    assert "private" not in repr(logs.adapter.events)


@pytest.mark.asyncio
async def test_spectator_switches_do_not_project_cards_or_count_as_games(power):
    results = []
    logs = consumer(results)
    marker = "D 01:02:03.0000000 ================== "
    power.write_text(marker + "Start Spectator Game\n" + marker + "Begin Spectating 1st player\n" +
                     "".join(opening() + local_action() + [tag(3, "WON"), COMPLETE]) +
                     marker + "Begin Spectating 2nd player\n", encoding="utf8")
    await logs.poll()
    assert not results and not logs.adapter.state.hand and not logs.adapter.events
    with power.open("a", encoding="utf8") as handle:
        handle.write((marker + "End Spectator Game\n") * 2)
    await logs.poll()
    assert [outcome for _, outcome in results] == ["spectator"]
