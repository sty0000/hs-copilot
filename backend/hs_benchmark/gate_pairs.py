"""Capture and replay paired Gate3 prompts without connecting to a model."""

import asyncio
import re
from dataclasses import dataclass

from app.llm.gating import gate_and_rerank
from app.llm.prompt import public_scene


@dataclass(frozen=True)
class Replies:
    model: str
    responses: dict[tuple[str, str], dict]


def parse_replies(data) -> Replies:
    """Validate the envelope. Gate3 validates raw output against live candidates."""
    if not isinstance(data, dict) or set(data) != {"model", "responses"}:
        raise ValueError("expected model and responses")
    model, rows = data["model"], data["responses"]
    if not isinstance(model, str) or not model.strip():
        raise ValueError("expected a non-empty model name")
    if re.search(r"\b(mock|fake|stub|simulated|synthetic)\b", model, re.I):
        raise ValueError("simulated model replies are ineligible")
    if not isinstance(rows, list) or not rows:
        raise ValueError("expected a non-empty responses list")

    responses = {}
    for row in rows:
        if (not isinstance(row, dict)
                or set(row) != {"case_id", "arm", "prompt", "text", "status_code", "finish_reason"}
                or not all(isinstance(row[k], str) and row[k].strip() for k in ("case_id", "arm", "prompt"))
                or not isinstance(row["text"], str) or type(row["status_code"]) is not int
                or (row["finish_reason"] is not None and not isinstance(row["finish_reason"], str))
                or row["arm"] not in ("plain", "text")):
            raise ValueError("invalid Gate3 response record")
        key = row["case_id"], row["arm"]
        if key in responses:
            raise ValueError(f"duplicate Gate3 response for {key}")
        responses[key] = row.copy()
    for case_id, _ in responses:
        if (case_id, "plain") not in responses or (case_id, "text") not in responses:
            raise ValueError(f"missing Gate3 arm for {case_id}")
    return Replies(model.strip(), responses)


class _ReplayRouter:
    def __init__(self, reply):
        self.reply = reply
        self.prompt = None

    async def complete(self, request, endpoint):
        self.prompt = request.prompt
        if self.reply is None or self.reply["prompt"] != self.prompt:
            return None
        return {k: self.reply[k] for k in ("text", "status_code", "finish_reason")}


def gate_pair(case_id, state, routes, risks, texts, replies: Replies | None) -> dict:
    if set(risks) != set(range(len(routes))):
        raise ValueError("expected one CVaR anchor per candidate")
    scene = public_scene(state)

    async def run(arm, card_texts):
        reply = replies.responses.get((case_id, arm)) if replies else None
        router = _ReplayRouter(reply)
        result = await gate_and_rerank(
            state, routes, router, "offline", risk_by_line=risks,
            unknown_card_texts=card_texts, scene_summary=scene,
        )
        # Gate3 catches router exceptions, so report mismatches outside the router.
        if reply and reply["prompt"] != router.prompt:
            raise ValueError(f"prompt mismatch for {case_id} {arm}")
        status = result["fallback_reason"] or result["gate"]
        if router.prompt is not None and reply is None:
            status = "missing_reply"
        valid = reply and result["gate"] == "gate3" and result["llm_used"]
        if valid and reply["finish_reason"] != "stop":
            valid, status = False, "unfinished"
        return {
            "prompt": router.prompt,
            "choice": result["chosen_line_id"] if valid else None,
            "status": status,
        }

    async def pair():
        return {"plain": await run("plain", {}), "text": await run("text", texts)}

    return asyncio.run(pair())
