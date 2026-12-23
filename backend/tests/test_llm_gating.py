import asyncio
import json

import pytest

from app.game import Action, Card, CardCoverage, GameState, Route, card_from_json, solve_lethal
from app.game.bayesian_threats import ThreatProfile, build_threat_matrix
from app.core.contracts import DeckPosterior
from app.game.risk_eval import LinearValue, evaluate_risk
from app.llm.gating import SolverAnchor, gate_and_rerank, gated_analysis
from app.llm.ranking import anchors_from_risk_evaluation
from app.llm.router import LLMEndpoint, LLMRequest, LLMRouter


class FakeRouter:
    def __init__(
        self,
        text: object = '{"choice_id":1,"play_around":false,"reason":"tie-break"}',
        *,
        delay: float = 0,
        finish_reason: str | None = None,
        status_code: int | str | None = 200,
        error: Exception | None = None,
    ) -> None:
        self.text = text
        self.delay = delay
        self.finish_reason = finish_reason
        self.status_code = status_code
        self.error = error
        self.requests = []

    async def complete(self, request, endpoint):
        self.requests.append((request, endpoint))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return {
            "text": self.text,
            "usage": {"total_tokens": 12},
            "finish_reason": self.finish_reason,
            "status_code": self.status_code,
        }


def state() -> GameState:
    return GameState(mana=1, opponent_health=30)


def routes() -> list[Route]:
    return [
        Route("节奏施压", [Action("play", card_id="A", description="play A")], 1.0),
        Route("稳健防守", [Action("play", card_id="B", description="play B")], 0.9),
        Route("节奏施压", [Action("play", card_id="C", description="play C")], 0.8),
    ]


def anchors(gap: float = 0.0, tier3: bool = False) -> dict[int, SolverAnchor]:
    return {
        0: SolverAnchor(1.0, 0.2, 0.4, 0.1, 0.0, False),
        1: SolverAnchor(1.0 + gap, 0.2, 0.4, 0.1, 0.0, False),
        2: SolverAnchor(0.8, 0.2, 0.4, 0.1, 0.0, tier3),
    }


@pytest.mark.asyncio
async def test_gate1_lethal_avoids_router_and_returns_solver_actions():
    lethal_state = GameState(
        mana=1,
        opponent_health=2,
        hand=[Card("bolt", "Bolt", cost=1, damage=2, effects={"direct_damage"})],
    )
    result = await gate_and_rerank(
        lethal_state,
        [Route("极限斩杀", [Action("play", "bolt", "wrong", description="使用 Bolt → 敌方英雄")], 5.0, 1.0),
         Route("普通路线", solve_lethal(lethal_state).actions, 4.0)],
        FakeRouter(),
        "fake",
    )
    assert result["gate"] == "gate1"
    assert result["chosen_line_id"] == 1
    assert result["lethal_actions"]
    assert result["llm_used"] is False


@pytest.mark.asyncio
async def test_label_or_uncompiled_action_cannot_certify_a_different_lethal():
    lethal = GameState(mana=1, opponent_health=2, hand=[
        Card("bolt", "Bolt", cost=1, damage=2, effects={"direct_damage"}),
    ])
    actual = solve_lethal(lethal).actions
    mismatch = [Action("play", "bolt", "different", description=actual[0].description)]
    for actions, tier3 in [(mismatch, frozenset()), (actual, frozenset({"bolt"}))]:
        choice = await gate_and_rerank(lethal, [Route("极限斩杀", actions, 9.0, 1.0)], FakeRouter(), "fake",
                                      tier3_card_ids=tier3)
        assert choice["gate"] != "gate1" and not choice.get("lethal_actions")


@pytest.mark.asyncio
async def test_gate2_decisive_risk_gap_chooses_highest_risk_anchor_without_llm():
    router = FakeRouter()
    result = await gate_and_rerank(
        state(), routes(), router, "fake", risk_by_line=anchors(0.5)
    )
    assert result["gate"] == "gate2"
    assert result["chosen_line_id"] == 1
    assert not router.requests


@pytest.mark.asyncio
async def test_gate2_proxy_single_candidate_flows_to_gate3():
    proxy = card_from_json({
        "card_id": "MODERN_MINION", "name": "Unmodeled Minion", "cost": 1,
        "attack": 2, "health": 2, "type": "MINION", "text": "Unmodeled effect.",
    })
    router = FakeRouter(text='{"choice_id":0,"play_around":false,"reason":"proxy route"}')
    result = await gate_and_rerank(
        GameState(mana=1, hand=[proxy]),
        [Route("节奏施压", [Action("play", card_id=proxy.card_id, description="play proxy")], 1.0)],
        router, "fake", risk_by_line={0: anchors()[0]},
    )
    assert result["gate"] == "gate3"
    assert router.requests
    payload = json.loads(router.requests[0][0].prompt.split("Candidates:", 1)[1])
    assert payload[0]["solver_anchors"]["card_coverage"] == CardCoverage.PARTIAL_PROXY.value


