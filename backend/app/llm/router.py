from __future__ import annotations

import asyncio
import os
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Awaitable, Callable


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


@dataclass(slots=True)
class LLMRequest:
    prompt: str
    mode: str = "offline"
    enable_thinking: bool = False
    reasoning_budget: int = 0
    max_tokens: int | None = None
    reasoning_effort: str | None = None
    schema: dict[str, Any] | None = None
    timeout: float | None = None


class LLMRouter:
    def __init__(self) -> None:
        self.endpoints: dict[str, LLMEndpoint] = {"local-mock": LLMEndpoint("local-mock")}
        self.active = "local-mock"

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
        selected = self.endpoints.get(endpoint or self.active)
        if selected is None:
            raise ValueError(f"unknown endpoint: {endpoint or self.active}")
        if not selected.enabled:
            raise ValueError(f"endpoint disabled: {selected.name}")
        if request.timeout is not None and request.timeout <= 0:
            raise ValueError("LLM request timeout must be positive")
        if selected.base_url.startswith("mock://"):
            return {
                "text": "离线 Mock：已完成候选路线排序。",
                "model": selected.model,
                "thinking": request.enable_thinking,
                "reasoning_budget": request.reasoning_budget,
            }

        import httpx

        payload: dict[str, Any] = {
            "model": selected.model,
            "messages": [{"role": "user", "content": request.prompt}],
            "stream": False,
        }
        if request.max_tokens is not None:
            payload["max_tokens"] = request.max_tokens
        if selected.supports_thinking:
            payload["chat_template_kwargs"] = {"enable_thinking": request.enable_thinking}
            if not request.enable_thinking and "deepseek" in selected.model.lower():
                payload["thinking"] = {"type": "disabled"}
            if request.enable_thinking and _is_loopback_url(selected.base_url):
                raise RuntimeError(f"short thinking is unavailable for local llama-server: {selected.name}")
            if request.enable_thinking:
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
        if not text.strip():
            if reasoning.strip():
                raise RuntimeError(f"LLM endpoint returned reasoning without final content: {selected.name}")
            raise RuntimeError(f"LLM endpoint returned no text: {selected.name}")
        cleaned = strip_think(text)
        if not cleaned:
            raise RuntimeError(f"LLM endpoint returned only hidden reasoning: {selected.name}")
        return {
            "text": cleaned,
            "raw": data,
            "model": selected.model,
            "finish_reason": choice.get("finish_reason"),
            "usage": data.get("usage"),
        }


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
