from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import uuid
from contextlib import asynccontextmanager, suppress
from typing import Any

from fastapi import Body, Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from app.deck.preview import version_key
from app.game import StreamingStateAdapter, anti_lethal, monte_carlo_outs, plan_routes
from app.game.mechanics import (
    DETERMINISTIC_CREATED_CARDS, GHUUN_CARD_ID, NZOTH_CARD_ID, SHUFFLE_PAYOFF_IDS, YSHAARJ_CARD_ID,
)
from app.game.secrets import load_secret_catalog, resolve_secret_slot
from app.knowledge import DATABASE_PATH, KnowledgeStore, ensure_data_dir, get_database_path
from app.knowledge.engine import public_card_label
from app.knowledge.secrets import SecretEncryptionError
from app.llm import AsyncDAG, DAGNode, LLMEndpoint, LLMRequest, LLMRouter, schedule_game_over_review
from app.llm.llama_manager import LlamaServerManager
from app.logs import HearthstoneLogWatcher, LogModeAdapter, TrackerDebugLogger, env_debug_enabled
from app.logs.live import LiveLogs
from app.logs.watcher import inspect_log_config
from app.match_history import MatchHistory
from app.coach_log import review_log
from app.routes_phase3a import add_phase3a_routes, begin_analysis, coach_guard, remaining_deck, state_snapshot
from app.training import qlora_config


store: KnowledgeStore | None = None
router = LLMRouter()
adapter = StreamingStateAdapter()
mode_adapter = LogModeAdapter()
llama_manager = LlamaServerManager()
debug_logger = TrackerDebugLogger(app_version="0.2.0-rc.1", snapshot_builder=state_snapshot)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global store
    # Electron supplies the public service ID for this launch only. A malformed
    # tracker request must never silently start an inference-enabled service.
    tracker_session = os.environ.get("HS_COPILOT_TRACKER_SESSION")
    if tracker_session is not None and not re.fullmatch(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}", tracker_session):
        raise ValueError("Invalid tracker launch session")
    database_path = get_database_path() if os.environ.get("HS_COPILOT_DATA_DIR") else DATABASE_PATH
    ensure_data_dir(database_path.parent)
    store = KnowledgeStore(database_path)
    store.seed_defaults()
    for endpoint_data in store.load_llm_endpoints():
        router.register(LLMEndpoint(endpoint_data["name"], endpoint_data["base_url"], endpoint_data["model"], bool(endpoint_data["enabled"]), endpoint_data["api_key_env"], bool(endpoint_data["supports_thinking"]), endpoint_data["api_key"]))
    bindings = store.llm_bindings()
    if bindings.get("local_endpoint") in router.endpoints:
        router.active = bindings["local_endpoint"]
    adapter.reset()
    adapter.tracker_only = tracker_session is not None
    adapter.mode_epoch = 0
    app.state.service_id = tracker_session or uuid.uuid4().hex
    router.inference_enabled = not adapter.tracker_only
    mode_adapter.reset()
    debug_logger.configure(
        log_dir=database_path.parent / "debug_logs",
        enabled=env_debug_enabled(),
        snapshot_builder=state_snapshot,
        reset_history=True,
    )
    app.state.history = MatchHistory(store.connection)

    def record_result(key: str, outcome: str) -> None:
        # Capture now. A single poll can also contain the next game's start.
        logs = app.state.logs
        app.state.history.record(
            key, outcome, adapter.matchup.result(adapter),
            logs.finished_version(), logs.finished_time(),
            format_type=adapter.format_type, game_type=adapter.game_type,
        )

    app.state.logs = LiveLogs(HearthstoneLogWatcher(), adapter, mode_adapter, store.resolve_deck_ids,
                              on_finish=record_result, debug_logger=debug_logger)
    consumer = asyncio.create_task(app.state.logs.run(), name="hearthstone-log-consumer")
    try:
        yield
    finally:
        consumer.cancel()
        with suppress(asyncio.CancelledError):
            await consumer
        debug_logger.configure(enabled=False, reset_history=True, clear_log_dir=True)
        await llama_manager.stop()
        if store is not None:
            store.connection.close()
            store = None


