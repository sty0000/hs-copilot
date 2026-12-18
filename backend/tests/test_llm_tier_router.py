import asyncio
import json

import pytest

from app.llm import (
    DeterministicSSEStub,
    LLMEndpoint,
    LLMRequest,
    LLMRouter,
    RoutingTier,
    TierRouter,
    WatchdogLimits,
)


class StreamRouter:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.requests = []

    async def complete(self, request, endpoint):
        self.requests.append((request, endpoint))
        if self.error:
            raise self.error
        return self.response


def event(*, reasoning="", content="", finish_reason=None):
    return {"choices": [{"delta": {"reasoning_content": reasoning, "content": content}, "finish_reason": finish_reason}]}


def test_deepseek_flash_exposes_thinking_level_and_disabled_mode(monkeypatch):
    captured = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

    class Client:
        def __init__(self, **kwargs):
            pass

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
    router.register(LLMEndpoint("flash", "https://example.test/v1", "deepseek-flash", supports_thinking=True))
    asyncio.run(router.complete(LLMRequest("x", enable_thinking=True, thinking_level="low", reasoning_budget=64), "flash"))
    assert captured["payload"]["thinking"] == {"type": "enabled"}
    assert captured["payload"]["thinking_level"] == "low"
    asyncio.run(router.complete(LLMRequest("x", thinking_level="off"), "flash"))
    assert captured["payload"]["thinking"] == {"type": "disabled"}


def test_deterministic_sse_stub_and_thinking_token_watchdog():
    router = LLMRouter()
    router.register(LLMEndpoint("flash", "mock://sse", "deepseek-flash", supports_thinking=True))
    router.register_sse_stub("flash", DeterministicSSEStub([event(reasoning="one two three", content="answer"), "data: [DONE]"]))
    result = asyncio.run(router.complete(LLMRequest("x", stream=True, reasoning_budget=700), "flash"))
    assert result["text"] == "answer"

    router.register_sse_stub("flash", DeterministicSSEStub([event(reasoning="one two three four", content="answer")]))
    with pytest.raises(Exception, match="thinking_token_limit"):
        asyncio.run(router.complete(LLMRequest("x", stream=True, watchdog=WatchdogLimits(thinking_tokens=3)), "flash"))


def test_three_tier_router_direct_local_cloud_and_reserved_tier2():
    candidate = {"chosen_line_id": 0}
    router = StreamRouter({"text": "cloud", "model": "flash"})
    tiers = TierRouter(router, local_endpoint="local", cloud_endpoint="cloud")
    assert asyncio.run(tiers.route(RoutingTier.TIER0, LLMRequest("x"), candidate))["llm_used"] is False
    local = asyncio.run(tiers.route(RoutingTier.TIER1, LLMRequest("x"), candidate))
    assert local["text"] == "cloud" and router.requests[-1][1] == "local"
    reserved = asyncio.run(tiers.route(RoutingTier.TIER2, LLMRequest("x"), candidate))
    assert reserved["fallback_reason"] == "tier2_reserved"
    upgraded = asyncio.run(tiers.route(RoutingTier.TIER1, LLMRequest("x"), candidate, coverage="partial_proxy"))
    assert upgraded["tier"] == "tier3" and router.requests[-1][1] == "cloud"


def test_three_tier_router_remote_llm_is_disabled_by_default():
    router = LLMRouter()
    router.register(LLMEndpoint("remote", "https://example.test/v1", "remote-model"))
    result = asyncio.run(
        TierRouter(router, cloud_endpoint="remote").route(
            RoutingTier.TIER3, LLMRequest("x"), {"chosen_line_id": 2}
        )
    )
    assert result["fallback"] is True
    assert result["fallback_reason"] == "router_error"
    assert result["chosen_line_id"] == 2


@pytest.mark.parametrize(
    ("reason", "router"),
    [("timeout", StreamRouter(error=asyncio.TimeoutError())), ("http_error", StreamRouter(error=RuntimeError("HTTP 503")))],
)
def test_three_tier_errors_fallback_to_verified_candidate(reason, router):
    result = asyncio.run(TierRouter(router, cloud_endpoint="cloud").route(RoutingTier.TIER3, LLMRequest("x"), {"chosen_line_id": 2}))
    assert result["fallback"] is True
    assert result["chosen_line_id"] == 2
    assert result["fallback_reason"] in {"wall_clock_exceeded", "router_error"}


def test_three_tier_watchdog_circuits_repeated_backtracking_and_engine_validation():
    router = LLMRouter()
    router.register(LLMEndpoint("cloud", "mock://sse", "deepseek-flash", supports_thinking=True))
    router.register_sse_stub("cloud", DeterministicSSEStub([event(reasoning="回退 回退 回退", content="unsafe")]))
    tiers = TierRouter(router, cloud_endpoint="cloud", watchdog=WatchdogLimits())
    result = asyncio.run(tiers.route(RoutingTier.TIER3, LLMRequest("x", enable_thinking=True), {"chosen_line_id": 7}))
    assert result["fallback_reason"] == "repeated_backtracking_words"

    good = asyncio.run(TierRouter(StreamRouter({"text": "candidate"}), cloud_endpoint="cloud").route(
        RoutingTier.TIER3, LLMRequest("x"), {"chosen_line_id": 7}, validator=lambda _: False
    ))
    assert good["fallback_reason"] == "engine_validation_failed"
