from __future__ import annotations

import asyncio

import pytest

from app.llm.async_summaries import AsyncSummaryQueue, mulligan_summary_request, post_game_summary_request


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
