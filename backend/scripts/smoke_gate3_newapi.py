from __future__ import annotations

"""Manual local New API smoke test for the gated reranker.

This script is intentionally not run by automated tests. It issues at most two API
requests: Gate 1 is local-only, while scenarios 2 and 3 each make one rerank call.
"""

import asyncio
import os
import sys
import time
from typing import Any

from app.game import Action, Card, GameState, Route
from app.llm import LLMEndpoint, LLMRouter, gate_and_rerank


BASE_URL = os.environ.get("HS_PILOT_BASE_URL", "http://127.0.0.1:3000/v1")
MODEL = os.environ.get("HS_PILOT_MODEL", "deepseek-flash")


class RecordingRouter(LLMRouter):
    def __init__(self) -> None:
        super().__init__()
        self.last_response: dict[str, Any] | None = None

    async def complete(self, request, endpoint=None):
        response = await super().complete(request, endpoint)
        self.last_response = response
        return response


def _routes(*, tier3: bool = False) -> list[Route]:
    if tier3:
        return [
            Route("节奏施压", [Action("play", "line_a", description="使用路线 A")], 2.0),
            Route("稳健防守", [Action("play", "line_b", description="使用路线 B")], 1.0),
            Route("节奏施压", [Action("play", "UNCOMPILED_TIER3", description="使用路线 C")], 0.8),
        ]
    return [
        Route("节奏施压", [Action("play", "line_a", description="使用路线 A")], 1.0),
        Route("稳健防守", [Action("play", "line_b", description="使用路线 B")], 1.0),
        Route("节奏施压", [Action("play", "line_c", description="使用路线 C")], 0.8),
    ]


async def _run_scenario(
    name: str,
    state: GameState,
    routes: list[Route],
    router: RecordingRouter,
    *,
    tier3_card_ids: frozenset[str] = frozenset(),
) -> None:
    router.last_response = None
    started = time.perf_counter()
    result = await gate_and_rerank(
        state,
        routes,
        router,
        "newapi-local",
        tier3_card_ids=tier3_card_ids,
        timeout=5.5,
    )
    elapsed_ms = round((time.perf_counter() - started) * 1000)
    raw = (router.last_response or {}).get("raw", {})
    choice = raw.get("choices", [{}])[0] if isinstance(raw, dict) else {}
    message = choice.get("message", {}) if isinstance(choice, dict) else {}
    print({
        "scenario": name,
        "gate": result["gate"],
        "chosen_line_id": result["chosen_line_id"],
        "fallback_reason": result.get("fallback_reason"),
        "latency_ms": elapsed_ms,
        "finish_reason": (router.last_response or {}).get("finish_reason"),
        "usage": result.get("token_usage"),
        "reasoning_content_present": bool(message.get("reasoning_content")),
    })


async def main() -> None:
    api_key = os.environ.get("HS_PILOT_API_KEY")
    if not api_key:
        raise RuntimeError("HS_PILOT_API_KEY is required; the script does not read secret files")

    router = RecordingRouter()
    router.register(LLMEndpoint(
        "newapi-local",
        base_url=BASE_URL,
        model=MODEL,
        supports_thinking=True,
        api_key=api_key,
    ))

    await _run_scenario(
        "gate1_lethal_no_request",
        GameState(
            mana=1,
            opponent_health=2,
            hand=[Card("bolt", "Bolt", cost=1, damage=2, effects={"direct_damage"})],
        ),
        [Route("极限斩杀", [], 1.0, lethal_probability=1.0)],
        router,
    )
    await _run_scenario(
        "gate3_tied_rerank",
        GameState(mana=0, opponent_health=30),
        _routes(),
        router,
    )
    await _run_scenario(
        "gate3_uncompiled_tier3_rerank",
        GameState(mana=0, opponent_health=30),
        _routes(tier3=True),
        router,
        tier3_card_ids=frozenset({"UNCOMPILED_TIER3"}),
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except RuntimeError as exc:
        print(f"smoke test failed: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
