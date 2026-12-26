import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from app.game import Action, Card, CardCoverage, GameState, Route, card_from_json, solve_lethal
from app.game.bayesian_threats import ThreatProfile, build_threat_matrix
from app.core.contracts import DeckPosterior
from app.game.risk_eval import LinearValue, evaluate_risk
from app.llm.analysis import ContextAssembler, analyze_with_dag
from app.llm.gating import SolverAnchor, gate_and_rerank, gated_analysis
from app.llm.prompt import PromptBudgetExceeded, render_gate3_prompt
from app.llm.ranking import anchors_from_risk_evaluation
from app.llm.router import LLMEndpoint, LLMRequest, LLMRouter


class FakeRouter:
    def __init__(
        self,
        text: object = '{"choice_id":1,"play_around":false,"reason":"tie-break"}',
        *,
        delay: float = 0,
        finish_reason: str | None = "stop",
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
@pytest.mark.parametrize("coverage,basis", [
    (CardCoverage.PARTIAL_PROXY, "estimate"),
    (CardCoverage.OPAQUE, "unknown"),
    (CardCoverage.EXACT, "estimate"),
    (None, "estimate"),
])
async def test_incomplete_route_cannot_certify_or_skip_gate3(coverage, basis):
    game = GameState(mana=1, opponent_health=2, hand=[
        Card("bolt", "Bolt", cost=1, damage=2, effects={"direct_damage"}),
    ])
    route = Route("极限斩杀", solve_lethal(game).actions, 4.0, 1.0,
                  coverage=coverage, damage_basis=basis,
                  simulated_damage=None if basis == "unknown" else 2)
    router = FakeRouter(text='{"choice_id":0,"play_around":false,"reason":"compare"}')
    risk = SolverAnchor(1.0, 0.2, 0.4, 0.99, 1.0, False)
    result = await gate_and_rerank(game, [route], router, "fake", risk_by_line={0: risk})
    assert result["gate"] == "gate3"
    prompt = router.requests[0][0].prompt
    row, = json.loads(prompt.split("Candidates:", 1)[1])
    assert row["lethal_verified"] is False
    assert row["label"] != "极限斩杀"
    assert row["damage_basis"] == basis
    assert row["simulated_damage"] == route.simulated_damage
    assert row["next_turn_risk"] != risk.die_next_turn_probability
    assert "probability" not in prompt


@pytest.mark.asyncio
async def test_gate3_preserves_per_line_estimates_despite_decisive_score_gap():
    exact = Route("first", routes()[0].actions, 1.0, die_next_turn_probability=0.2,
                  coverage=CardCoverage.EXACT, damage_basis="exact", simulated_damage=1)
    proxy = Route("second", routes()[1].actions, 2.0, die_next_turn_probability=0.6,
                  coverage=CardCoverage.PARTIAL_PROXY, damage_basis="estimate", simulated_damage=3)
    router = FakeRouter()
    result = await gate_and_rerank(state(), [exact, proxy], router, "fake", risk_by_line=anchors(1.0))
    assert result["gate"] == "gate3"
    rows = json.loads(router.requests[0][0].prompt.split("Candidates:", 1)[1])
    assert [(row["simulated_damage"], row["damage_basis"], row["next_turn_risk"]) for row in rows] == [
        (1, "exact", 0.2), (3, "estimate", 0.6),
    ]


@pytest.mark.asyncio
async def test_legacy_anchor_probability_still_validated():
    risk = SolverAnchor(1.0, 0.2, 0.4, 0.99, 1.01, False)
    with pytest.raises(ValueError, match="lethal_probability"):
        await gate_and_rerank(state(), routes(), FakeRouter(), "fake", risk_by_line={0: risk})


@pytest.mark.asyncio
@pytest.mark.parametrize("lethal", [False, True])
@pytest.mark.parametrize("index", [0, 2])
@pytest.mark.parametrize("field,value", [
    ("j_risk", True), ("mean_value", float("nan")), ("cvar", float("inf")),
    ("die_next_turn_probability", -0.1), ("lethal_probability", 1.1),
    ("has_uncompiled_tier3_cards", 0),
])
async def test_anchor_validation_precedes_shortcuts_even_for_unused_lines(lethal, index, field, value):
    game = GameState(mana=1, opponent_health=2, hand=[
        Card("bolt", "Bolt", cost=1, damage=2, effects={"direct_damage"}),
    ]) if lethal else state()
    route = Route("bolt", solve_lethal(game).actions, 4.0) if lethal else routes()[0]
    risks = anchors()
    risks[index] = replace(risks[index], **{field: value})
    with pytest.raises(ValueError, match=field):
        await gate_and_rerank(game, [route], FakeRouter(), "fake", risk_by_line=risks)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["injected", "cvar"])
