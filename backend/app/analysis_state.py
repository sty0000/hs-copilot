"""Bind live analysis to one public state revision and one request."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from fastapi import HTTPException

from app.game import GameState, StreamingStateAdapter, can_act


@dataclass(frozen=True, slots=True)
class AnalysisTicket:
    state_revision: int | None
    analysis_request_id: str
    live: bool

    @classmethod
    def begin(cls, adapter: StreamingStateAdapter, state: dict[str, Any], request_id: str | None):
        if not isinstance(state, dict):
            raise ValueError("state must be an object")
        if request_id is None:
            request_id = uuid4().hex
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id):
            raise HTTPException(status_code=422, detail="Invalid analysis_request_id")
        live = "state_revision" in state
        if not live:
            # Even an empty compact snapshot needs a revision. Never infer its
            # missing stats or turn from the server's current match.
            if ({"live_tracker", "tracker_only", "log_status", "completed_steps", "analysis_request_id"} & state.keys()
                    or any(isinstance(state.get(zone), list) and any(isinstance(item, str) for item in state[zone])
                           for zone in ("hand", "board", "opponent_board"))):
                raise HTTPException(status_code=409, detail="缺少局面版本，请刷新快照")
            return cls(None, request_id, False)
        revision = adapter.sync_revision()
        if (type(state["state_revision"]) is not int or state["state_revision"] != revision
                or state.get("match_id", adapter.state.match_id) != adapter.state.match_id
                or adapter.parse_error or adapter.awaiting_player or adapter.tracker_only
                or adapter.log_health != "live" or adapter.action_player != "me" or not can_act(adapter.state)):
            raise HTTPException(status_code=409, detail="局面已变化，请刷新快照")
        ticket = cls(revision, request_id, True)
        # Object identity also distinguishes clients which reuse a request ID.
        adapter.active_analysis = ticket
        adapter.last_gated_summary = None
        return ticket

    def require_routes(self, routes: list) -> None:
        if not routes:
            raise HTTPException(status_code=409 if self.live else 422, detail="当前局面没有可执行路线")

    def live_copy(self, adapter: StreamingStateAdapter) -> GameState:
        # The compact UI snapshot lacks stats and may have been edited by a caller.
        state = adapter.state.copy()
        if adapter.counters.secrets:
            state.secrets = ["unknown"] * len(adapter.counters.secrets)
        return adapter.live_evidence.project(adapter, state)

    def finish(self, adapter: StreamingStateAdapter) -> dict[str, Any]:
        if self.live and (adapter.sync_revision() != self.state_revision or adapter.active_analysis is not self):
            raise HTTPException(status_code=409, detail="分析已失效")
        return {"state_revision": self.state_revision if self.live else None,
                "analysis_request_id": self.analysis_request_id}
