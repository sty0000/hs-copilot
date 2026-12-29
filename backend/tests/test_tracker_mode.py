import json
import uuid

import pytest
from fastapi.testclient import TestClient

from app import main
from app.game import Card, StreamingStateAdapter
from app.game import tracker
from app.llm import LLMRequest, LLMRouter
from app.logs import LogModeAdapter
from app.routes_phase3a import state_snapshot
from test_live_logs import local_action, opening, record


def test_tracker_snapshot_needs_player_evidence_and_survives_settlement():
    adapter, modes = StreamingStateAdapter(), LogModeAdapter()

    def visible():
        return state_snapshot(adapter, modes)["live_tracker"]["has_snapshot"]

    assert not visible()
    for line in opening():
        adapter.apply(line)
    assert not visible()
    for line in local_action():
        adapter.apply(line)
    assert visible()
    adapter.apply(record("TAG_CHANGE Entity=1 tag=STATE value=COMPLETE"))
    assert adapter.state.game_over and visible()
    adapter.apply("D 01:02:03.0000000 ================== Start Spectator Game")
    assert not visible()
    adapter.apply("D 01:02:04.0000000 ================== End Spectator Game")
    assert not visible()
    adapter.apply("GAME_START match_id=next")
    assert not visible()
    adapter.apply("TURN_START turn=2")
    assert visible()
    adapter.reset()
    assert not visible()


def test_solo_player_identity_precedes_a_usable_zone_snapshot():
    adapter = StreamingStateAdapter()
    for line in opening()[:5]:
        adapter.apply(line.replace("lo=11", "lo=0"))
    assert not adapter.awaiting_player
    assert not adapter.counters.snapshot(adapter)["has_snapshot"]
    for line in opening()[5:] + local_action():
        adapter.apply(line)
    assert adapter.counters.snapshot(adapter)["has_snapshot"]


@pytest.mark.parametrize("start", [None, "GAME_START match_id=one", "CREATE_GAME"])
def test_compact_boundaries_alone_do_not_create_a_snapshot(start):
    adapter = StreamingStateAdapter()
    if start:
        adapter.apply(start)
    adapter.apply("GAME_OVER")
    adapter.apply("MATCH_END")
    data = adapter.counters.snapshot(adapter)
    assert not data["has_snapshot"]
    assert data["zone_counts"]["own_hand"] is None
    adapter.apply("MATCH_START")
    adapter.apply("TURN_START turn=1")
    adapter.apply("GAME_END")
    final = adapter.counters.snapshot(adapter)
    assert final["has_snapshot"] and final["turn_number"] == 1
    assert final["elapsed_seconds"] is None and final["zone_counts"]["own_hand"] == 0


def test_turn_zero_does_not_time_the_mulligan_as_turn_one(monkeypatch):
    adapter, modes = StreamingStateAdapter(), LogModeAdapter()
    now = 10
    monkeypatch.setattr(tracker.time, "monotonic", lambda: now)
    for line in opening() + local_action():
        adapter.consume_power_line(line.replace("tag=TURN value=3", "tag=TURN value=0"))

    def clock():
        data = state_snapshot(adapter, modes)["live_tracker"]
        return data["elapsed_seconds"], data["turn_number"]

    now = 50
    assert clock() == (None, None)
    before = adapter.state_revision
    first = record("TAG_CHANGE Entity=1 tag=TURN value=1")
    adapter.consume_power_line(first)
    assert clock() == (0, 1)
    revision = adapter.state_revision
    assert revision > before
    now = 56
    assert clock() == (6, 1)
    assert adapter.state_revision == revision
    adapter.consume_power_line(first)
    assert clock() == (6, 1)
    adapter.consume_power_line(record("TAG_CHANGE Entity=1 tag=TURN value=2"))
    assert clock() == (0, 2)
    adapter.apply("GAME_START")
    adapter.apply("TURN_START")
    assert clock() == (None, None)