async def test_partial_anchor_sources_follow_the_selected_line(source):
    router = FakeRouter()
    result = await gate_and_rerank(state(), routes()[:2], router, "fake",
                                   risk_by_line={0: anchors()[0], 2: anchors()[2]}, risk_anchor_source=source)
    assert result["risk_anchor_source"] == "route_score_fallback"
    rows = json.loads(router.requests[0][0].prompt.split("Candidates:", 1)[1])
    assert [row["solver_anchors"]["risk_anchor_source"] for row in rows] == [source, "route_score_fallback"]
    result = await gate_and_rerank(state(), routes()[:1], router, "fake",
                                   risk_by_line=anchors(), risk_anchor_source=source)
    assert result["risk_anchor_source"] == source


@pytest.mark.asyncio
async def test_mode_keeps_instance_details_out_of_prompt_and_does_not_certify():
    game = GameState(mana=1, opponent_health=2, hand=[
        Card("bolt", "Bolt", cost=1, damage=2, effects={"direct_damage"}, instance_id="private-copy"),
    ])
    assembler = ContextAssembler()
    context = assembler.assemble(game)
    router = FakeRouter()
    router.endpoints = {"llama-local": LLMEndpoint("llama-local", "mock://local", "local")}
    result = await analyze_with_dag(1, context, router)
    first = result["context"]["numeric_results"]["routes"][0]
    assert first["action_details"][0]["source_ref"]["instance_id"] == "private-copy"
    assert first["lethal_verified"] is False
    assert first["lethal_probability"] == 0.0
    prompt = router.requests[0][0].prompt
    assert prompt == assembler.prompt(context)
    assert all(key in prompt for key in ("damage_basis", "simulated_damage", "next_turn_risk", "lethal_verified"))
    assert all(key not in prompt for key in ("private-copy", "action_details", "probability", "anti_lethal"))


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
        '{"choice_id":0,"choice_id":1,"play_around":false,"reason":"x"}',
        "[" * 1800 + "]" * 1800,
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
        state(), routes(), FakeRouter(delay=0.05), "fake", risk_by_line=anchors(gap=0.1), timeout=0.001
    )
    assert result["gate"] == "fallback"
    assert result["fallback_reason"] == "timeout"
    assert result["chosen_line_id"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata,reason", [
    ({}, "unfinished"),
    ({"finish_reason": None}, "unfinished"),
    ({"finish_reason": "content_filter"}, "unfinished"),
    ({"finish_reason": "length"}, "truncated"),
    ({"finish_reason": "stop"}, "response_too_long"),
])
async def test_gate3_only_complete_bounded_responses_can_override_risk_choice(metadata, reason):
    class Router:
        async def complete(self, request, endpoint):
            message = "x" * 4096 if reason == "response_too_long" else "x"
            reply = {"choice_id": 0, "play_around": False, "reason": message}
            return {"text": json.dumps(reply), "status_code": 200, **metadata}

    result = await gate_and_rerank(state(), routes(), Router(), "fake", risk_by_line=anchors(gap=0.1))
    assert result["gate"] == "fallback" and not result["llm_used"]
    assert result["fallback_reason"] == reason
    assert result["choice_id"] == result["chosen_line_id"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("finish,content,reason", [
    ("content_filter", None, "unfinished"),
    ("length", "", "truncated"),
    ("length", "<think>reasoning</think>", "truncated"),
    ("stop", "", "invalid_schema"),
])
async def test_router_preserves_empty_structured_completion_status(monkeypatch, finish, content, reason):
    async def post(client, url, **kwargs):
        return httpx.Response(200, request=httpx.Request("POST", url), json={"choices": [
            {"finish_reason": finish, "message": {"content": content}},
        ]})

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    router = LLMRouter()
    router.register(LLMEndpoint("loopback", "http://127.0.0.1"))
    result = await gate_and_rerank(state(), routes(), router, "loopback", risk_by_line=anchors(gap=0.1))
    assert result["fallback_reason"] == reason
    assert result["chosen_line_id"] == 1 and not result["llm_used"]


def test_gate3_prompt_keeps_scene_before_optional_card_text_or_notes():
    rows = [{"line_id": 0, "label": "A", "unknown_card_ids": ["A"], "card_coverage": "partial_proxy"}]
    scene = {"turn": 3, "mana": 2, "board": [{"name": "Public"}]}
    plain = render_gate3_prompt(rows, scene_summary=scene)
    assert "\nScene:" in plain and "Public" in plain
    limited = render_gate3_prompt(rows, scene_summary=scene, unknown_card_texts={"A": "hint" * 300},
                                  kb_context=["optional"], max_chars=len(plain))
    assert limited == plain
    with pytest.raises(PromptBudgetExceeded):
        render_gate3_prompt(rows, scene_summary=scene, max_chars=len(plain) - 1)
    with pytest.raises(ValueError, match="threat alerts"):
        render_gate3_prompt(rows, threat_alerts=[""])


@pytest.mark.asyncio
async def test_gate3_scene_overflow_retains_best_engine_choice_without_a_call():
    router = FakeRouter()
    result = await gate_and_rerank(
        state(), routes(), router, "fake", risk_by_line=anchors(gap=0.1),
        scene_summary={"board": [{"name": "x" * 5000}]},
    )
    assert not router.requests
    assert result["gate"] == "fallback" and not result["llm_used"]
    assert result["chosen_line_id"] == 1
    assert result["fallback_reason"] == "prompt_too_long"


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
