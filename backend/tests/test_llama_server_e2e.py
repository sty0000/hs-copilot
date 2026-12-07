import os

import pytest


pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_local_llama_server_chat_completion():
    if os.environ.get("LLAMA_SERVER_E2E") != "1":
        pytest.skip("set LLAMA_SERVER_E2E=1 to run local llama-server integration")
    base_url = os.environ.get("LLAMA_SERVER_BASE_URL")
    model = os.environ.get("LLAMA_SERVER_MODEL")
    if not base_url or not model or not base_url.startswith("http://127.0.0.1"):
        pytest.skip("set loopback LLAMA_SERVER_BASE_URL and LLAMA_SERVER_MODEL")

    import httpx

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "只回复：OK"}],
        "max_tokens": 16,
        "stream": False,
    }
    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.post(base_url.rstrip("/") + "/v1/chat/completions", json=payload)
    response.raise_for_status()
    assert response.json().get("choices", [{}])[0].get("message", {}).get("content", "").strip()
