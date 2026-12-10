import asyncio
import json
import os
from urllib.parse import urlsplit

import httpx
import pytest


pytestmark = pytest.mark.integration


def _integration_settings() -> tuple[str, str]:
    if os.environ.get("LLAMA_SERVER_E2E") != "1":
        pytest.skip("set LLAMA_SERVER_E2E=1 to run local llama-server integration")
    base_url = os.environ.get("LLAMA_SERVER_BASE_URL")
    model = os.environ.get("LLAMA_SERVER_MODEL")
    parsed = urlsplit(base_url or "")
    if not model or parsed.scheme != "http" or parsed.hostname != "127.0.0.1":
        pytest.skip("set HTTP loopback LLAMA_SERVER_BASE_URL and LLAMA_SERVER_MODEL")
    return base_url.rstrip("/"), model


def _completion_payload(model: str, *, thinking: bool, stream: bool = False) -> dict[str, object]:
    return {
        "model": model,
        "messages": [{"role": "user", "content": "只回复：OK"}],
        "max_tokens": 512 if thinking else 96,
        "stream": stream,
        "chat_template_kwargs": {"enable_thinking": thinking},
        **({"reasoning_budget": 32} if thinking else {}),
    }


def _assert_completion(data: object, *, expect_reasoning: bool) -> dict[str, object]:
    assert isinstance(data, dict)
    choices = data.get("choices")
    assert isinstance(choices, list) and len(choices) == 1
    choice = choices[0]
    assert isinstance(choice, dict)
    assert choice.get("finish_reason") == "stop"
    message = choice.get("message")
    assert isinstance(message, dict)
    content = message.get("content")
    assert isinstance(content, str) and content.strip()
    reasoning = message.get("reasoning_content")
    if expect_reasoning:
        assert isinstance(reasoning, str) and reasoning.strip()
    else:
        assert reasoning in (None, "")
    return message


def test_integration_settings_reject_non_loopback_urls(monkeypatch):
    monkeypatch.setenv("LLAMA_SERVER_E2E", "1")
    monkeypatch.setenv("LLAMA_SERVER_MODEL", "qwen-local")
    for base_url in ("http://127.0.0.1.evil.example", "https://127.0.0.1:8080", "http://example.test"):
        monkeypatch.setenv("LLAMA_SERVER_BASE_URL", base_url)
        with pytest.raises(pytest.skip.Exception):
            _integration_settings()


@pytest.mark.asyncio
async def test_local_llama_server_non_streaming_thinking_modes_and_timeout_recovery():
    base_url, model = _integration_settings()
    async with httpx.AsyncClient(timeout=180, trust_env=False) as client:
        disabled = await client.post(
            base_url + "/v1/chat/completions",
            json=_completion_payload(model, thinking=False),
        )
        disabled.raise_for_status()
        _assert_completion(disabled.json(), expect_reasoning=False)

        enabled = await client.post(
            base_url + "/v1/chat/completions",
            json=_completion_payload(model, thinking=True),
        )
        enabled.raise_for_status()
        _assert_completion(enabled.json(), expect_reasoning=True)

        with pytest.raises(httpx.TimeoutException):
            async with httpx.AsyncClient(timeout=0.001, trust_env=False) as timeout_client:
                await timeout_client.post(
                    base_url + "/v1/chat/completions",
                    json=_completion_payload(model, thinking=False),
                )

        recovered = await client.post(
            base_url + "/v1/chat/completions",
            json=_completion_payload(model, thinking=False),
        )
        recovered.raise_for_status()
        _assert_completion(recovered.json(), expect_reasoning=False)


@pytest.mark.asyncio
async def test_local_llama_server_streaming_completion():
    base_url, model = _integration_settings()
    chunks: list[dict[str, object]] = []
    async with httpx.AsyncClient(timeout=180, trust_env=False) as client:
        async with client.stream(
            "POST",
            base_url + "/v1/chat/completions",
            json=_completion_payload(model, thinking=False, stream=True),
        ) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if line.startswith("data: ") and line != "data: [DONE]":
                    chunks.append(json.loads(line[6:]))

    content_parts: list[str] = []
    for chunk in chunks:
        choices = chunk.get("choices")
        assert isinstance(choices, list) and choices
        delta = choices[0].get("delta")
        assert isinstance(delta, dict)
        part = delta.get("content")
        if part is not None:
            assert isinstance(part, str)
            content_parts.append(part)
    content = "".join(content_parts)
    assert content.strip()
    final_choice = chunks[-1].get("choices", [{}])[0]
    assert final_choice.get("finish_reason") == "stop"


def test_completion_schema_rejects_empty_or_malformed_responses():
    invalid_responses = (
        {"choices": []},
        {"choices": [{"finish_reason": "stop", "message": {"content": None}}]},
        {"choices": [{"finish_reason": "length", "message": {"content": "OK"}}]},
    )
    for response in invalid_responses:
        with pytest.raises(AssertionError):
            _assert_completion(response, expect_reasoning=False)


@pytest.mark.asyncio
async def test_http_error_and_timeout_are_not_accepted_as_completions():
    async def failing_request(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(503, request=request, json={"error": {"message": "offline"}})

    transport = httpx.MockTransport(failing_request)
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        failed = await client.post("http://127.0.0.1:8080/v1/chat/completions", json={"model": "qwen-local"})
        with pytest.raises(httpx.HTTPStatusError):
            failed.raise_for_status()
        with pytest.raises(httpx.ReadTimeout):
            await client.post("http://127.0.0.1:8080/timeout", json={"model": "qwen-local"})