app = FastAPI(title="hs-copilot", version="0.2.0-rc.1", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:5173", "http://localhost:5173", "null"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"])


def _require_store() -> KnowledgeStore:
    if store is None:
        raise HTTPException(status_code=503, detail="knowledge store is not initialized")
    return store


add_phase3a_routes(app, get_store=_require_store, adapter=adapter, mode_adapter=mode_adapter, router=router, debug_logger=debug_logger)


coach = coach_guard(adapter)


@app.post("/api/coach/log", dependencies=[coach])
async def selected_log(request: Request):
    return await review_log(request, adapter)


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


@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "offline": True, "endpoint": router.active}


@app.get("/api/diagnostics")
async def diagnostics() -> dict[str, Any]:
    deck = mode_adapter.state.decks
    summary = _require_store().catalog_diagnostics(deck.dbf_ids, deck.card_ids)
    received = len(deck.dbf_ids or deck.card_ids)
    complete = bool(received and deck.complete)
    return {
        "version": app.version, "logs": app.state.logs.status(),
        "log_discovery": app.state.logs.watcher.discovery,
        "log_config": inspect_log_config(),
        "debug_logging": debug_logger.enabled,
        "catalog": summary.pop("catalog"),
        "deck": {
            **summary, "received": received, "complete": complete,
            "expected": deck.expected_size or (received if complete or deck.dbf_ids else None),
            "exact": remaining_deck(adapter, mode_adapter)["exact"],
            **({"unknown_transfer": True} if adapter.instances.unknown_transfer else {}),
            **({"manual_reference": True} if adapter.manual_reference else {}),
        },
    }


def _db_cache_version(db: KnowledgeStore) -> tuple[int, int]:
    data_version = db.connection.execute("PRAGMA data_version").fetchone()[0]
    return (db.connection.total_changes, int(data_version))


def _cached_secret_catalog(db: KnowledgeStore):
    ver = _db_cache_version(db)
    cached = getattr(db, "_hs_secret_catalog_cache", None)
    if cached is not None and cached[0] == ver:
        return cached[1]
    catalog = load_secret_catalog(db)
    setattr(db, "_hs_secret_catalog_cache", (ver, catalog))
    return catalog


def _cached_card_labels(db: KnowledgeStore, ids: set[str]) -> dict[str, dict[str, Any]]:
    if not ids:
        return {}
    frozen = frozenset(ids)
    fn = db.get_card_labels
    ver = _db_cache_version(db)
    cached = getattr(db, "_hs_labels_cache", None)
    if (fn == KnowledgeStore.get_card_labels.__get__(db, KnowledgeStore)
            and cached is not None and cached[0] == ver and cached[1] == frozen):
        return cached[2]
    faces = fn(frozen)
    labels = {
        cid: public_card_label(row["name"], row["cost"], row.get("card_type"))
        for cid, row in faces.items() if cid in frozen
    }
    setattr(db, "_hs_labels_cache", (ver, frozen, labels))
    return labels


