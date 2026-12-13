from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app.game import Action, Route
from app.llm import LLMRouter


class FakeCompletion:
    def __init__(self, text: str = '{"chosen_line_id":0,"reason":"fake"}', *, finish_reason: str | None = None, delay: float = 0) -> None:
        self.text = text
        self.finish_reason = finish_reason
        self.delay = delay
        self.requests = []

    async def __call__(self, request, endpoint):
        self.requests.append((request, endpoint))
        if self.delay:
            await asyncio.sleep(self.delay)
        return {
            "text": self.text,
            "finish_reason": self.finish_reason,
            "usage": {"total_tokens": 7},
            "status_code": 200,
        }


@pytest.fixture
def client(monkeypatch, tmp_path):
    from app import main

    monkeypatch.setattr(main, "DATABASE_PATH", tmp_path / "gated-api.db")
    main.router.endpoints = {"local-mock": main.router.endpoints["local-mock"]}
    main.router.active = "local-mock"
    with TestClient(main.app) as test_client:
        yield test_client, main.router


def lethal_payload() -> dict:
    return {
        "mana": 1,
        "opponent_health": 2,
        "hand": [{"card_id": "bolt", "name": "Bolt", "cost": 1, "damage": 2, "effects": ["direct_damage"]}],
    }


def contested_payload(*, tier3: bool = False) -> dict:
    final_id = "tier3" if tier3 else "c"
    return {
        "mana": 3,
        "opponent_health": 30,
        "hand": [
            {"card_id": "a", "name": "A", "cost": 1, "damage": 1, "effects": ["direct_damage"]},
            {"card_id": "b", "name": "B", "cost": 1, "damage": 1, "effects": ["direct_damage"]},
            {"card_id": final_id, "name": "C", "cost": 1, "damage": 1, "effects": ["direct_damage"]},
        ],
    }


def test_gated_api_gate1_returns_lethal_actions_without_llm(client, monkeypatch):
    test_client, router = client
    completion = FakeCompletion()
    monkeypatch.setattr(router, "complete", completion)

    response = test_client.post("/api/llm/analysis/gated", json={"state": lethal_payload(), "endpoint": "fake"})

    assert response.status_code == 200
    body = response.json()
    assert body["gate"] == "gate1"
    assert body["llm_used"] is False
    assert body["lethal_actions"]
    assert completion.requests == []


def test_gated_api_gate2_single_candidate_and_invalid_parameters(client, monkeypatch):
    test_client, router = client
    completion = FakeCompletion()
    monkeypatch.setattr(router, "complete", completion)

    response = test_client.post("/api/llm/analysis/gated", json={"state": {"mana": 0, "opponent_health": 30}, "endpoint": "fake"})
    assert response.status_code == 200
    assert response.json()["gate_reason"] == "single_candidate"
    assert completion.requests == []
    assert test_client.post("/api/llm/analysis/gated", json={"state": {}, "top_k": 2}).status_code == 422
    assert test_client.post("/api/llm/analysis/gated", json={"state": {}, "timeout": 0}).status_code == 422


def test_gated_api_gate2_decisive_risk_gap_short_circuits(client, monkeypatch):
    test_client, router = client
    completion = FakeCompletion()
    monkeypatch.setattr(router, "complete", completion)
    response = test_client.post(
        "/api/llm/analysis/gated",
        json={
            "state": contested_payload(),
            "endpoint": "fake",
            "risk_by_line": {
                "0": {"j_risk": 0.0, "cvar": 0.0, "mean_value": 0.0, "die_next_turn_probability": 0.1, "lethal_probability": 0.0, "has_uncompiled_tier3_cards": False},
                "1": {"j_risk": 2.0, "cvar": 1.0, "mean_value": 2.0, "die_next_turn_probability": 0.1, "lethal_probability": 0.0, "has_uncompiled_tier3_cards": False},
                "2": {"j_risk": 0.0, "cvar": 0.0, "mean_value": 0.0, "die_next_turn_probability": 0.1, "lethal_probability": 0.0, "has_uncompiled_tier3_cards": False},
            },
        },
    )
    assert response.status_code == 200
    assert response.json()["gate_reason"] == "decisive_risk_gap"
    assert response.json()["chosen_line_id"] == 1
    assert completion.requests == []


def test_gated_api_gate3_prompt_and_tier3_force_rerank(client, monkeypatch):
    test_client, router = client
    completion = FakeCompletion('{"chosen_line_id":0,"reason":"fake"}')
    monkeypatch.setattr(router, "complete", completion)

    response = test_client.post(
        "/api/llm/analysis/gated",
        json={
            "state": contested_payload(tier3=True),
            "endpoint": "fake",
            "delta_close": 0.25,
            "tier3_card_ids": ["tier3"],
            "risk_by_line": {
                "0": {"j_risk": 1.0, "cvar": 0.0, "mean_value": 1.0, "die_next_turn_probability": 0.1, "lethal_probability": 0.0, "has_uncompiled_tier3_cards": False},
                "1": {"j_risk": 1.0, "cvar": 0.0, "mean_value": 1.0, "die_next_turn_probability": 0.1, "lethal_probability": 0.0, "has_uncompiled_tier3_cards": False},
                "2": {"j_risk": 0.8, "cvar": 0.0, "mean_value": 0.8, "die_next_turn_probability": 0.1, "lethal_probability": 0.0, "has_uncompiled_tier3_cards": True},
            },
        },
    )

    assert response.status_code == 200
    assert response.json()["gate"] == "gate3"
    prompt = completion.requests[0][0].prompt
    assert '"line_id"' in prompt
    assert "api_key" not in prompt.lower()


@pytest.mark.parametrize(
    "completion, expected_reason",
    [
        (FakeCompletion('{"chosen_line_id":0,"reason":"x"}', finish_reason="length"), "truncated"),
        (FakeCompletion("not-json"), "invalid_schema"),
        (FakeCompletion('{"chosen_line_id":0,"reason":"x"}', delay=0.05), "timeout"),
    ],
)
def test_gated_api_gate3_fallback_boundaries(client, monkeypatch, completion, expected_reason):
    test_client, router = client
    monkeypatch.setattr(router, "complete", completion)
    monkeypatch.setattr("app.llm.gating.solve_lethal", lambda state: type("Lethal", (), {"feasible": False, "actions": []})())
    monkeypatch.setattr(
        "app.llm.gating.plan_routes",
        lambda state, strategy, max_routes: [
            Route("A", [], 1.0, 0.0, 0.1),
            Route("B", [], 1.0, 0.0, 0.1),
        ],
    )
    timeout = 0.001 if expected_reason == "timeout" else 5.5

    response = test_client.post("/api/llm/analysis/gated", json={"state": contested_payload(), "endpoint": "fake", "timeout": timeout})

    assert response.status_code == 200
    assert response.json()["gate"] == "fallback"
    assert response.json()["fallback_reason"] == expected_reason
