from __future__ import annotations

import asyncio
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, AsyncIterable, Awaitable, Callable, Iterable


@dataclass(slots=True)
class LLMEndpoint:
    name: str
    base_url: str = "mock://local"
    model: str = "Qwen3.5-9B-Q4_K_M"
    enabled: bool = True
    api_key_env: str | None = None
    supports_thinking: bool = False
    api_key: str | None = field(default=None, repr=False)

    def public_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("api_key_env", None)
        data.pop("api_key", None)
        data["has_api_key"] = bool(self.api_key or (self.api_key_env and os.getenv(self.api_key_env)))
        return data


@dataclass(frozen=True, slots=True)
class WatchdogLimits:
    thinking_tokens: int = 700
    wall_clock_seconds: float = 2.8
    repeated_backtracking_words: int = 3

    def __post_init__(self) -> None:
        if self.thinking_tokens <= 0 or self.wall_clock_seconds <= 0 or self.repeated_backtracking_words <= 0:
            raise ValueError("watchdog limits must be positive")


@dataclass(slots=True)
class LLMRequest:
    prompt: str
    mode: str = "offline"
    enable_thinking: bool = False
    reasoning_budget: int = 0
    max_tokens: int | None = None
    reasoning_effort: str | None = None
    thinking_level: str | None = None
    schema: dict[str, Any] | None = None
    timeout: float | None = None
    stream: bool = False
    watchdog: WatchdogLimits | None = None

    def __post_init__(self) -> None:
        if self.reasoning_budget < 0:
            raise ValueError("reasoning_budget must be non-negative")
        if self.max_tokens is not None and self.max_tokens <= 0:
            raise ValueError("max_tokens must be positive")
        if self.timeout is not None and self.timeout <= 0:
            raise ValueError("LLM request timeout must be positive")
        if self.thinking_level is not None and self.thinking_level not in {"off", "low", "medium", "high"}:
            raise ValueError("thinking_level must be one of off, low, medium, high")
        if self.thinking_level == "off":
            self.enable_thinking = False


