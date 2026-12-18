import asyncio

import pytest
from fastapi.testclient import TestClient

from app.llm import LLMEndpoint, LLMRequest, LLMRouter
from app.llm.router import strip_think


def test_endpoint_public_dict_hides_api_key_environment_name():
    endpoint = LLMEndpoint("local", "http://127.0.0.1:8080", "qwen-local", api_key_env="SECRET")
    assert "api_key_env" not in endpoint.public_dict()


def test_strip_think_removes_closed_and_unclosed_blocks():
    assert strip_think("<think>private</think>公开答案") == "公开答案"
    assert strip_think("<think>private") == ""
    assert strip_think("Thinking Process:\n\nprivate") == "private"


def test_router_omits_thinking_extensions_unless_supported(monkeypatch):
    captured: dict[str, object] = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "回答"}}]}

    class Client:
        def __init__(self, **kwargs):
            captured["client_options"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json, headers):
            captured["url"] = url
            captured["payload"] = json
            return Response()

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    router = LLMRouter()
    router.register(LLMEndpoint("llama", "http://127.0.0.1:8080/", "qwen-local"))
    result = asyncio.run(router.complete(LLMRequest("test", enable_thinking=True, reasoning_budget=256), "llama"))
    assert result["text"] == "回答"
    assert captured["url"] == "http://127.0.0.1:8080/v1/chat/completions"
    assert captured["payload"] == {"model": "qwen-local", "messages": [{"role": "user", "content": "test"}], "stream": False}
    assert captured["client_options"] == {"timeout": 30, "trust_env": False}


def test_router_rejects_short_thinking_before_loopback_request(monkeypatch):
    import httpx

    class Client:
        def __init__(self, **kwargs):
            raise AssertionError("thinking request must not reach the unsupported local server")

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    router = LLMRouter()
    router.register(LLMEndpoint("thinking", "http://127.0.0.1:8080", "qwen-local", supports_thinking=True))
    with pytest.raises(RuntimeError, match="short thinking is unavailable"):
        asyncio.run(router.complete(LLMRequest("test", enable_thinking=True, reasoning_budget=256), "thinking"))


def test_router_sends_explicit_thinking_disable_for_supported_endpoint(monkeypatch):
    captured: dict[str, object] = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "回答"}}]}

    class Client:
        def __init__(self, **kwargs):
            captured["client_options"] = kwargs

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
    router.register(LLMEndpoint("thinking", "https://cloud.example/v1", "qwen-cloud", supports_thinking=True))
    assert asyncio.run(router.complete(LLMRequest("test", enable_thinking=True, reasoning_budget=512), "thinking"))["text"] == "回答"
    assert captured["payload"]["chat_template_kwargs"] == {"enable_thinking": True}
    assert captured["payload"]["reasoning_budget"] == 512
    assert captured["client_options"] == {"timeout": 30}


def test_router_rejects_remote_endpoint_by_default_without_constructing_client(monkeypatch):
    import httpx

    class Client:
        def __init__(self, **kwargs):
            raise AssertionError("offline router must not construct a remote HTTP client")

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    router = LLMRouter()
    router.register(LLMEndpoint("remote", "https://example.test/v1", "remote-model"))
    with pytest.raises(RuntimeError, match="remote LLM endpoint is disabled"):
        asyncio.run(router.complete(LLMRequest("test"), "remote"))


def test_router_normalizes_openai_compatible_urls(monkeypatch):
    captured = []

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "回答"}}]}

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json, headers):
            captured.append(url)
            return Response()

    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    router = LLMRouter(allow_remote=True)
    for index, base_url in enumerate(("https://example.test/v1", "https://example.test", "https://example.test/v1/chat/completions")):
        name = f"endpoint-{index}"
        router.register(LLMEndpoint(name, base_url, "model"))
        asyncio.run(router.complete(LLMRequest("test"), name))
    assert captured == ["https://example.test/v1/chat/completions"] * 3


def test_endpoints_api_masks_saved_api_key(monkeypatch, tmp_path):
    from app import main

    monkeypatch.setattr(main, "DATABASE_PATH", tmp_path / "llm.db")
    with TestClient(main.app) as client:
        saved = client.post("/api/llm/endpoints", json={"name": "cloud-test", "base_url": "mock://cloud", "model": "mock", "api_key": "secret-key"})
        assert saved.status_code == 200
        item = next(item for item in client.get("/api/llm/endpoints").json()["endpoints"] if item["name"] == "cloud-test")
        assert item["has_api_key"] is True
        assert "secret-key" not in str(item)


def test_endpoint_registration_stops_when_dpapi_persistence_fails(monkeypatch, tmp_path):
    from app import main
    from app.knowledge.secrets import SecretEncryptionError

    monkeypatch.setattr(main, "DATABASE_PATH", tmp_path / "llm.db")
    monkeypatch.setattr(main, "router", LLMRouter())
    monkeypatch.setattr("app.knowledge.engine.encrypt_secret", lambda value: (_ for _ in ()).throw(SecretEncryptionError("DPAPI unavailable")))
    monkeypatch.setattr("app.knowledge.engine.sys.platform", "win32")
    with TestClient(main.app) as client:
        response = client.post("/api/llm/endpoints", json={"name": "cloud-failure", "base_url": "mock://cloud", "model": "mock", "api_key": "secret-key"})

    assert response.status_code == 503
    assert "cloud-failure" not in main.router.endpoints


def test_llm_endpoints_and_binding_survive_fastapi_restart(monkeypatch, tmp_path):
    from app import main

    database = tmp_path / "restart.db"
    monkeypatch.setattr(main, "DATABASE_PATH", database)
    with TestClient(main.app) as client:
        assert client.post("/api/llm/endpoints", json={"name": "cloud-persist", "base_url": "mock://cloud", "model": "mock"}).status_code == 200
        assert client.post("/api/llm/bindings", json={"cloud_endpoint": "cloud-persist"}).status_code == 200
    with TestClient(main.app) as client:
        data = client.get("/api/llm/endpoints").json()
        assert any(item["name"] == "cloud-persist" for item in data["endpoints"])
        assert data["bindings"]["cloud_endpoint"] == "cloud-persist"


def test_mode_two_uses_bound_cloud_when_llama_is_not_running(monkeypatch, tmp_path):
    from app import main

    database = tmp_path / "cloud-mode.db"
    monkeypatch.setattr(main, "DATABASE_PATH", database)
    with TestClient(main.app) as client:
        client.post("/api/llm/endpoints", json={"name": "cloud-mock", "base_url": "mock://cloud", "model": "mock"})
        client.post("/api/llm/bindings", json={"cloud_endpoint": "cloud-mock"})
        response = client.post("/api/llm/analysis/mode", json={"mode": 2, "state": {"turn": 2, "mana": 2}})
        assert response.status_code == 200
        assert response.json()["analysis"]

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "", "reasoning_content": "仅内部推理"}}]}

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json, headers):
            return Response()

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    router = LLMRouter()
    router.register(LLMEndpoint("plain", "http://localhost:8080", "qwen-local"))
    with pytest.raises(RuntimeError, match="reasoning without final content"):
        asyncio.run(router.complete(LLMRequest("test"), "plain"))
