from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app.game import Action, Route
from app.llm import LLMRouter


class FakeCompletion:
    def __init__(self, text: str = '{"choice_id":0,"play_around":false,"reason":"fake"}', *, finish_reason: str | None = "stop", delay: float = 0) -> None:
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


def test_same_card_different_costs_gate_and_overlay_select_the_affordable_copy(client):
    http, _ = client
    bolt = {"name": "Bolt", "card_id": "X", "effects": ["direct_damage"], "damage": 2}
    state = {"mana": 1, "opponent_health": 2, "hand": [
        dict(bolt, instance_id="slow", cost=3), dict(bolt, instance_id="fast", cost=1),
    ]}
    for path in ["analyze", "llm/analysis/mode", "llm/analysis/gated"]:
        response = http.post("/api/" + path, json={"mode": 0, "state": state})
        assert response.status_code == 200
        data = response.json()
        if path.endswith("gated"):
            assert data["gate"] == "gate1"
            route = data["routes"][data["chosen_line_id"]]
            assert data["lethal_actions"] == route["actions"] == data["chosen_actions"]
        elif path.endswith("mode"):
            route = data["context"]["numeric_results"]["routes"][0]
        else:
            route = data["routes"][0]
        step = route.get("action_details", route["actions"])[0]
        assert step["source_ref"] == {"instance_id": "fast", "controller": "me", "zone": "HAND", "position": 2}
        assert "2" in step["description"] and "fast" not in step["description"]
    state["hand"][1]["instance_id"] = "slow"
    assert http.post("/api/analyze", json={"state": state}).status_code == 422


def lethal_payload() -> dict:
    return {
        "mana": 1,
        "opponent_health": 2,
        "hand": [{"card_id": "bolt", "name": "Bolt", "cost": 1, "damage": 2, "effects": ["direct_damage"]}],
    }


def test_damage_is_reported_separately_from_gate1_certification(client):
    http, _ = client
    for path in ["analyze", "llm/analysis/mode", "llm/analysis/gated"]:
        result = http.post("/api/" + path, json={"mode": 0, "state": lethal_payload()})
        assert result.status_code == 200
        body = result.json()
        rows = body["context"]["numeric_results"]["routes"] if path.endswith("mode") else body["routes"]
        assert {row["simulated_damage"] for row in rows} == {0, 2}
        for i, row in enumerate(rows):
            assert row["damage_basis"] == "exact"
            assert row["lethal_verified"] == (body.get("gate") == "gate1" and i == body["chosen_line_id"])
            assert row["lethal_probability"] == int(row["lethal_verified"])
            assert (row["next_turn_risk"] is None) == (row["simulated_damage"] == 2)


@pytest.mark.parametrize("state", [lethal_payload(), {"mana": 0}])
@pytest.mark.parametrize("key,value", [("cvar", "NaN"), ("die_next_turn_probability", -1),
                                        ("lethal_probability", 1.01), ("j_risk", True)])
def test_invalid_risk_cannot_bypass_validation_at_early_gates(client, state, key, value):
    http, _ = client
    anchor = dict(cvar=0, j_risk=0, mean_value=1, die_next_turn_probability=0,
                  lethal_probability=0, has_uncompiled_tier3_cards=False)
    anchor[key] = value
    response = http.post("/api/llm/analysis/gated", json={"state": state, "risk_by_line": {"0": anchor}})
    assert response.status_code == 422


def test_gates_never_recommend_fatal_weapon_trade_over_passing(client):
    http, _ = client
    state = {"hero_health": 1, "hero_weapon_attack": 1, "hero_weapon_durability": 1, "opponent_deck_size": 0,
             "opponent_board": [{"card_id": "t", "attack": 10, "health": 1, "cost": 1, "taunt": True}]}
    data = http.post("/api/llm/analysis/gated", json={"state": state}).json()
    assert data["chosen_actions"] == ["结束回合"]


@pytest.mark.parametrize("extra", [
    {"mechanics": [{"name": "UNKNOWN"}]}, {"tags": ["RANDOM"]}, {"attack": 2, "damage": 1},
])
def test_conflicting_or_unmodeled_spell_cannot_pass_as_verified(client, extra):
    http, _ = client
    state = lethal_payload()
    state["hand"][0].update(extra)
    data = http.post("/api/llm/analysis/gated", json={"state": state, "endpoint": "local-mock"}).json()
    assert data["gate"] != "gate1"
    assert all(not route["lethal_verified"] and route["damage_basis"] != "exact" for route in data["routes"])


