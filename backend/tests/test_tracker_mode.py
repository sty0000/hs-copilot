import json

import pytest
from fastapi.testclient import TestClient

from app import main
from app.game import Card, StreamingStateAdapter
from app.game import tracker
from app.llm import LLMRequest, LLMRouter
from app.logs import LogModeAdapter
from app.routes_phase3a import state_snapshot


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

        monkeypatch.setattr(main.store, "get_public_cards_by_ids", lookup)
        main.mode_adapter.state.decks.card_ids = ["A", "B"]
        main.adapter.sync_deck_size(["A", "B"])
        main.adapter.apply("DRAW player=opponent card_id=HIDDEN")
        main.adapter.apply("PLAY_CARD player=opponent card_id=PUBLIC")
        body = client.get("/api/state").json()
        assert body["live_tracker"]["faces"] == {"A": {"name": "Free", "cost": 0}}
        assert "HIDDEN" not in json.dumps(body)