class LLMRouter:
    def __init__(self, *, allow_remote: bool = False) -> None:
        self.allow_remote = allow_remote
        self.inference_enabled = True
        self.endpoints: dict[str, LLMEndpoint] = {"local-mock": LLMEndpoint("local-mock")}
        self.active = "local-mock"
        self._sse_stubs: dict[str, DeterministicSSEStub] = {}

    def register_sse_stub(self, endpoint: str, stub: DeterministicSSEStub) -> None:
        """Register an offline SSE source; this never creates a network request."""
        self._sse_stubs[endpoint] = stub

    def register(self, endpoint: LLMEndpoint) -> None:
        self.endpoints[endpoint.name] = endpoint

    def disable(self, name: str) -> None:
        endpoint = self.endpoints.get(name)
        if endpoint:
            endpoint.enabled = False
        if self.active == name:
            self.active = "local-mock"

    def select(self, name: str) -> LLMEndpoint:
        endpoint = self.endpoints.get(name)
        if endpoint is None:
            raise ValueError(f"unknown endpoint: {name}")
        if not endpoint.enabled:
            raise ValueError(f"endpoint disabled: {name}")
        self.active = name
        return endpoint

    async def complete(self, request: LLMRequest, endpoint: str | None = None) -> dict[str, Any]:
        if not self.inference_enabled:
            raise RuntimeError("inference disabled in tracker-only mode")
        selected = self.endpoints.get(endpoint or self.active)
        if selected is None:
            raise ValueError(f"unknown endpoint: {endpoint or self.active}")
        if not selected.enabled:
            raise ValueError(f"endpoint disabled: {selected.name}")
        if request.timeout is not None and request.timeout <= 0:
            raise ValueError("LLM request timeout must be positive")
        if selected.base_url.startswith("mock://"):
            stub = self._sse_stubs.get(selected.name)
            if request.stream and stub is not None:
                return await _read_sse_response(stub, selected, request)
            return {
                "text": "离线 Mock：已完成候选路线排序。",
                "model": selected.model,
                "thinking": request.enable_thinking,
                "reasoning_budget": request.reasoning_budget,
            }
        if not _is_loopback_url(selected.base_url) and not self.allow_remote:
            raise RuntimeError(f"remote LLM endpoint is disabled in offline mode: {selected.name}")

        import httpx

        thinking_enabled = request.enable_thinking and request.thinking_level != "off"
        payload: dict[str, Any] = {
            "model": selected.model,
            "messages": [{"role": "user", "content": request.prompt}],
            "stream": request.stream,
        }
        if request.max_tokens is not None:
            payload["max_tokens"] = request.max_tokens
        if selected.supports_thinking:
            payload["chat_template_kwargs"] = {"enable_thinking": thinking_enabled}
            if "deepseek" in selected.model.lower():
                payload["thinking"] = {"type": "enabled" if thinking_enabled else "disabled"}
                if request.thinking_level and request.thinking_level != "off":
                    payload["thinking_level"] = request.thinking_level
            if not thinking_enabled and "deepseek" in selected.model.lower():
                payload["thinking"] = {"type": "disabled"}
            if thinking_enabled and _is_loopback_url(selected.base_url):
                raise RuntimeError(f"short thinking is unavailable for local llama-server: {selected.name}")
            if thinking_enabled:
                payload["reasoning_budget"] = request.reasoning_budget
                if request.reasoning_effort:
                    payload["reasoning_effort"] = request.reasoning_effort

        headers: dict[str, str] = {}
        api_key = os.getenv(selected.api_key_env) if selected.api_key_env else None
        api_key = api_key or selected.api_key
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            client_options: dict[str, Any] = {"timeout": request.timeout if request.timeout is not None else 30}
            if _is_loopback_url(selected.base_url):
                client_options["trust_env"] = False
            async with httpx.AsyncClient(**client_options) as client:
                response = await client.post(
                    _chat_completions_url(selected.base_url),
                    json=payload,
                    headers=headers,
                )
                response.raise_for_status()
                if request.stream:
                    return await _read_sse_response(response, selected, request)
                data = response.json()
        except httpx.HTTPError as exc:
            raise RuntimeError(f"LLM endpoint unavailable: {selected.name}") from exc
        choice = data.get("choices", [{}])[0]
        message = choice.get("message", {})
        text = message.get("content", "")
        reasoning = message.get("reasoning_content", "")
        if not isinstance(text, str):
            text = ""
        if not isinstance(reasoning, str):
            reasoning = ""
        # Gate 3 classifies filtered/truncated structured replies by finish
        # reason even if the provider supplied no final text.
        if request.schema is None and not text.strip():
            if reasoning.strip():
                raise RuntimeError(f"LLM endpoint returned reasoning without final content: {selected.name}")
            raise RuntimeError(f"LLM endpoint returned no text: {selected.name}")
        cleaned = strip_think(text)
        if request.schema is None and not cleaned:
            raise RuntimeError(f"LLM endpoint returned only hidden reasoning: {selected.name}")
        return {
            "text": cleaned,
            "raw": data,
            "model": selected.model,
            "finish_reason": choice.get("finish_reason"),
            "usage": data.get("usage"),
        }


class RoutingTier(str, Enum):
    """Execution tiers; Tier 2 is intentionally reserved for a later policy."""

    TIER0 = "tier0"
    TIER1 = "tier1"
    TIER2 = "tier2"
    TIER3 = "tier3"


@dataclass(frozen=True, slots=True)
class WatchdogResult:
    thinking_tokens: int
    elapsed_seconds: float
    repeated_backtracking_words: int


class WatchdogTrip(RuntimeError):
    def __init__(self, reason: str, result: WatchdogResult) -> None:
        super().__init__(reason)
        self.reason = reason
        self.result = result


