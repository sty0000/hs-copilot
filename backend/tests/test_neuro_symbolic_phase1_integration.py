from __future__ import annotations

import json

import pytest

from app.game import Card, GameState, card_coverage, candidate_lines, plan_routes
from app.llm.gating import SolverAnchor, gate_and_rerank
from app.llm.router import (
    DeterministicSSEStub,
    LLMEndpoint,
    LLMRequest,
    LLMRouter,
    RoutingTier,
    ThreeTierRouter,
)


class Gate3Stub:
    """Deterministic Gate 3 response recorder; no network transport is used."""

    def __init__(self, choice_id: int) -> None:
        self.choice_id = choice_id
        self.requests: list[tuple[LLMRequest, str]] = []

    async def complete(self, request: LLMRequest, endpoint: str) -> dict[str, object]:
        self.requests.append((request, endpoint))
        return {
            "status_code": 200,
            "finish_reason": "stop",
            "text": json.dumps(
                {
                    "choice_id": self.choice_id,
                    "play_around": False,
                    "reason": "deterministic local Gate3 tie-break",
                },
                ensure_ascii=False,
            ),
            "usage": {"total_tokens": 0},
        }


@pytest.mark.asyncio
async def test_engine_coverage_gate3_then_local_three_tier_router():
    state = GameState(
        mana=3,
        opponent_health=30,
        hand=[
            Card("bolt-a", "公开直伤 A", cost=1, damage=1, effects={"direct_damage"}, card_type="SPELL"),
            Card("bolt-b", "公开直伤 B", cost=1, damage=1, effects={"direct_damage"}, card_type="SPELL"),
            Card("bolt-c", "公开直伤 C", cost=1, damage=1, effects={"direct_damage"}, card_type="SPELL"),
        ],
    )

    # The symbolic engine exposes three exact-coverage candidates to Gate 3.
    routes = plan_routes(state, max_routes=3)
    lines = candidate_lines(state, top_k=3)
    assert len(routes) == len(lines) == 3
    assert card_coverage(state)["coverage_ratio"] == 1.0
    assert {line.card_coverage.value for line in lines} == {"exact"}

    gate3 = Gate3Stub(choice_id=1)
    anchors = {
        index: SolverAnchor(
            j_risk=1.0,
            cvar=0.5,
            mean_value=1.0,
            die_next_turn_probability=0.1,
            lethal_probability=0.0,
            has_uncompiled_tier3_cards=False,
        )
        for index in range(3)
    }
    gated = await gate_and_rerank(
        state,
        routes,
        gate3,
        "local-gate3",
        risk_by_line=anchors,
        top_k=3,
    )
    assert gated["gate"] == "gate3"
    assert gated["gate_reason"] == "close_risk_or_uncompiled_tier3"
    assert gated["chosen_line_id"] == 1
    assert gated["llm_used"] is True
    assert len(gate3.requests) == 1
    assert gate3.requests[0][1] == "local-gate3"

    # The selected, gate-validated candidate is then sent through a local-only
    # Tier 1 SSE stub. The validator rejects any response other than this shape.
    local_router = LLMRouter()
    local_router.register(LLMEndpoint("local-tier", "mock://local-tier", "deterministic-local"))
    local_router.register_sse_stub(
        "local-tier",
        DeterministicSSEStub(
            [
                {
                    "choices": [
                        {
                            "delta": {"content": '{"chosen_line_id":1,"gate":"gate3"}'},
                            "finish_reason": "stop",
                        }
                    ]
                },
                "data: [DONE]",
            ]
        ),
    )
    tier_router = ThreeTierRouter(local_router, local_endpoint="local-tier")
    tiered = await tier_router.route(
        RoutingTier.TIER1,
        LLMRequest("validate the selected candidate", timeout=1.0),
        {"chosen_line_id": gated["chosen_line_id"], "gate": gated["gate"]},
        coverage=lines[0].card_coverage.value,
        validator=lambda response: json.loads(response["text"])
        == {"chosen_line_id": 1, "gate": "gate3"},
    )
    assert tiered["tier"] == "tier1"
    assert tiered["llm_used"] is True
    assert tiered["fallback"] is False
    assert tiered["chosen_line_id"] == 1
    assert tiered["text"] == '{"chosen_line_id":1,"gate":"gate3"}'