def test_no_stats_means_no_damage_or_risk_estimate_and_no_injected_anchor(client):
    http, _ = client
    data = http.post("/api/analyze", json={"state": {"hand": [{"card_id": "X"}],
                                                     "opponent_board": [{"card_id": "Y"}]}}).json()
    assert data["routes"]
    for row in data["routes"]:
        assert row["damage_basis"] == "unknown"
        assert row["simulated_damage"] is None and row["next_turn_risk"] is None
    result = http.post("/api/llm/analysis/gated", json={"state": lethal_payload(), "risk_by_line": {}}).json()
    assert result["risk_anchor_source"] == "route_score_fallback"


@pytest.mark.parametrize("path", ["analyze", "llm/analysis/mode", "llm/analysis/gated"])
@pytest.mark.parametrize("effect", ["direct_damage", "aoe"])
def test_damage_effect_without_a_number_is_not_one_point_of_evidence(client, path, effect):
    http, _ = client
    card = {"card_id": "X", "cost": 1, "effects": [effect]}

    def rows():
        response = http.post("/api/" + path, json={"state": {"hand": [card]}, "mode": 0,
                                                  "endpoint": "local-mock"})
        assert response.status_code == 200
        data = response.json()
        return data["context"]["numeric_results"]["routes"] if path.endswith("mode") else data["routes"]

    assert all(r["damage_basis"] == "unknown" and r["simulated_damage"] is None
               and r["next_turn_risk"] is None for r in rows())
    card["text"] = "造成3点伤害。"
    assert all(r["damage_basis"] == "estimate" and not r["lethal_verified"] for r in rows())
    if effect == "direct_damage":
        assert any(r["simulated_damage"] == 3 for r in rows())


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


def test_gated_api_injects_public_card_text_and_safe_scene_summary(client, monkeypatch):
    test_client, router = client
    from app import main

    main.store.import_cards([{"id": "public-unknown", "name": "Known Name", "text": "Deal 3 damage.", "cost": 1}])
    completion = FakeCompletion()
    monkeypatch.setattr(router, "complete", completion)
    state = contested_payload()
    state["hand"][0].update({"card_id": "public-unknown", "coverage": "opaque"})
    state["opponent_hand"] = [{"card_id": "SECRET_OPPONENT_HAND", "name": "secret hand"}]
    state["opponent_deck"] = [{"card_id": "SECRET_OPPONENT_DECK"}]
    state["deck"] = [{"card_id": "SECRET_OWN_DECK"}]
    response = test_client.post(
        "/api/llm/analysis/gated", json={"state": state, "endpoint": "fake"}
    )
    assert response.status_code == 200
    prompt = completion.requests[0][0].prompt
    assert "Deal 3 damage." in prompt
    assert '"hand_count":3' in prompt
    assert "SECRET_OPPONENT_HAND" not in prompt
    assert "SECRET_OPPONENT_DECK" not in prompt
    assert "SECRET_OWN_DECK" not in prompt
    assert '"opponent_board"' in prompt


def test_gated_api_missing_public_card_is_safe(client, monkeypatch):
    test_client, router = client
    completion = FakeCompletion()
    monkeypatch.setattr(router, "complete", completion)
    state = contested_payload()
    state["hand"][0].update({"card_id": "not-in-store", "coverage": "partial_proxy"})
    response = test_client.post(
        "/api/llm/analysis/gated", json={"state": state, "endpoint": "fake"}
    )
    assert response.status_code == 200
    assert response.json()["gate"] == "gate3"
    assert "not-in-store" not in completion.requests[0][0].prompt


def test_gated_api_gate1_returns_lethal_actions_without_llm(client, monkeypatch):
    test_client, router = client
    completion = FakeCompletion()
    monkeypatch.setattr(router, "complete", completion)
    response = test_client.post("/api/llm/analysis/gated", json={"state": lethal_payload(), "endpoint": "fake"})
    body = response.json()
    assert response.status_code == 200
    assert body["gate"] == "gate1"
    assert body["llm_used"] is False
    assert body["lethal_actions"] == body["chosen_actions"] == ["使用 Bolt → 敌方英雄"]
    assert body["chosen_actions"]
    assert body["chosen_actions"] == body["routes"][body["chosen_line_id"]]["actions"]
    assert completion.requests == []