@app.get("/api/state")
async def current_state() -> dict[str, Any]:
    snapshot = state_snapshot(adapter, mode_adapter)
    snapshot.update(
        service_id=app.state.service_id,
        mode_epoch=adapter.mode_epoch,
        debug_logging=debug_logger.enabled,
    )
    snapshot["log_status"] = app.state.logs.status()
    tracker = snapshot["live_tracker"]
    db = _require_store()

    # Resolve public DISPLAYED_CREATOR & reward dbf_ids on hand slots, secrets, unknown deck additions & quests.
    dbfs_needed: set[int] = set()
    for slot in tracker.get("held_cards", ()):
        if isinstance(slot.get("creator_dbf_id"), int):
            dbfs_needed.add(slot["creator_dbf_id"])
    for slot in tracker.get("secret_slots", ()):
        if isinstance(slot.get("creator_dbf_id"), int):
            dbfs_needed.add(slot["creator_dbf_id"])
    for row in tracker.get("remaining_deck", {}).get("unknown_additions", ()):
        if isinstance(row.get("creator_dbf_id"), int):
            dbfs_needed.add(row["creator_dbf_id"])
    for side in ("me", "opponent"):
        for eff in tracker.get("active_effects", {}).get(side, ()):
            if isinstance(eff.get("reward_dbf_id"), int):
                dbfs_needed.add(eff["reward_dbf_id"])
    sb_dbfs = mode_adapter.state.decks.sideboard_dbfs
    for owner_dbf, card_dbf in sb_dbfs:
        dbfs_needed.add(owner_dbf)
        dbfs_needed.add(card_dbf)
    dbf_map = db.deck_id_matches(dbfs_needed) if dbfs_needed else {}

    def resolve_dbf(dbf: int | None) -> str | None:
        if dbf is None:
            return None
        matches = dbf_map.get(dbf, ())
        return matches[0] if len(matches) == 1 else None

    for slot in tracker.get("held_cards", ()):
        dbf = slot.pop("creator_dbf_id", None)
        if not slot.get("creator_card_id") and dbf is not None:
            if cid := resolve_dbf(dbf):
                slot["creator_card_id"] = cid
        if not slot.get("known_card_id") and slot.get("creator_card_id") in DETERMINISTIC_CREATED_CARDS:
            slot["known_card_id"] = DETERMINISTIC_CREATED_CARDS[slot["creator_card_id"]]

    for row in tracker.get("remaining_deck", {}).get("unknown_additions", ()):
        dbf = row.pop("creator_dbf_id", None)
        if not row.get("creator_card_id") and dbf is not None:
            if cid := resolve_dbf(dbf):
                row["creator_card_id"] = cid

    for side in ("me", "opponent"):
        for eff in tracker.get("active_effects", {}).get(side, ()):
            dbf = eff.pop("reward_dbf_id", None)
            if not eff.get("reward_card_id") and dbf is not None:
                if cid := resolve_dbf(dbf):
                    eff["reward_card_id"] = cid

    # Resolve named secret candidates strictly from local catalog + public evidence.
    fmt = tracker.get("format_type")
    if not fmt or fmt == "unknown":
        fallback_fmt = mode_adapter.state.decks.deck_format
        if fallback_fmt:
            fmt = fallback_fmt
            tracker["format_type"] = fmt
        else:
            fmt = "unknown"
    if tracker.get("secret_slots"):
        secret_catalog = _cached_secret_catalog(db)
        opp_class = tracker.get("opponent_class")
        for slot in tracker["secret_slots"]:
            dbf = slot.pop("creator_dbf_id", None)
            creator_cid = slot.get("creator_card_id") or resolve_dbf(dbf)
            if creator_cid:
                slot["creator_card_id"] = creator_cid
            resolved = resolve_secret_slot(
                secret_catalog,
                opponent_class=opp_class,
                format_type=fmt,
                creator_card_id=creator_cid,
                probes=slot.get("probes") or (),
            )
            slot.update(resolved)

    # Resolve E.T.C. / Zilliax sideboards when present in active queued deck.
    if sb_dbfs and not adapter.manual_reference:
        sb_counts: dict[tuple[str | None, str], int] = {}
        for owner_dbf, card_dbf in sb_dbfs:
            cid = resolve_dbf(card_dbf)
            if cid:
                key = (resolve_dbf(owner_dbf), cid)
                sb_counts[key] = sb_counts.get(key, 0) + 1
        if sb_counts:
            tracker["sideboard"] = [
                {"owner_card_id": owner_cid, "card_id": cid, "count": count}
                for (owner_cid, cid), count in sorted(sb_counts.items(), key=lambda kv: (kv[0][0] or "", kv[0][1]))
            ]

    remaining = tracker["remaining_deck"]["cards"]
    ids = {row["card_id"] for row in remaining}
    ids.update(tracker["remaining_deck"]["depleted"])
    for row in tracker["remaining_deck"].get("unknown_additions", ()):
        if row.get("creator_card_id"):
            ids.add(row["creator_card_id"])
    ids.update(row["card_id"] for row in tracker["recent_draws"])
    ids.update(tracker["own_played_counts"])
    ids.update(tracker["opponent_played_counts"])
    for history in ("death_history", "return_history", "graveyard_history", "shuffle_history"):
        ids.update(row["card_id"] for row in tracker.get(history, ()) if row["card_id"])
    for side in ("me", "opponent"):
        for row in tracker.get("resurrect_pool", {}).get(side, {}).get("minions", ()):
            if row.get("card_id"):
                ids.add(row["card_id"])
        for eff in tracker.get("active_effects", {}).get(side, ()):
            if eff.get("card_id"):
                ids.add(eff["card_id"])
            if eff.get("reward_card_id"):
                ids.add(eff["reward_card_id"])
        starship = tracker.get("mechanic_counters", {}).get(side, {}).get("starship")
        if isinstance(starship, dict):
            ids.update(cid for cid in starship.get("pieces", ()) if cid)
        for pos in ("top", "bottom"):
            ids.update(cid for cid in tracker.get("deck_order", {}).get(side, {}).get(pos, ()) if cid)
    for row in tracker.get("opponent_known_deck", ()):
        if row.get("card_id"):
            ids.add(row["card_id"])
    for slot in tracker.get("held_cards", ()):
        if slot.get("known_card_id"):
            ids.add(slot["known_card_id"])
        if slot.get("creator_card_id"):
            ids.add(slot["creator_card_id"])
    for slot in tracker.get("secret_slots", ()):
        if slot.get("creator_card_id"):
            ids.add(slot["creator_card_id"])
        for row in slot.get("named_candidates", ()):
            ids.add(row["card_id"])
        for row in slot.get("eliminated_cards", ()):
            ids.add(row["card_id"])
    for weapon in tracker.get("weapons", ()):
        if weapon and weapon.get("card_id"):
            ids.add(weapon["card_id"])
    for row in tracker.get("sideboard", ()):
        if row.get("card_id"):
            ids.add(row["card_id"])
        if row.get("owner_card_id"):
            ids.add(row["owner_card_id"])

    # Enrich contextual payoff counters strictly from already-public card lists.
    own_public_pool = (
        {row["card_id"] for row in remaining}
        | set(tracker["remaining_deck"]["depleted"])
        | set(tracker["own_played_counts"])
        | set(snapshot.get("hand") or ())
        | set(snapshot.get("board") or ())
    )
    opp_public_pool = (
        set(tracker["opponent_played_counts"])
        | set(snapshot.get("opponent_board") or ())
        | {row["card_id"] for row in tracker.get("opponent_known_deck", ())}
    )
    mc = tracker.get("mechanic_counters") or {}
    if isinstance(mc.get("me"), dict):
        own_hints = db.get_card_mechanic_hints(own_public_pool) if own_public_pool else {}
        own_blood_runes = sum(
            own_hints.get(cid, {}).get("blood_runes", 0) * count
            for cid, count in tracker.get("own_played_counts", {}).items()
        )
        if own_blood_runes > 0 and GHUUN_CARD_ID in own_public_pool:
            mc["me"]["blood_runes_played"] = own_blood_runes
        payoffs: list[str] = []
        if YSHAARJ_CARD_ID in own_public_pool:
            payoffs.append("yshaarj")
        if NZOTH_CARD_ID in own_public_pool:
            payoffs.append("nzoth")
        if GHUUN_CARD_ID in own_public_pool:
            payoffs.append("ghuun")
        if own_public_pool & SHUFFLE_PAYOFF_IDS:
            payoffs.append("shuffle")
        if any(h.get("is_kindred") for h in own_hints.values()):
            payoffs.append("kindred")
        if payoffs:
            mc["me"]["active_payoffs"] = payoffs
    if isinstance(mc.get("opponent"), dict):
        opp_hints = db.get_card_mechanic_hints(opp_public_pool) if opp_public_pool else {}
        opp_payoffs: list[str] = []
        if YSHAARJ_CARD_ID in opp_public_pool:
            opp_payoffs.append("yshaarj")
        if NZOTH_CARD_ID in opp_public_pool:
            opp_payoffs.append("nzoth")
        if opp_public_pool & SHUFFLE_PAYOFF_IDS:
            opp_payoffs.append("shuffle")
        if any(h.get("is_kindred") for h in opp_hints.values()):
            opp_payoffs.append("kindred")
        if opp_payoffs:
            mc["opponent"]["active_payoffs"] = opp_payoffs

    tracker["faces"] = _cached_card_labels(db, ids)
    return snapshot