@pytest.mark.asyncio
async def test_gate2_single_candidate_short_circuits_without_llm():
    router = FakeRouter()
    result = await gate_and_rerank(
        state(), [routes()[0]], router, "fake", risk_by_line={0: anchors()[0]}
    )
    assert result["gate"] == "gate2"
    assert result["gate_reason"] == "single_candidate"
    assert result["chosen_line_id"] == 0
    assert not router.requests


@pytest.mark.asyncio
async def test_uncompiled_third_top_k_candidate_forces_gate3():
    router = FakeRouter()
    result = await gate_and_rerank(
        state(), routes(), router, "fake", risk_by_line=anchors(0.5, tier3=True)
    )
    assert result["gate"] == "gate3"
    assert router.requests


@pytest.mark.asyncio
async def test_gate3_sends_immutable_candidates_and_solver_anchors():
    candidate_routes = routes()
    original_score = candidate_routes[0].score
    original_actions = list(candidate_routes[0].actions)
    router = FakeRouter()
    result = await gate_and_rerank(
        state(), candidate_routes, router, "fake", risk_by_line=anchors()
    )
    assert result["gate"] == "gate3"
    assert result["chosen_line_id"] == 1
    assert result["choice_id"] == 1
    assert result["play_around"] is False
    request = router.requests[0][0]
    payload = json.loads(request.prompt.split("Candidates:", 1)[1])
    assert len(payload) == 3
    assert payload[0]["line_id"] == 0
    assert "chosen_line_id" not in payload[0]
    assert "j_risk" in payload[0]["solver_anchors"]
    assert "secret" not in request.prompt.lower()
    assert request.enable_thinking is False
    assert candidate_routes[0].score == original_score
    assert candidate_routes[0].actions == original_actions


@pytest.mark.asyncio
async def test_threat_penalty_changes_gate2_order_and_alerts_reach_gate3():
    matrix = build_threat_matrix(
        DeckPosterior({"control": 1.0}, observation_count=1),
        [ThreatProfile("control", {"board_clear": 0.8, "next_turn_lethal": 0.4, "wide_board": 0.3, "extra": 0.2})],
        horizon_turns=1,
    )
    router = FakeRouter()
    result = await gate_and_rerank(
        state(), routes(), router, "fake", risk_by_line=anchors(0.1),
        threat_matrix=matrix,
        threat_weights_by_line={0: {"next_turn_lethal": 2.0}, 1: {"board_clear": 2.0}, 2: {"wide_board": 2.0}},
    )
    assert result["gate"] == "gate3"
    assert result["chosen_line_id"] == 1
    assert len(result["threat_alerts"]) == 3
    assert result["threat_penalty"] == pytest.approx(1.6)
    prompt = router.requests[0][0].prompt
    assert prompt.count("Threat alerts:") == 1
    assert "next_turn_lethal: 40%" in prompt
    assert "extra: 20%" not in prompt


@pytest.mark.asyncio
async def test_threat_penalty_can_make_gate2_gap_decisive_without_llm():
    matrix = build_threat_matrix(
        DeckPosterior({"control": 1.0}, observation_count=1),
        [ThreatProfile("control", {"clear": 1.0})],
    )
    router = FakeRouter()
    result = await gate_and_rerank(
        state(), routes(), router, "fake", risk_by_line=anchors(0.3),
        threat_matrix=matrix, threat_weights_by_line={0: {"clear": 1.0}},
    )
    assert result["gate"] == "gate2"
    assert result["chosen_line_id"] == 1
    assert not router.requests


@pytest.mark.asyncio
async def test_threat_payload_rejects_unknown_candidates_and_invalid_weights():
    matrix = build_threat_matrix(
        DeckPosterior({"control": 1.0}, observation_count=1),
        [ThreatProfile("control", {"clear": 1.0})],
    )
    with pytest.raises(ValueError, match="current candidates"):
        await gate_and_rerank(
            state(), routes(), FakeRouter(), "fake", threat_matrix=matrix,
            threat_weights_by_line={99: {"clear": 1.0}},
        )
    with pytest.raises(ValueError, match="non-negative"):
        await gate_and_rerank(
            state(), routes(), FakeRouter(), "fake", threat_matrix=matrix,
            threat_weights_by_line={0: {"clear": -1.0}},
        )