def test_gated_api_preserves_unknown_card_coverage_and_avoids_lethal_shortcut(client, monkeypatch):
    test_client, router = client
    completion = FakeCompletion()
    monkeypatch.setattr(router, "complete", completion)
    response = test_client.post(
        "/api/llm/analysis/gated",
        json={
            "state": {
                "mana": 1,
                "opponent_health": 2,
                "hand": [{
                    "card_id": "unresolved-bolt",
                    "name": "未知直伤",
                    "cost": 1,
                    "damage": 2,
                    "effects": ["direct_damage"],
                    "known": False,
                    "coverage": "opaque",
                }],
            },
            "endpoint": "fake",
        },
    )
    body = response.json()
    assert response.status_code == 200
    assert body["gate"] != "gate1"
    assert completion.requests


def test_gated_api_gate2_single_candidate_and_invalid_parameters(client, monkeypatch):
    test_client, router = client
    completion = FakeCompletion()
    monkeypatch.setattr(router, "complete", completion)
    response = test_client.post("/api/llm/analysis/gated", json={"state": {"mana": 0, "opponent_health": 30}, "endpoint": "fake"})
    body = response.json()
    assert response.status_code == 200
    assert body["gate_reason"] == "single_candidate"
    assert len(body["routes"]) == 1
    assert body["chosen_actions"] == body["routes"][body["chosen_line_id"]]["actions"]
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
    body = response.json()
    assert response.status_code == 200
    assert body["gate_reason"] == "decisive_risk_gap"
    assert body["chosen_line_id"] == 1
    assert len(body["routes"]) == 3
    assert body["chosen_actions"] == body["routes"][1]["actions"]
    assert completion.requests == []


def test_gated_api_gate3_defaults_to_real_cvar_and_renders_anchors(client, monkeypatch):
    test_client, router = client
    completion = FakeCompletion('{"choice_id":0,"play_around":false,"reason":"fake"}')
    monkeypatch.setattr(router, "complete", completion)
    response = test_client.post("/api/llm/analysis/gated", json={"state": contested_payload(), "endpoint": "fake"})
    body = response.json()
    assert response.status_code == 200
    assert body["gate"] == "gate3"
    assert body["risk_anchor_source"] == "cvar"
    prompt = completion.requests[0][0].prompt
    assert '"line_id"' in prompt
    assert '"cvar"' in prompt and '"j_risk"' in prompt
    assert "api_key" not in prompt.lower()
    assert len(body["routes"]) == 3
    assert body["routes"][0]["risk"]["risk_anchor_source"] == "cvar"
    assert body["routes"][0]["risk"]["cvar"] != body["routes"][0]["score"]
    assert body["chosen_actions"] == body["routes"][body["chosen_line_id"]]["actions"]


def test_gated_api_uncompiled_tier3_forces_gate3_with_injected_anchors(client, monkeypatch):
    test_client, router = client
    completion = FakeCompletion('{"choice_id":0,"play_around":false,"reason":"fake"}')
    monkeypatch.setattr(router, "complete", completion)
    response = test_client.post(
        "/api/llm/analysis/gated",
        json={
            "state": contested_payload(tier3=True),
            "endpoint": "fake",
            "risk_by_line": {
                "0": {"j_risk": 1.0, "cvar": 0.0, "mean_value": 1.0, "die_next_turn_probability": 0.1, "lethal_probability": 0.0, "has_uncompiled_tier3_cards": False},
                "1": {"j_risk": 1.0, "cvar": 0.0, "mean_value": 1.0, "die_next_turn_probability": 0.1, "lethal_probability": 0.0, "has_uncompiled_tier3_cards": False},
                "2": {"j_risk": 0.8, "cvar": 0.0, "mean_value": 0.8, "die_next_turn_probability": 0.1, "lethal_probability": 0.0, "has_uncompiled_tier3_cards": True},
            },
        },
    )
    body = response.json()
    assert response.status_code == 200
    assert body["gate"] == "gate3"
    assert body["risk_anchor_source"] == "injected"
    assert len(body["routes"]) == 3
    assert body["routes"][0]["risk"]["has_uncompiled_tier3_cards"] is False
    assert body["routes"][2]["risk"]["has_uncompiled_tier3_cards"] is True
    assert body["routes"][0]["risk"]["risk_anchor_source"] == "injected"
    assert body["routes"][2]["risk"]["risk_anchor_source"] == "injected"
    assert body["chosen_actions"] == body["routes"][0]["actions"]


