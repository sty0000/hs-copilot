from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.game import StreamingStateAdapter
from app.llm import LLMRouter
from app.knowledge import KnowledgeStore
from app.llm.async_summaries import AsyncSummaryQueue, mulligan_summary_request, post_game_summary_request
from app.logs import LogModeAdapter
from app.routes_phase3a import add_phase3a_routes


async def immediate_worker(prompt: str) -> str:
    return f"summary: {prompt}"


def test_mulligan_and_post_game_requests_are_bounded_aggregate_prompts():
    mulligan = mulligan_summary_request(profession="Mage", hand_size=3, notes="x" * 500)
    post_game = post_game_summary_request(result="win", turns=8, notes="y" * 500)
    assert "hand_size=3" in mulligan and len(mulligan) < 320
    assert "result=win" in post_game and len(post_game) < 320
    with pytest.raises(ValueError):
        mulligan_summary_request(profession="", hand_size=3)
    with pytest.raises(ValueError):
        post_game_summary_request(result="win", turns=-1)


def test_queue_returns_ready_summary_and_deduplicates_request_id():
    async def run():
        queue = AsyncSummaryQueue(immediate_worker)
        first = queue.submit("mulligan-1", "keep low curve")
        second = queue.submit("mulligan-1", "ignored duplicate")
        assert first is second
        await first
        return await queue.status("mulligan-1"), await queue.status("missing")

    ready, missing = asyncio.run(run())
    assert ready["status"] == "ready" and "low curve" in ready["summary"]
    assert missing == {"status": "missing", "summary": None}


def test_queue_exposes_pending_timeout_empty_and_unavailable_boundaries():
    async def slow(_prompt: str) -> str:
        await asyncio.sleep(0.02)
        return "late"

    async def empty(_prompt: str) -> str:
        return "  "

    async def broken(_prompt: str) -> str:
        raise RuntimeError("offline")

    async def run():
        pending_queue = AsyncSummaryQueue(slow, timeout=1.0)
        task = pending_queue.submit("pending", "p")
        pending = await pending_queue.status("pending")
        await task
        timeout_queue = AsyncSummaryQueue(slow, timeout=0.001)
        timeout = await timeout_queue.submit("timeout", "p")
        empty_queue = AsyncSummaryQueue(empty)
        empty_status = await empty_queue.submit("empty", "p")
        broken_queue = AsyncSummaryQueue(broken)
        unavailable = await broken_queue.submit("broken", "p")
        return pending, timeout, empty_status, unavailable

    pending, timeout, empty, unavailable = asyncio.run(run())
    assert pending == {"status": "pending", "summary": None}
    assert timeout == {"status": "timeout", "summary": None}
    assert empty == {"status": "empty", "summary": None}
    assert unavailable == {"status": "unavailable", "summary": None}


def test_queue_evicts_only_completed_tasks_and_rejects_when_full_of_pending():
    async def slow(prompt: str) -> str:
        await asyncio.sleep(0.01)
        return prompt

    async def run():
        queue = AsyncSummaryQueue(slow, timeout=1.0, max_tasks=2)
        first = queue.submit("first", "one")
        second = queue.submit("second", "two")
        with pytest.raises(RuntimeError, match="full with pending"):
            queue.submit("third", "three")
        assert queue.get_status("first")["status"] == "pending"
        await asyncio.gather(first, second)
        third = queue.submit("third", "three")
        assert queue.get_status("first")["status"] == "missing"
        assert queue.get_status("second")["status"] == "ready"
        assert len(queue._tasks) == 2
        return third

    asyncio.run(run())


def test_queue_concurrent_submissions_respect_capacity_without_losing_pending_tasks():
    async def slow(prompt: str) -> str:
        await asyncio.sleep(0.01)
        return prompt

    async def submit(queue: AsyncSummaryQueue, index: int):
        return queue.submit(str(index), str(index))

    async def run():
        queue = AsyncSummaryQueue(slow, timeout=1.0, max_tasks=3)
        results = await asyncio.gather(*(submit(queue, index) for index in range(8)), return_exceptions=True)
        accepted = [task for task in results if isinstance(task, asyncio.Task)]
        errors = [result for result in results if isinstance(result, BaseException)]
        assert len(accepted) == 3
        assert len(errors) == 5 and all(isinstance(error, RuntimeError) for error in errors)
        assert all(queue.get_status(str(index))["status"] == "pending" for index in range(3))
        await asyncio.gather(*accepted)
        return queue

    queue = asyncio.run(run())
    assert len(queue._tasks) == 3


def test_async_summary_api_returns_pending_and_never_enters_gated_path():
    worker_calls = []

    async def slow_worker(prompt: str) -> str:
        worker_calls.append(prompt)
        await asyncio.sleep(0.05)
        return "completed later"

    app = FastAPI()
    summaries = AsyncSummaryQueue(slow_worker)
    store = KnowledgeStore()
    router = LLMRouter()
    add_phase3a_routes(
        app,
        get_store=lambda: store,
        adapter=StreamingStateAdapter(),
        mode_adapter=LogModeAdapter(),
        router=router,
        summary_queue=summaries,
    )
    with TestClient(app) as client:
        submitted = client.post(
            "/api/summaries/mulligan/demo",
            json={"profession": "Mage", "hand_size": 3, "notes": "safe aggregate"},
        )
        assert submitted.status_code == 200
        assert submitted.json() == {"request_id": "demo", "status": "pending", "summary": None}
        assert client.get("/api/summaries/demo").json()["status"] == "pending"

        response = client.post(
            "/api/llm/analysis/gated",
            json={"state": {"mana": 0, "opponent_health": 30}, "endpoint": "local-mock"},
        )
        assert response.status_code == 200
        assert response.json()["gate"] == "gate2"
        assert len(worker_calls) == 1


def test_async_summary_api_uses_aggregate_prompts_and_reports_ready():
    prompts = []

    async def worker(prompt: str) -> str:
        prompts.append(prompt)
        return "ready summary"

    app = FastAPI()
    summaries = AsyncSummaryQueue(worker)
    add_phase3a_routes(
        app,
        get_store=lambda: None,
        adapter=StreamingStateAdapter(),
        mode_adapter=LogModeAdapter(),
        router=LLMRouter(),
        summary_queue=summaries,
    )
    with TestClient(app) as client:
        submitted = client.post(
            "/api/matches/m1/summary",
            json={"result": "win", "turns": 8, "notes": "z" * 500},
        )
        assert submitted.status_code == 200
        assert submitted.json()["request_id"] == "post-game:m1"
        for _ in range(10):
            status = client.get("/api/summaries/post-game:m1").json()
            if status["status"] == "ready":
                break
            asyncio.run(asyncio.sleep(0.001))
        assert status == {"request_id": "post-game:m1", "status": "ready", "summary": "ready summary"}
    assert len(prompts) == 1
    assert len(prompts[0]) < 320
    assert "card_id" not in prompts[0].lower()