async def local_history(request: Request) -> MatchHistory:
    # Null origins include sandboxed web pages. The packaged dashboard uses IPC.
    if (request.headers.get("x-local-history") != "local" or
            request.headers.get("origin") not in (None, "http://127.0.0.1:5173", "http://localhost:5173")):
        raise HTTPException(403, "请从本地控制台查看战绩")
    return request.app.state.history


@app.get("/api/tracker/history")
async def tracker_history(history: MatchHistory = Depends(local_history)) -> dict:
    try:
        return history.summary()
    except sqlite3.Error:
        raise HTTPException(503, "本地战绩暂不可用") from None


@app.post("/api/tracker/history")
async def save_history(enabled: bool = Body(embed=True, strict=True),
                       matchups: bool | None = Body(default=None, strict=True),
                       versions: bool | None = Body(default=None, strict=True),
                       times: bool | None = Body(default=None, strict=True),
                       history: MatchHistory = Depends(local_history)) -> dict:
    try:
        if any(v is not None for v in (matchups, versions, times)) and not (enabled and history.enabled()):
            raise HTTPException(409, "请先开启基础战绩")
        history.configure(enabled, matchups=matchups, versions=versions, times=times)
    except sqlite3.Error:
        raise HTTPException(503, "无法更新战绩设置") from None
    return await tracker_history(history)


