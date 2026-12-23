from __future__ import annotations

import asyncio
import os
import shutil
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from app.analysis_state import AnalysisTicket
from app.game import Card, GameState, StreamingStateAdapter, anti_lethal, card_from_payload, monte_carlo_outs, plan_routes
from app.knowledge import DATABASE_PATH, KnowledgeStore, ensure_data_dir, get_database_path
from app.knowledge.secrets import SecretEncryptionError
from app.knowledge.paths import TEMPLATE_DATABASE_PATH
from app.llm import AsyncDAG, DAGNode, LLMEndpoint, LLMRequest, LLMRouter, schedule_game_over_review
from app.llm.llama_manager import LlamaServerManager
from app.logs import HearthstoneLogWatcher, LogModeAdapter
from app.logs.live import LiveLogs
from app.routes_phase3a import add_phase3a_routes, coach_guard, state_snapshot
from app.training import qlora_config


store: KnowledgeStore | None = None
router = LLMRouter()
adapter = StreamingStateAdapter()
mode_adapter = LogModeAdapter()
llama_manager = LlamaServerManager()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global store
    database_path = get_database_path() if os.environ.get("HS_COPILOT_DATA_DIR") else DATABASE_PATH
    ensure_data_dir(database_path.parent)
    if database_path != TEMPLATE_DATABASE_PATH and not database_path.exists() and TEMPLATE_DATABASE_PATH.exists():
        shutil.copy2(TEMPLATE_DATABASE_PATH, database_path)
    store = KnowledgeStore(database_path)
    store.seed_defaults()
    for endpoint_data in store.load_llm_endpoints():
        router.register(LLMEndpoint(endpoint_data["name"], endpoint_data["base_url"], endpoint_data["model"], bool(endpoint_data["enabled"]), endpoint_data["api_key_env"], bool(endpoint_data["supports_thinking"]), endpoint_data["api_key"]))
    bindings = store.llm_bindings()
    if bindings.get("local_endpoint") in router.endpoints:
        router.active = bindings["local_endpoint"]
    adapter.reset()
    adapter.tracker_only = False
    router.inference_enabled = True
    mode_adapter.reset()
    app.state.logs = LiveLogs(HearthstoneLogWatcher(), adapter, mode_adapter, store.resolve_deck_ids)
    consumer = asyncio.create_task(app.state.logs.run(), name="hearthstone-log-consumer")
    try:
        yield
    finally:
        consumer.cancel()
        with suppress(asyncio.CancelledError):
            await consumer
        await llama_manager.stop()
        if store is not None:
            store.connection.close()
            store = None


app = FastAPI(title="hs-copilot", version="0.1.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:5173", "http://localhost:5173", "null"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"])


def _require_store() -> KnowledgeStore:
    if store is None:
        raise HTTPException(status_code=503, detail="knowledge store is not initialized")
    return store


add_phase3a_routes(app, get_store=_require_store, adapter=adapter, mode_adapter=mode_adapter, router=router)


coach = coach_guard(adapter)


class AnalyzeRequest(BaseModel):
    analysis_request_id: str | None = None
    state: dict[str, Any] = Field(default_factory=dict)
    strategy: str = "节奏"
    mode: int = 0


class EndpointRequest(BaseModel):
    name: str
    base_url: str = "mock://local"
    model: str = "Qwen3.5-9B-Q4_K_M"
    api_key_env: str | None = None
    api_key: str | None = None
    supports_thinking: bool = False
    enabled: bool = True


class LogEventRequest(BaseModel):
    event: dict[str, Any] | str


def state_from_payload(payload: dict[str, Any]) -> GameState:
    def cards(items: list[dict[str, Any]]) -> list[Any]:
        return [card_from_payload(item) for item in items]
    return GameState(turn=int(payload.get("turn", 1)), mana=int(payload.get("mana", 1)), hero_health=int(payload.get("hero_health", 30)), opponent_health=int(payload.get("opponent_health", 30)), hand=cards(payload.get("hand", [])), board=cards(payload.get("board", [])), opponent_board=cards(payload.get("opponent_board", [])), deck_size=int(payload.get("deck_size", 30)), opponent_deck_size=int(payload.get("opponent_deck_size", 30)))


@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "offline": True, "endpoint": router.active}