@pytest.mark.asyncio
async def test_gate1_remains_solver_authoritative_with_threat_penalties():
    matrix = build_threat_matrix(
        DeckPosterior({"control": 1.0}, observation_count=1),
        [ThreatProfile("control", {"lethal": 1.0})],
    )
    router = FakeRouter()
    lethal_state = GameState(
        mana=1, opponent_health=2,
        hand=[Card("bolt", "Bolt", cost=1, damage=2, effects={"direct_damage"})],
    )
    result = await gate_and_rerank(
        lethal_state, [Route("普通路线", solve_lethal(lethal_state).actions, 5.0)], router, "fake",
        threat_matrix=matrix, threat_weights_by_line={0: {"lethal": 100.0}},
    )
    assert result["gate"] == "gate1"
    assert not router.requests


@pytest.mark.asyncio
async def test_gated_analysis_forwards_threat_penalties():
    matrix = build_threat_matrix(
        DeckPosterior({"control": 1.0}, observation_count=1),
        [ThreatProfile("control", {"clear": 0.8})],
    )
    result = await gated_analysis(
        GameState(mana=0, opponent_health=30), FakeRouter(), "fake", top_k=3,
        threat_matrix=matrix, threat_weights_by_line={0: {"clear": 2.0}},
    )
    assert result["gate"] == "gate2"
    assert result["threat_alerts"] == ["clear: 80% within 1 turn(s)"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "",
        "1.0",
        "-1",
        '{"choice_id":true,"play_around":false,"reason":"x"}',
        '{"choice_id":42,"play_around":false,"reason":"x"}',
        '{"choice_id":0,"play_around":false,"reason":"x","actions":[]}',
        '{"choice_id":0,"play_around":1,"reason":"x"}',
        '{"choice_id":0,"play_around":false,"reason":1}',
        '{"choice_id":0,"play_around":false,"reason":""}',
    ],
)
async def test_gate3_invalid_schema_falls_back_to_best_risk_line(text):
    result = await gate_and_rerank(
        state(), routes(), FakeRouter(text), "fake", risk_by_line=anchors()
    )
    assert result["gate"] == "fallback"
    assert result["fallback_reason"] == "invalid_schema"
    assert result["chosen_line_id"] == 0


@pytest.mark.asyncio
async def test_gate3_truncation_and_router_error_have_distinct_fallback_reasons():
    truncated = await gate_and_rerank(
        state(), routes(), FakeRouter(finish_reason="length"), "fake", risk_by_line=anchors()
    )
    failed = await gate_and_rerank(
        state(), routes(), FakeRouter(error=RuntimeError("offline")), "fake", risk_by_line=anchors()
    )
    assert truncated["fallback_reason"] == "truncated"
    assert failed["fallback_reason"] == "router_error"


@pytest.mark.asyncio
async def test_gate3_timeout_has_timeout_fallback_reason():
    result = await gate_and_rerank(
        state(), routes(), FakeRouter(delay=0.05), "fake", risk_by_line=anchors(), timeout=0.001
    )
    assert result["gate"] == "fallback"
    assert result["fallback_reason"] == "timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [None, "200", True, 503])
async def test_gate3_malformed_status_code_falls_back(status_code):
    result = await gate_and_rerank(
        state(), routes(), FakeRouter(status_code=status_code), "fake", risk_by_line=anchors()
    )
    assert result["gate"] == "fallback"
    assert result["fallback_reason"] == "router_error"


@pytest.mark.asyncio
async def test_exact_risk_evaluation_can_supply_solver_anchor():
    value_model = LinearValue((0.0,) * 30)
    evaluation = evaluate_risk(
        state(), [(state(), 1.0)], value_model, beta_max=1.0, kappa=1.0, tau_lead=0.0
    )
    risk_by_line = {
        index: anchors_from_risk_evaluation(route, evaluation)
        for index, route in enumerate(routes())
    }
    result = await gate_and_rerank(state(), routes(), FakeRouter(), "fake", risk_by_line=risk_by_line)
    assert result["gate"] == "gate3"
    assert result["risk_anchor_source"] == "solver"


@pytest.mark.asyncio
async def test_gated_analysis_uses_real_game_state_and_engine_routes():
    result = await gated_analysis(
        GameState(mana=0, opponent_health=30),
        FakeRouter(),
        "fake",
        top_k=3,
    )
    assert result["gate"] == "gate2"
    assert result["gate_reason"] == "single_candidate"


def test_router_disables_deepseek_thinking(monkeypatch):
    captured: dict[str, object] = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

    class Client:
        def __init__(self, **kwargs):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json, headers):
            captured["payload"] = json
            return Response()

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    router = LLMRouter(allow_remote=True)
    router.register(LLMEndpoint("deepseek", "https://example.test/v1", "deepseek-flash", supports_thinking=True))
    asyncio.run(router.complete(LLMRequest("rerank", enable_thinking=False), "deepseek"))
    assert captured["payload"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert captured["payload"]["thinking"] == {"type": "disabled"}