@app.post("/api/tracker/history/filter")
async def filtered_history(payload: Any = Body(...), history: MatchHistory = Depends(local_history)) -> dict:
    try:
        return history.filtered(payload)
    except ValueError:
        raise HTTPException(422, "请检查战绩筛选条件") from None
    except sqlite3.Error:
        raise HTTPException(503, "本地战绩暂不可用") from None


@app.post("/api/tracker/history/version")
async def version_history(payload: Any = Body(...), history: MatchHistory = Depends(local_history)) -> dict:
    # Only a selected code travels to the local service. Keep it out of URLs,
    # validation responses and persisted history.
    if not isinstance(payload, dict) or set(payload) != {"deckstring"}:
        raise HTTPException(422, "请提供一个套牌码")
    try:
        return history.breakdown(version_key(payload["deckstring"]))
    except ValueError:
        raise HTTPException(422, "无法确认套牌版本") from None
    except sqlite3.Error:
        raise HTTPException(503, "本地战绩暂不可用") from None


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
    ticket, state = begin_analysis(adapter, mode_adapter, request.state, request.analysis_request_id)
    routes = plan_routes(state, request.strategy)
    ticket.require_routes(routes)
    risk = anti_lethal(state)
    outs = monte_carlo_outs(state)
    return {**ticket.finish(adapter), "mode": request.mode, "routes": [route_to_dict(route) for route in routes], "anti_lethal": risk, "play_to_outs": {"win_probability": outs, "trials": 500, "method": "heuristic"}, "sources": ["effect_simulator", "beam_search", "anti_lethal"]}


def route_to_dict(route: Any) -> dict[str, Any]:
    return {"label": route.display_label(), "score": round(route.score, 3), **route.metrics(),
            "lethal_probability": 0.0, "die_next_turn_probability": round(route.die_next_turn_probability, 3),
            "actions": [action.public_dict() for action in route.actions],
            "rationale": route.rationale, "sources": route.sources}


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
            # Capture before sending so a poll during socket backpressure is not lost.
            tick = app.state.logs.next_poll
            await websocket.send_json(await current_state())
            # Keep the heartbeat alive even when a filesystem read stalls.
            with suppress(TimeoutError):
                async with asyncio.timeout(1):
                    await tick.wait()
    except (WebSocketDisconnect, RuntimeError):
        return
