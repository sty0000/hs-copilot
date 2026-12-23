"""Live analysis may be published only while its version and request are current."""
import asyncio

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import main
from app.analysis_state import AnalysisTicket
from app.core.contracts import CardCoverage
from app.game import Card, GameState, StreamingStateAdapter, card_from_payload, plan_routes, solve_lethal
from app.llm.prompt import render_gate3_prompt
from app.logs import LogModeAdapter
from app.routes_phase3a import state_snapshot


@pytest.mark.parametrize("extra", [
    {}, {"coverage": "exact"}, {"card_type": "MINION", "cost": 1},
    {"card_type": "SPELL", "text": "Deal 3 damage.", "cost": 1},
    {"cost": 1, "effects": ["direct_damage"]}, {"cost": 1, "effects": ["unsupported"]},
    {"cost": 0, "attack": 2, "health": 1, "mechanics": [{"name": "UNKNOWN"}]},
])
def test_id_or_incomplete_rules_cannot_certify_a_lethal(extra):
    card = card_from_payload({"card_id": "A", **extra})
    assert card.coverage is not CardCoverage.EXACT
    state = GameState(opponent_health=1, hand=[card], board=[Card("B", "B", attack=2, health=1)])
    assert not solve_lethal(state).feasible
    assert all(route.lethal_probability < 1 and route.label != "极限斩杀" for route in plan_routes(state))


def test_revision_changes_on_stats_and_reset_but_not_clock_or_summary():
    adapter, modes = StreamingStateAdapter(), LogModeAdapter()
    adapter.apply("GAME_START match_id=repeat")
    adapter.apply("TURN_START turn=2")
    adapter.state.hand.append(Card("A", "card", cost=2))
    start = state_snapshot(adapter, modes)
    ticket = AnalysisTicket.begin(adapter, start, "first")
    adapter.counters.turn_started -= 10
    assert state_snapshot(adapter, modes)["state_revision"] == start["state_revision"]
    stamp = ticket.finish(adapter)
    adapter.last_gated_summary = {**stamp, "match_id": "repeat", "threat_alerts": None}
    assert state_snapshot(adapter, modes)["live_tracker"]["threat_alerts"] == []
    adapter.state.hand[0].cost = 0
    next_state = state_snapshot(adapter, modes)
    assert next_state["state_revision"] > start["state_revision"]
    assert adapter.last_gated_summary is None
    with pytest.raises(HTTPException) as exc:
        ticket.finish(adapter)
    assert exc.value.status_code == 409
    adapter.apply("GAME_START match_id=repeat")
    assert state_snapshot(adapter, modes)["state_revision"] > next_state["state_revision"]


@pytest.mark.asyncio
async def test_older_concurrent_request_cannot_publish_even_if_id_is_reused():
    adapter = StreamingStateAdapter()
    snap = state_snapshot(adapter, LogModeAdapter())
    started = asyncio.Event()
    release = asyncio.Event()

    async def late():
        ticket = AnalysisTicket.begin(adapter, snap, "same")
        started.set()
        await release.wait()
        return ticket.finish(adapter)

    task = asyncio.create_task(late())
    await started.wait()
    latest = AnalysisTicket.begin(adapter, snap, "same")
    assert latest.finish(adapter)["analysis_request_id"] == "same"
    release.set()
    with pytest.raises(HTTPException) as exc:
        await task
    assert exc.value.status_code == 409 and adapter.active_analysis is latest


@pytest.mark.parametrize("path", ["analyze", "llm/analysis/mode", "llm/analysis/gated"])
def test_all_overlay_endpoints_bind_to_server_state_and_reject_old_snapshots(path, tmp_path, monkeypatch):
    root = tmp_path / "Logs"
    monkeypatch.setenv("HS_LOGS_DIR", str(root))
    session = root / "Hearthstone_2026_02_01_01_00_00"
    session.mkdir(parents=True)
    (session / "Power.log").write_bytes(b"GAME_START match_id=same\n")
    with TestClient(main.app) as client:
        client.post("/api/logs/poll")
        state = client.get("/api/state").json()
        # A client cannot insert a verified bolt into the live hand.
        state.update(opponent_health=1, hand=[{"card_id": "imposter", "cost": 0, "damage": 1,
                                               "effects": ["direct_damage"]}])
        payload = {"state": state, "analysis_request_id": "first", "mode": 0}
        result = client.post("/api/" + path, json=payload)
        assert result.status_code == 200
        data = result.json()
        assert data["analysis_request_id"] == "first"
        assert data["state_revision"] == state["state_revision"]
        assert data.get("gate") != "gate1" and "imposter" not in result.text
        assert client.post("/api/" + path, json={**payload, "analysis_request_id": "bad id"}).status_code == 422
        client.post("/api/log/event", json={"event": "DAMAGE amount=1"})
        assert client.post("/api/" + path, json=payload).status_code == 409
        latest = client.get("/api/state").json()
        assert latest["analysis_request_id"] is None
        assert latest["live_tracker"]["gate3"]["status"] == "not_run"


def test_hints_never_displace_scene_candidates_or_schema():
    rows = [{"line_id": 1, "label": "safe", "actions": ["attack"], "solver_anchors": {"j_risk": 3}}]
    scene = {"mana": 2}
    base = render_gate3_prompt(rows, scene_summary=scene)
    hints = ["one", "two", "three" * 100, "four"]
    text = render_gate3_prompt(rows, scene_summary=scene, kb_context=hints)
    assert text.startswith(base) and '["one","two"' in text
    assert "four" not in text and "three" * 33 not in text
    assert render_gate3_prompt(rows, scene_summary=scene, kb_context=hints, max_chars=len(base)) == base


@pytest.mark.parametrize("health", ["stale", "waiting", "disconnected", "error"])
def test_live_ticket_requires_fresh_logs(health):
    adapter = StreamingStateAdapter()
    adapter.log_health = health
    snapshot = state_snapshot(adapter, LogModeAdapter())
    with pytest.raises(HTTPException) as exc:
        AnalysisTicket.begin(adapter, snapshot, "manual")
    assert exc.value.status_code == 409


def test_secret_or_simultaneous_death_cannot_certify():
    state = GameState(hero_health=0, opponent_health=1, board=[Card("id", "A", attack=2, health=3)])
    assert not solve_lethal(state).feasible
    state.hero_health = 2
    assert solve_lethal(state).feasible
    state.current_player = "opponent"
    assert not solve_lethal(state).feasible
    state.current_player = "me"
    state.secrets = ["unknown"]
    assert not solve_lethal(state).feasible