def test_gated_api_threat_payload_applies_gate2_penalty_and_gate3_alerts(client, monkeypatch):
    test_client, router = client
    completion = FakeCompletion('{"choice_id":1,"play_around":true,"reason":"threat-aware tie break"}')
    monkeypatch.setattr(router, "complete", completion)
    threat_payload = {
        "posterior": {"probabilities": {"control": 1.0}, "observation_count": 2},
        "profiles": [{"archetype": "control", "threats": {"board_clear": 0.8, "next_turn_lethal": 0.4, "wide_board": 0.3}}],
        "weights_by_line": {"0": {"board_clear": 0.1}, "1": {"next_turn_lethal": 0.2}, "2": {"wide_board": 0.1}},
    }
    response = test_client.post(
        "/api/llm/analysis/gated",
        json={"state": contested_payload(), "endpoint": "fake", "threat_penalty_by_line": threat_payload},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["gate"] == "gate3"
    assert body["threat_penalty"] == pytest.approx(0.08)
    assert len(body["threat_alerts"]) == 3
    prompt = completion.requests[0][0].prompt
    assert "Threat alerts:" in prompt
    assert "next_turn_lethal: 40%" in prompt


@pytest.mark.parametrize(
    "completion, expected_reason",
    [
        (FakeCompletion('{"choice_id":0,"play_around":false,"reason":"x"}', finish_reason="length"), "truncated"),
        (FakeCompletion(finish_reason=None), "unfinished"),
        (FakeCompletion(finish_reason="content_filter"), "unfinished"),
        (FakeCompletion("not-json"), "invalid_schema"),
        (FakeCompletion('{"choice_id":0,"play_around":false,"reason":"x"}', delay=0.05), "timeout"),
    ],
)
def test_gated_api_gate3_fallback_boundaries(client, monkeypatch, completion, expected_reason):
    test_client, router = client
    monkeypatch.setattr(router, "complete", completion)
    monkeypatch.setattr("app.llm.gating.solve_lethal", lambda state: type("Lethal", (), {"feasible": False, "actions": []})())
    monkeypatch.setattr(
        "app.routes_phase3a.plan_routes",
        lambda state, strategy, max_routes: [
            Route("A", [], 1.0, 0.0, 0.1),
            Route("B", [], 1.0, 0.0, 0.1),
        ],
    )
    monkeypatch.setattr(
        "app.routes_phase3a.evaluate_routes_with_cvar",
        lambda state, routes: {
            index: type("Anchor", (), {"j_risk": 1.0, "cvar": 1.0, "mean_value": 1.0, "die_next_turn_probability": 0.1, "lethal_probability": 0.0, "has_uncompiled_tier3_cards": False})()
            for index, _ in enumerate(routes)
        },
    )
    timeout = 0.001 if expected_reason == "timeout" else 5.5
    response = test_client.post("/api/llm/analysis/gated", json={"state": contested_payload(), "endpoint": "fake", "timeout": timeout})
    assert response.status_code == 200
    assert response.json()["gate"] == "fallback"
    assert response.json()["fallback_reason"] == expected_reason


def test_gated_api_default_cvar_triggers_gate3_for_uncompiled_tier3(client, monkeypatch):
    test_client, router = client
    completion = FakeCompletion('{"choice_id":1,"play_around":false,"reason":"考虑未编译三阶卡牌效应"}')
    monkeypatch.setattr(router, "complete", completion)
    monkeypatch.setattr(
        "app.llm.gating.solve_lethal",
        lambda state: type("Lethal", (), {"feasible": False, "actions": []})(),
    )
    monkeypatch.setattr(
        "app.routes_phase3a.plan_routes",
        lambda state, strategy, max_routes: [
            Route("强路线", [Action("play", "c_strong", description="强牌")], 10.0, 0.0, 0.0),
            Route("三阶路线", [Action("play", "TIER3_UNCOMPILED", description="三阶牌")], 0.1, 0.0, 0.1),
        ],
    )
    response = test_client.post(
        "/api/llm/analysis/gated",
        json={
            "state": {"mana": 1, "hand": [
                {"card_id": "c_strong", "name": "强牌", "cost": 1, "attack": 5, "health": 5},
                {"card_id": "TIER3_UNCOMPILED", "name": "三阶牌", "cost": 1, "attack": 1, "health": 1},
            ]},
            "endpoint": "fake",
            "delta_close": 0.01,
            "tier3_card_ids": ["TIER3_UNCOMPILED"],
            "compiled_card_ids": [],
        },
    )
    body = response.json()
    assert response.status_code == 200
    assert body["gate"] == "gate3"
    assert body["llm_used"] is True
    assert body["risk_anchor_source"] == "cvar"
    assert body["routes"][0]["risk"]["has_uncompiled_tier3_cards"] is False
    assert body["routes"][1]["risk"]["has_uncompiled_tier3_cards"] is True
    assert body["chosen_line_id"] == 1