class DeterministicSSEStub:
    """Small local-only SSE response used by router tests and offline probes."""

    def __init__(self, events: Iterable[dict[str, Any] | str], *, delay: float = 0.0) -> None:
        if delay < 0:
            raise ValueError("delay must be non-negative")
        self._lines = tuple(
            event if isinstance(event, str) else f"data: {json.dumps(event, ensure_ascii=False)}"
            for event in events
        )
        self.delay = delay

    def aiter_lines(self) -> AsyncIterable[str]:
        async def iterator() -> AsyncIterable[str]:
            for line in self._lines:
                if self.delay:
                    await asyncio.sleep(self.delay)
                yield line

        return iterator()


def _token_count(text: str) -> int:
    # Deterministic approximation suitable for a watchdog; provider usage wins when present.
    return len(re.findall(r"\w+|[^\w\s]", text, flags=re.UNICODE))


def _backtracking_count(text: str) -> int:
    terms = ("回退", "撤回", "重新考虑", "再考虑", "等等", "but", "however")
    return max((len(re.findall(re.escape(term), text, flags=re.IGNORECASE)) for term in terms), default=0)


async def _read_sse_response(response: Any, selected: LLMEndpoint, request: LLMRequest) -> dict[str, Any]:
    limits = request.watchdog or WatchdogLimits(thinking_tokens=request.reasoning_budget or 700)
    started = time.monotonic()
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    usage: dict[str, Any] | None = None
    finish_reason: str | None = None
    async for raw_line in response.aiter_lines():
        elapsed = time.monotonic() - started
        if elapsed > limits.wall_clock_seconds:
            raise WatchdogTrip("wall_clock_exceeded", WatchdogResult(_token_count("".join(reasoning_parts)), elapsed, _backtracking_count("".join(reasoning_parts))))
        line = raw_line.strip()
        if not line or not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        try:
            event = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"invalid SSE event from {selected.name}") from exc
        usage = event.get("usage") or usage
        choice = (event.get("choices") or [{}])[0]
        delta = choice.get("delta") or {}
        content = delta.get("content", "")
        reasoning = delta.get("reasoning_content", "")
        if isinstance(content, str):
            text_parts.append(content)
        if isinstance(reasoning, str):
            reasoning_parts.append(reasoning)
        finish_reason = choice.get("finish_reason") or finish_reason
        combined_reasoning = "".join(reasoning_parts)
        result = WatchdogResult(_token_count(combined_reasoning), elapsed, _backtracking_count(combined_reasoning))
        if result.thinking_tokens > limits.thinking_tokens:
            raise WatchdogTrip("thinking_token_limit", result)
        if result.repeated_backtracking_words >= limits.repeated_backtracking_words:
            raise WatchdogTrip("repeated_backtracking_words", result)
    text = strip_think("".join(text_parts))
    if not text:
        raise RuntimeError(f"LLM endpoint returned no text: {selected.name}")
    return {"text": text, "model": selected.model, "finish_reason": finish_reason, "usage": usage}


