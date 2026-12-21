from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Mapping


SummaryWorker = Callable[[str], Awaitable[str]]


@dataclass(slots=True)
class AsyncSummaryQueue:
    """Non-realtime long-text summaries isolated from the turn-decision path."""

    worker: SummaryWorker
    timeout: float = 15.0
    max_tasks: int = 100
    _tasks: dict[str, asyncio.Task[dict[str, Any]]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.timeout <= 0:
            raise ValueError("timeout must be positive")
        if (
            isinstance(self.max_tasks, bool)
            or not isinstance(self.max_tasks, int)
            or self.max_tasks < 1
        ):
            raise ValueError("max_tasks must be a positive integer")

    def _evict_completed_tasks(self) -> None:
        while len(self._tasks) >= self.max_tasks:
            completed_id = next(
                (key for key, task in self._tasks.items() if task.done()), None
            )
            if completed_id is None:
                raise RuntimeError("summary queue is full with pending tasks")
            del self._tasks[completed_id]

    def submit(self, request_id: str, prompt: str) -> asyncio.Task[dict[str, Any]]:
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("request_id must be a non-empty string")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt must be a non-empty string")
        existing = self._tasks.get(request_id)
        if existing is not None:
            return existing
        self._evict_completed_tasks()
        task = asyncio.create_task(self._run(prompt))
        self._tasks[request_id] = task
        return task

    def get_status(self, request_id: str) -> dict[str, Any]:
        """Return current status without awaiting or starting summary work."""
        task = self._tasks.get(request_id)
        if task is None:
            return {"status": "missing", "summary": None}
        if not task.done():
            return {"status": "pending", "summary": None}
        return task.result()

    async def status(self, request_id: str) -> dict[str, Any]:
        return self.get_status(request_id)

    async def _run(self, prompt: str) -> dict[str, Any]:
        try:
            summary = await asyncio.wait_for(self.worker(prompt), timeout=self.timeout)
        except asyncio.TimeoutError:
            return {"status": "timeout", "summary": None}
        except Exception:
            return {"status": "unavailable", "summary": None}
        if not isinstance(summary, str) or not summary.strip():
            return {"status": "empty", "summary": None}
        return {"status": "ready", "summary": summary.strip()}


def mulligan_summary_request(*, profession: str, hand_size: int, notes: str = "") -> str:
    """Build a bounded non-realtime Mulligan prompt without card IDs or hidden zones."""
    if not isinstance(profession, str) or not profession.strip():
        raise ValueError("profession must be a non-empty string")
    if isinstance(hand_size, bool) or not isinstance(hand_size, int) or hand_size < 0:
        raise ValueError("hand_size must be a non-negative integer")
    return f"Mulligan summary for {profession.strip()}: hand_size={hand_size}; notes={notes.strip()[:240]}"


def post_game_summary_request(*, result: str, turns: int, notes: str = "") -> str:
    """Build a bounded non-realtime post-game prompt from aggregate match facts."""
    if not isinstance(result, str) or not result.strip():
        raise ValueError("result must be a non-empty string")
    if isinstance(turns, bool) or not isinstance(turns, int) or turns < 0:
        raise ValueError("turns must be a non-negative integer")
    return f"Post-game summary: result={result.strip()}; turns={turns}; notes={notes.strip()[:240]}"
