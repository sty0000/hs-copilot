from __future__ import annotations

import asyncio
import json
from typing import Any

from app.game import GameState, StreamingStateAdapter, anti_lethal, monte_carlo_outs, plan_routes
from app.knowledge import KnowledgeStore
from .prompt import ROUTE_METRIC_FIELDS
from .router import AsyncDAG, DAGNode, LLMRequest, LLMRouter


class ContextAssembler:
    """按固定顺序拼装局面、后端硬数值、卡组、历史与知识。"""

    def __init__(self, store: KnowledgeStore | None = None) -> None:
        self.store = store

    def assemble(self, state: GameState, *, deck_ids: list[str] | None = None, notes: str = "", strategy: str = "节奏") -> dict[str, Any]:
        routes = plan_routes(state, strategy)
        numeric = {
            "routes": [{"label": route.display_label(), "score": round(route.score, 3),
                        "lethal_probability": 0.0, **route.metrics(),
                        "actions": [action.description for action in route.actions],
                        "action_details": [action.public_dict() for action in route.actions]} for route in routes],
            "anti_lethal": anti_lethal(state),
            "outs_probability": round(monte_carlo_outs(state, 500), 4),
        }
        card_ids = sorted(set(card.card_id for card in state.hand + state.board + state.opponent_board))
        store = self.store
        return {
            "state": _serialize_state(state),
            "numeric_results": numeric,
            "deck": {"card_ids": list(deck_ids or []), "ranked_deck_id": state.ranked_deck_id},
            "history": store.match_history(limit=10) if store else [],
            "cards": _card_descriptions(store, card_ids) if store else [],
            "overrides": store.active_overrides(card_ids, notes) if store else [],
        }

    @staticmethod
    def prompt(context: dict[str, Any]) -> str:
        fields = ("label", "score", "actions", *ROUTE_METRIC_FIELDS)
        routes = [
            {key: route[key] for key in fields if key in route}
            for route in context["numeric_results"]["routes"]
        ]
        view = {**context, "numeric_results": {"routes": routes}}
        return (
            "引用后端 numeric_results 原值，仅补充策略解释。模拟伤害是敌方血甲净减，estimate 为估计，"
            "空值表示未知。评分和下回合风险是启发式指标，禁止换算为概率、声称斩杀已验真或将未验证覆写当作已证实机制。\n"
            + json.dumps(view, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        )


def _card_descriptions(store: KnowledgeStore, card_ids: list[str]) -> list[dict[str, Any]]:
    if not card_ids:
        return []
    placeholders = ",".join("?" for _ in card_ids)
    rows = store.connection.execute(f"SELECT card_id, name, text, cost, patch FROM cards WHERE card_id IN ({placeholders}) ORDER BY card_id", card_ids).fetchall()
    return [dict(row) for row in rows]


def _serialize_state(state: GameState) -> dict[str, Any]:
    def cards(items):
        return [{"card_id": card.card_id, "name": card.name, "cost": card.cost, "attack": card.attack, "health": card.health, "tags": sorted(card.tags), "effects": sorted(card.effects)} for card in items]
    return {"turn": state.turn, "mana": state.mana, "hero_health": state.hero_health, "opponent_health": state.opponent_health, "hand": cards(state.hand), "board": cards(state.board), "opponent_board": cards(state.opponent_board), "deck_size": state.deck_size, "opponent_deck_size": state.opponent_deck_size, "game_mode": state.game_mode, "ranked_deck_id": state.ranked_deck_id, "played_cards": list(state.played_cards)}


async def analyze_with_dag(mode: int, context: dict[str, Any], router: LLMRouter, *, local_endpoint: str | None = "llama-local", cloud_endpoint: str = "", timeout: float = 15.0) -> dict[str, Any]:
    if mode == 0:
        return {"mode": mode, "analysis": "", "sources": ["non_llm"], "context": context}
    prompt = ContextAssembler.prompt(context)
    local_name = local_endpoint if local_endpoint in router.endpoints and router.endpoints[local_endpoint].enabled else None
    cloud_name = cloud_endpoint if cloud_endpoint in router.endpoints and router.endpoints[cloud_endpoint].enabled else None
    if local_name is None and cloud_name is not None:
        local_name = cloud_name
    if mode == 1:
        if local_name is None:
            return {"mode": mode, "analysis": "", "sources": ["non_llm", "local_unavailable"], "context": context}
        try:
            response = await router.complete(LLMRequest(prompt, enable_thinking=False, max_tokens=256, timeout=timeout), local_name)
            return {"mode": mode, "analysis": response["text"], "sources": ["non_llm", local_name], "context": context}
        except (RuntimeError, ValueError, TimeoutError):
            return {"mode": mode, "analysis": "", "sources": ["non_llm", "local_unavailable"], "context": context}
    if mode == 2:
        try:
            local = await router.complete(LLMRequest(prompt, enable_thinking=False, max_tokens=256, timeout=timeout), local_name) if local_name else {"text": ""}
        except (RuntimeError, ValueError, TimeoutError):
            local = {"text": ""}
        try:
            if not cloud_name:
                raise RuntimeError("cloud endpoint not configured")
            cloud = await asyncio.wait_for(router.complete(LLMRequest(prompt, enable_thinking=True, reasoning_budget=512, max_tokens=256, timeout=timeout), cloud_name), timeout=timeout)
            return {"mode": mode, "analysis": cloud["text"], "local": local["text"], "degraded": False, "sources": ["non_llm", local_name, cloud_name], "context": context}
        except (RuntimeError, ValueError, TimeoutError, asyncio.TimeoutError):
            return {"mode": mode, "analysis": local["text"], "degraded": True, "sources": ["non_llm", local_name] if local_name else ["non_llm", "algorithm_only"], "context": context}
    if mode == 3:
        if local_name is None:
            return {"mode": mode, "analysis": "", "degraded": True, "sources": ["non_llm", "algorithm_only"], "context": context}
        async def tempo(ctx):
            return await router.complete(LLMRequest(prompt + "\n评估节奏施压路线。", enable_thinking=False, max_tokens=256, timeout=timeout), local_name)
        async def defense(ctx):
            return await router.complete(LLMRequest(prompt + "\n评估防守及防斩杀路线。", enable_thinking=False, max_tokens=256, timeout=timeout), local_name)
        async def judge(ctx):
            return {"recommended": "行动顺序与数值以引擎路线卡为准。", "tempo": ctx["tempo"]["text"], "defense": ctx["defense"]["text"]}
        try:
            results = await AsyncDAG([DAGNode("tempo", tempo), DAGNode("defense", defense), DAGNode("judge", judge, ("tempo", "defense"))]).run()
            return {"mode": mode, "analysis": results["judge"], "sources": ["non_llm", "tempo", "defense", "judge"], "context": context}
        except (RuntimeError, ValueError, TimeoutError):
            return {"mode": mode, "analysis": "", "sources": ["non_llm", "degraded"], "context": context}
    raise ValueError("mode must be in 0..3")


async def review_game_over(store: KnowledgeStore, state: GameState, expected_win_probability: float, actual_result: str) -> dict[str, Any]:
    expected_win_probability = min(1.0, max(0.0, float(expected_win_probability)))
    won = actual_result.lower() in {"win", "won", "victory"}
    deviation = abs((1.0 if won else 0.0) - expected_win_probability)
    note = f"对局 {state.match_id or 'unknown'} 结果={actual_result}，模拟预期胜率={expected_win_probability:.3f}，偏离={deviation:.3f}。"
    store.add_match(state.match_id or f"review-{state.turn}-{len(state.played_cards)}", deck_id=state.ranked_deck_id or "", result=actual_result, notes=note)
    store.add_note("赛后复盘", note)
    suspected = None
    if deviation >= 0.75:
        played = state.played_cards[-2:]
        suspected = store.add_override(title="疑似新 Bug 待审", text=f"[待审] {note}", card_ids=played, keywords=played, status="review", patch="current", source="post_game_deviation")
    return {"deviation": round(deviation, 3), "note": note, "suspected_bug_id": suspected}


async def review_after_game_over(store: KnowledgeStore, adapter: StreamingStateAdapter, expected_win_probability: float, result: str) -> dict[str, Any] | None:
    if not adapter.state.game_over:
        return None
    return await review_game_over(store, adapter.state, expected_win_probability, result)


def schedule_game_over_review(store: KnowledgeStore, adapter: StreamingStateAdapter, expected_win_probability: float, result: str) -> asyncio.Task | None:
    if not adapter.state.game_over:
        return None
    match_id = adapter.state.match_id or f"review-{adapter.state.turn}-{len(adapter.state.played_cards)}"
    if getattr(adapter, "_last_reviewed_match", None) == match_id:
        return getattr(adapter, "_game_over_task", None)
    task = asyncio.create_task(review_game_over(store, adapter.state.copy(), expected_win_probability, result))
    adapter._last_reviewed_match = match_id
    adapter._game_over_task = task
    return task