class ThreeTierRouter:
    """Route verified engine candidates through direct, local, or controlled cloud tiers."""

    def __init__(
        self,
        router: LLMRouter,
        *,
        local_endpoint: str | None = None,
        cloud_endpoint: str | None = None,
        watchdog: WatchdogLimits | None = None,
    ) -> None:
        self.router = router
        self.local_endpoint = local_endpoint
        self.cloud_endpoint = cloud_endpoint
        self.watchdog = watchdog or WatchdogLimits()

    def effective_tier(self, tier: RoutingTier | str, coverage: str) -> RoutingTier:
        selected = RoutingTier(tier)
        if coverage not in {"exact", "partial_proxy", "opaque"}:
            raise ValueError("coverage must be exact, partial_proxy, or opaque")
        if selected == RoutingTier.TIER1 and coverage != "exact":
            return RoutingTier.TIER3
        return selected

    async def route(
        self,
        tier: RoutingTier | str,
        request: LLMRequest,
        verified_candidate: dict[str, Any],
        *,
        coverage: str = "exact",
        validator: Callable[[dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(verified_candidate, dict):
            raise TypeError("verified_candidate must be a dict")
        effective = self.effective_tier(tier, coverage)
        base = {"tier": effective.value, "llm_used": False, "fallback": False, "fallback_reason": None, **verified_candidate}
        if effective == RoutingTier.TIER0:
            return base
        if effective == RoutingTier.TIER2:
            return {**base, "fallback": True, "fallback_reason": "tier2_reserved"}
        endpoint = self.local_endpoint if effective == RoutingTier.TIER1 else self.cloud_endpoint
        if not endpoint:
            return {**base, "fallback": True, "fallback_reason": "endpoint_unconfigured"}
        bounded = LLMRequest(
            request.prompt,
            mode=request.mode,
            enable_thinking=effective == RoutingTier.TIER3 and request.enable_thinking,
            reasoning_budget=min(request.reasoning_budget, self.watchdog.thinking_tokens) if request.reasoning_budget else self.watchdog.thinking_tokens if effective == RoutingTier.TIER3 else 0,
            max_tokens=request.max_tokens,
            reasoning_effort=request.reasoning_effort,
            thinking_level=request.thinking_level,
            schema=request.schema,
            timeout=min(request.timeout, self.watchdog.wall_clock_seconds) if request.timeout else self.watchdog.wall_clock_seconds,
            stream=True,
            watchdog=self.watchdog,
        )
        try:
            response = await asyncio.wait_for(self.router.complete(bounded, endpoint), timeout=self.watchdog.wall_clock_seconds)
            candidate = dict(response)
            if validator is not None and not validator(candidate):
                raise WatchdogTrip("engine_validation_failed", WatchdogResult(0, 0.0, 0))
            return {**base, "text": response["text"], "llm_used": True, "model": response.get("model"), "usage": response.get("usage")}
        except asyncio.TimeoutError:
            return {**base, "fallback": True, "fallback_reason": "wall_clock_exceeded"}
        except WatchdogTrip as exc:
            return {**base, "fallback": True, "fallback_reason": exc.reason, "watchdog": asdict(exc.result)}
        except (RuntimeError, ValueError):
            return {**base, "fallback": True, "fallback_reason": "router_error"}


# Alias kept descriptive for callers that refer to the component as a tier router.
TierRouter = ThreeTierRouter


def _chat_completions_url(base_url: str) -> str:
    normalized = base_url.rstrip("/")
    if normalized.endswith("/chat/completions"):
        return normalized
    if normalized.endswith("/v1"):
        return normalized + "/chat/completions"
    return normalized + "/v1/chat/completions"


def _is_loopback_url(base_url: str) -> bool:
    return bool(re.match(r"^https?://(?:127\.0\.0\.1|localhost)(?::\d+)?(?:/|$)", base_url, re.I))


def strip_think(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    text = re.sub(r"<think>.*$", "", text, flags=re.S)
    text = re.sub(r"^Thinking Process:\s*", "", text, flags=re.S)
    return text.strip()


@dataclass(slots=True)
class DAGNode:
    name: str
    handler: Callable[[dict[str, Any]], Awaitable[Any]]
    depends_on: tuple[str, ...] = ()


class AsyncDAG:
    def __init__(self, nodes: list[DAGNode]) -> None:
        self.nodes = {node.name: node for node in nodes}

    async def run(self, initial: dict[str, Any] | None = None) -> dict[str, Any]:
        results: dict[str, Any] = {}
        pending = set(self.nodes)
        context = dict(initial or {})
        while pending:
            ready = [name for name in pending if all(dep in results for dep in self.nodes[name].depends_on)]
            if not ready:
                raise ValueError("DAG contains a cycle or missing dependency")
            values = await asyncio.gather(*(self.nodes[name].handler({**context, **results}) for name in ready))
            for name, value in zip(ready, values):
                results[name] = value
            pending.difference_update(ready)
        return results