@app.get("/api/state")
async def current_state() -> dict[str, Any]:
    snapshot = state_snapshot(adapter, mode_adapter)
    snapshot["log_status"] = app.state.logs.status()
    tracker = snapshot["live_tracker"]
    remaining = tracker["remaining_deck"]["cards"]
    ids = {row["card_id"] for row in remaining}
    ids.update(tracker["own_played_counts"])
    ids.update(tracker["opponent_played_counts"])
    faces = _require_store().get_public_cards_by_ids(ids) if ids else {}
    tracker["faces"] = {
        cid: {"name": row["name"], "cost": row["cost"]} for cid, row in faces.items()
    }
    return snapshot


@app.get("/api/logs/status")
async def logs_status() -> dict[str, Any]:
    log_watcher = app.state.logs.watcher
    return {
        **app.state.logs.status(),
        "roots": [str(root) for root in log_watcher.discovered_roots],
        "active_root": str(log_watcher.active_root) if log_watcher.active_root else None,
        "active_session": str(log_watcher.active_session) if log_watcher.active_session else None,
        "files": list(log_watcher.LOG_NAMES),
        "mode": mode_adapter.state.mode,
        "ranked_deck_id": mode_adapter.state.decks.ranked_deck_id,
        "arena": {"mode": mode_adapter.state.arena.mode, "draft_status": mode_adapter.state.arena.draft_status, "redraft_available": mode_adapter.state.arena.redraft_available},
    }


@app.post("/api/logs/poll")
async def poll_logs() -> dict[str, Any]:
    read = await app.state.logs.poll()
    session = app.state.logs.watcher.active_session
    return {"read": read, "state": await current_state(), "active_session": str(session) if session else None}


@app.post("/api/log/event")
async def apply_log_event(request: LogEventRequest) -> dict[str, Any]:
    try:
        state = adapter.apply(request.event)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Invalid log event") from exc
    if state.game_over and store is not None and not adapter.tracker_only:
        result = str(request.event.get("result", "unknown")) if isinstance(request.event, dict) else "unknown"
        schedule_game_over_review(store, adapter, float(request.event.get("expected_win_probability", 0.5)) if isinstance(request.event, dict) else 0.5, result)
    return {"turn": state.turn, "mana": state.mana, "completed_steps": adapter.completed_steps[-20:]}


@app.post("/api/analyze", dependencies=[coach])
async def analyze(request: AnalyzeRequest) -> dict[str, Any]:
    ticket = AnalysisTicket.begin(adapter, request.state, request.analysis_request_id)
    state = ticket.live_copy(adapter) if ticket.live else state_from_payload(request.state)
    routes = plan_routes(state, request.strategy)
    risk = anti_lethal(state)
    outs = monte_carlo_outs(state)
    return {**ticket.finish(adapter), "mode": request.mode, "routes": [route_to_dict(route) for route in routes], "anti_lethal": risk, "play_to_outs": {"win_probability": outs, "trials": 500, "method": "heuristic"}, "sources": ["effect_simulator", "beam_search", "anti_lethal"]}


def route_to_dict(route: Any) -> dict[str, Any]:
    return {"label": route.label, "score": round(route.score, 3), "lethal_probability": round(route.lethal_probability, 3), "die_next_turn_probability": round(route.die_next_turn_probability, 3), "actions": [{"kind": action.kind, "description": action.description, "card_id": action.card_id, "target": action.target} for action in route.actions], "rationale": route.rationale, "sources": route.sources}


@app.post("/api/llm/endpoints")
async def add_endpoint(request: EndpointRequest) -> dict[str, Any]:
    endpoint = LLMEndpoint(request.name, request.base_url, request.model, request.enabled, request.api_key_env, request.supports_thinking, request.api_key or None)
    try:
        _require_store().save_llm_endpoint(endpoint)
    except SecretEncryptionError as exc:
        raise HTTPException(status_code=503, detail="无法安全保存 API key") from exc
    router.register(endpoint)
    return {"endpoints": [item.public_dict() for item in router.endpoints.values()]}