def test_tracker_only_is_independent_of_algorithm_mode_and_resets_on_service_start(monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail("inference or model startup reached")

    monkeypatch.setattr(main.router, "complete", forbidden)
    monkeypatch.setattr(main.llama_manager, "start", forbidden)
    with TestClient(main.app) as client:
        initial = client.get("/api/tracker/mode").json()
        assert initial["mode_epoch"] == 0 and not initial["tracker_only"]
        assert client.post("/api/tracker/mode", json={"enabled": "false"}).status_code == 422
        main.adapter.last_gated_summary = {"gate3": {"status": "gate3"}}
        switched = client.post("/api/tracker/mode", json={"enabled": True})
        assert switched.json()["tracker_only"] is True
        assert switched.json()["service_id"] == initial["service_id"]
        assert switched.json()["mode_epoch"] == 1
        assert client.get("/api/tracker/mode").json() == switched.json()
        assert client.get("/api/summaries/old").status_code == 409
        assert switched.json()["state_revision"] == client.get("/api/state").json()["state_revision"]
        assert main.adapter.last_gated_summary is None
        for path in ("analyze", "llm/analysis", "llm/mock-analysis", "llm/analysis/mode", "llm/analysis/gated",
                     "arena/score", "llm/llama/start", "llm/endpoints/test", "matches/1/review",
                     "matches/1/summary", "summaries/mulligan/1"):
            assert client.post("/api/" + path, json={}).status_code == 409, path
        assert client.post("/api/log/event", json={"event": "FATIGUE"}).status_code == 422
        for event in ["GAME_START", "DRAW card_id=OWN", "PLAY_CARD card_id=OWN"]:
            assert client.post("/api/log/event", json={"event": event}).status_code == 200
        body = client.get("/api/state").json()
        assert body["mode_epoch"] == 1 and body["service_id"] == initial["service_id"]
        assert body["tracker_only"] and body["live_tracker"]["own_played_count"] == 1
        assert body["live_tracker"]["gate3"]["status"] == "not_run"
        assert client.post("/api/tracker/mode", json={"enabled": False}).json()["tracker_only"] is False
        assert client.post("/api/analyze", json={}).status_code == 200
        client.post("/api/tracker/mode", json={"enabled": True})
    with TestClient(main.app) as client:
        assert client.get("/api/tracker/mode").json()["service_id"] != initial["service_id"]
        assert not client.get("/api/state").json()["tracker_only"] and main.router.inference_enabled


def test_tracker_launch_disables_inference_before_first_log_and_resets_per_process(monkeypatch):
    starts = []

    async def first_poll(logs):
        starts.append((main.app.state.service_id, logs.adapter.tracker_only,
                       main.router.inference_enabled, logs.adapter.mode_epoch))
        for line in opening() + local_action():
            logs.adapter.consume_power_line(line)

    async def forbidden(*args, **kwargs):
        pytest.fail("inference or model startup reached")

    monkeypatch.setattr(main.LiveLogs, "run", first_poll)
    monkeypatch.setattr(main.router, "complete", forbidden)
    monkeypatch.setattr(main.llama_manager, "start", forbidden)
    launches = [uuid.uuid4().hex, uuid.uuid4().hex]
    for session in launches:
        monkeypatch.setenv("HS_COPILOT_TRACKER_SESSION", session)
        with TestClient(main.app) as client:
            mode = client.get("/api/tracker/mode").json()
            assert starts[-1] == (session, True, False, 0)
            assert mode["service_id"] == session and mode["mode_epoch"] == 0 and mode["tracker_only"]
            snapshot = client.get("/api/state").json()
            assert snapshot["tracker_only"] and snapshot["service_id"] == session
            assert snapshot["analysis_request_id"] is None and snapshot["live_tracker"]["has_snapshot"]
            for path in ("analyze", "llm/llama/start", "matches/1/review"):
                assert client.post("/api/" + path, json={}).status_code == 409
            if session == launches[0]:
                switched = client.post("/api/tracker/mode", json={"enabled": False}).json()
                assert not switched["tracker_only"] and switched["mode_epoch"] == 1
                assert main.router.inference_enabled

    monkeypatch.delenv("HS_COPILOT_TRACKER_SESSION")
    with TestClient(main.app) as client:
        mode = client.get("/api/tracker/mode").json()
        assert starts[-1] == (mode["service_id"], False, True, 0)
        assert mode["service_id"] not in launches and not mode["tracker_only"]


@pytest.mark.parametrize("invalid", [
    "", "invalid", "abc123", "a" * 32, "a" * 12 + "4aaa0" + "a" * 15,
    "AAAAAAAAAAAA4AAA8AAAAAAAAAAAAAAA", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
])
def test_invalid_tracker_launch_fails_before_storage_without_echo(monkeypatch, invalid):
    monkeypatch.setenv("HS_COPILOT_TRACKER_SESSION", invalid)
    monkeypatch.setattr(main, "ensure_data_dir", lambda *_: pytest.fail("unexpected storage initialization"))
    with pytest.raises(ValueError, match="^Invalid tracker launch session$"):
        with TestClient(main.app):
            pytest.fail("invalid launch unexpectedly succeeded")


@pytest.mark.asyncio
async def test_router_guard_prevents_followup_calls():
    router = LLMRouter()
    router.inference_enabled = False
    with pytest.raises(RuntimeError, match="tracker-only"):
        await router.complete(LLMRequest("no inference"))


def test_public_counters_hand_age_and_reset(monkeypatch):
    adapter = StreamingStateAdapter()
    modes = LogModeAdapter()
    now = 50
    monkeypatch.setattr(tracker.time, "monotonic", lambda: now)
    adapter.apply("TURN_START turn=2")
    adapter.apply("DRAW entity_id=8 card_id=HIDDEN player=opponent")
    adapter.apply("TURN_START turn=4")
    adapter.apply("GENERATE entity_id=9 card_id=PRIVATE player=opponent")
    adapter.apply("FATIGUE value=2")
    adapter.apply("FATIGUE player=opponent value=4")
    adapter.state.board = [Card("A", "A", attack=5)]
    adapter.state.opponent_board = [Card("B", "B", attack=2), Card("C", "C", attack=3)]
    now = 71
    adapter.apply("TURN_START turn=4")
    snapshot = state_snapshot(adapter, modes)
    data = snapshot["live_tracker"]
    assert data["held_cards"] == [{"turns": 2, "source": "deck"}, {"turns": 0, "source": "generated"}]
    assert data["board_attack"] == [5, 5] and data["fatigue"] == [2, 4]
    assert data["elapsed_seconds"] == 21
    assert all(v not in json.dumps(snapshot) for v in ["HIDDEN", "PRIVATE", "entity_id"])
    adapter.apply("PLAY_CARD entity_id=8 card_id=PUBLIC player=opponent")
    adapter.apply("BOUNCE entity_id=8 player=opponent")
    assert adapter.counters.snapshot(adapter)["held_cards"][0]["source"] == "returned"
    adapter.apply("GAME_START")
    fresh = adapter.counters.snapshot(adapter)
    assert fresh["held_cards"] == [] and fresh["elapsed_seconds"] is None and fresh["fatigue"] == [0, 0]


def test_snapshot_looks_up_public_card_faces_only(monkeypatch):
    with TestClient(main.app) as client:
        def lookup(ids):
            assert set(ids) == {"A", "B", "PUBLIC"}
            return {"A": {"name": "Free", "cost": 0, "text": "unnecessary"}}

        monkeypatch.setattr(main.store, "get_card_labels", lookup)
        main.mode_adapter.state.decks.card_ids = ["A", "B"]
        main.adapter.sync_deck_size(["A", "B"])
        main.adapter.apply("DRAW player=opponent card_id=HIDDEN")
        main.adapter.apply("PLAY_CARD player=opponent card_id=PUBLIC")
        body = client.get("/api/state").json()
        assert body["live_tracker"]["faces"] == {"A": {"name": "Free", "cost": 0}}
        assert "HIDDEN" not in json.dumps(body)