@app.get("/api/llm/endpoints")
async def list_endpoints() -> dict[str, Any]:
    db = _require_store()
    return {"endpoints": [item.public_dict() for item in router.endpoints.values()], "bindings": db.llm_bindings()}


@app.delete("/api/llm/endpoints/{name}")
async def delete_endpoint(name: str) -> dict[str, Any]:
    if name == "local-mock":
        raise HTTPException(status_code=422, detail="不能删除默认 Mock 端点")
    deleted = _require_store().delete_llm_endpoint(name)
    router.endpoints.pop(name, None)
    if router.active == name:
        router.active = "local-mock"
    if not deleted:
        raise HTTPException(status_code=404, detail="端点不存在")
    return {"deleted": True, "name": name}


@app.post("/api/llm/bindings")
async def bind_endpoints(request: dict[str, Any] = Body(...)) -> dict[str, Any]:
    db = _require_store()
    for role in ("local_endpoint", "cloud_endpoint"):
        if role in request and request[role]:
            name = str(request[role])
            if name not in router.endpoints:
                raise HTTPException(status_code=404, detail=f"端点不存在: {name}")
            db.set_llm_binding(role, name)
    return {"bindings": db.llm_bindings()}


@app.post("/api/llm/endpoints/test", dependencies=[coach])
async def test_endpoint(request: dict[str, Any] = Body(...)) -> dict[str, Any]:
    name = str(request.get("name", ""))
    try:
        result = await router.complete(LLMRequest("请仅回复：连通", max_tokens=8, timeout=float(request.get("timeout", 15))), name)
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True, "analysis": result["text"], "model": result.get("model")}


@app.post("/api/llm/select/{name}")
async def select_endpoint(name: str) -> dict[str, Any]:
    try:
        return {"active": router.select(name).name}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/llm/llama/status")
async def llama_status() -> dict[str, Any]:
    return llama_manager.status()


@app.post("/api/llm/llama/start", dependencies=[coach])
async def start_llama() -> dict[str, Any]:
    try:
        status = await llama_manager.start()
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        router.disable("llama-local")
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    router.register(LLMEndpoint("llama-local", llama_manager.config.base_url, llama_manager.config.alias, True, supports_thinking=True))
    router.select("llama-local")
    return status


@app.post("/api/llm/llama/stop")
async def stop_llama() -> dict[str, Any]:
    status = await llama_manager.stop()
    router.disable("llama-local")
    return status


async def llm_analysis() -> dict[str, Any]:
    async def candidates(context: dict[str, Any]) -> dict[str, Any]:
        return {"routes": ["稳健防斩杀", "节奏施压", "极限斩杀/赌神抽"]}

    async def local(context: dict[str, Any]) -> dict[str, Any]:
        return await router.complete(LLMRequest("为候选路线给出简短排序", enable_thinking=False, max_tokens=128))

    async def judge(context: dict[str, Any]) -> dict[str, Any]:
        return {"recommended": context["local"]["text"], "validated": True}

    try:
        return await AsyncDAG([DAGNode("candidates", candidates), DAGNode("local", local, ("candidates",)), DAGNode("judge", judge, ("candidates", "local"))]).run()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/api/llm/analysis", dependencies=[coach])
async def analysis() -> dict[str, Any]:
    return await llm_analysis()


@app.post("/api/llm/mock-analysis", dependencies=[coach])
async def mock_analysis() -> dict[str, Any]:
    return await llm_analysis()


@app.get("/api/training/config")
async def training_config() -> dict[str, Any]:
    return qlora_config()


@app.websocket("/ws/events")
async def events(websocket: WebSocket) -> None:
    await websocket.accept()
    try:
        while True:
            await websocket.send_json(await current_state())
            await asyncio.sleep(0.5)
    except (WebSocketDisconnect, RuntimeError):
        return
