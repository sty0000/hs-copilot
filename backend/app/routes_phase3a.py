from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from app.analysis_state import AnalysisTicket
from app.core.contracts import DeckPosterior
from app.deck import DeckCodec, build_deck, decode_deckstring
from app.deck.preview import preview_deck
from app.deck.reference import add_reference_routes
from app.arena import tiered_arena_picks
from app.game import Card, GameState, StreamingStateAdapter, anti_lethal, can_act, card_from_json, card_from_payload, hand_probability, plan_routes
from app.game.mechanics import expand_effective_deck
from app.game.bayesian_threats import ThreatProfile, build_threat_matrix
from app.game.public_threats import assess_threats, explain_threats
from app.knowledge.paths import get_database_path
from app.game.scenario_eval import evaluate_routes_with_cvar
from app.knowledge import KnowledgeStore
from app.knowledge.import_cards import import_local_cards
from app.llm import (
    AsyncSummaryQueue,
    ContextAssembler,
    LLMEndpoint,
    LLMRequest,
    LLMRouter,
    SolverAnchor,
    analyze_with_dag,
    gate_and_rerank,
    mulligan_summary_request,
    post_game_summary_request,
    review_game_over,
)
from app.llm.gating import candidate_coverage as _candidate_coverage
from app.llm.prompt import public_scene
from app.llm.router import _is_loopback_url
from app.logs import LogModeAdapter, TrackerDebugLogger
from app.logs.debug_log import MAX_NOTE_LENGTH, VALID_CATEGORIES


def remaining_deck(adapter: StreamingStateAdapter, mode_adapter: LogModeAdapter, draws: int = 3) -> dict[str, Any]:
    transfer = adapter.instances.unknown_transfer
    if adapter.manual_reference or adapter.instances.unknown_original or transfer:
        # A measured zone size is still useful when we cannot attribute copies.
        return {"deck_size": adapter.public_deck_size, "draws": draws, "exact": False,
                "known_remaining": None, "cards": [], "depleted": [], "unknown_additions": [],
                "unknown_original": adapter.instances.unknown_original,
                **({"unknown_transfer": True} if transfer else {})}
    deck = mode_adapter.state.decks
    size = adapter.public_deck_size
    effective_ids = expand_effective_deck(
        deck.card_ids,
        deck.sideboard_dbfs,
        deck.sideboard_cards,
        live_deck_hint=adapter.opening_deck_count or size,
    )
    counts, unknown_eids, exact = adapter.instances.remaining_detailed(effective_ids)
    fresh = (adapter.log_health in (None, "live") and not adapter.deck_unavailable
             and (adapter.log_valid_until is None or time.time() < adapter.log_valid_until))
    exact = (exact and size is not None and bool(effective_ids) and deck.complete and fresh
             and sum(counts.values()) + len(unknown_eids) == size and adapter.tracker_ready)
    # Group hidden generated cards in our own deck strictly by public creator.
    unknown_groups: dict[tuple[str | None, int | None], int] = {}
    if exact and unknown_eids:
        for eid in unknown_eids:
            key = adapter.public_creator(eid)
            unknown_groups[key] = unknown_groups.get(key, 0) + 1
    unknown_additions = [
        {
            **({"creator_card_id": cid} if cid else {}),
            **({"creator_dbf_id": dbf} if dbf is not None else {}),
            "count": count,
        }
        for (cid, dbf), count in sorted(unknown_groups.items(), key=lambda kv: (kv[0][0] or "", kv[0][1] or 0))
    ]
    # Uniform draws depend on the number of copies, not on card identity.
    odds = {
        copies: (hand_probability(copies, size, 1), hand_probability(copies, size, draws))
        for copies in set(counts.values())
    } if exact else {}
    return {
        "deck_size": size, "draws": draws, "exact": exact,
        "known_remaining": sum(counts.values()) if effective_ids else None,
        # Only the initial list defines what can be exhausted. Keep zero rows
        # separate from live copies and their probability groups.
        "depleted": sorted(set(effective_ids) - counts.keys()) if exact else [],
        "unknown_additions": unknown_additions,
        "cards": [
            {"card_id": cid, "remaining": copies,
             "next_draw": odds[copies][0] if exact else None,
             "within_draws": odds[copies][1] if exact else None}
            for cid, copies in sorted(counts.items()) if effective_ids
        ],
    }


def _draw_odds(remaining: dict[str, Any]) -> dict[str, dict[str, float]]:
    """Expand only the overlay snapshot, reusing its default draw horizon."""
    if not remaining["exact"]:
        return {}
    groups = {row["remaining"]: row["within_draws"] for row in remaining["cards"] if row["remaining"] > 0}
    return {
        str(copies): {
            str(n): default if n == remaining["draws"] else hand_probability(copies, remaining["deck_size"], n)
            for n in range(2, 11)
        }
        for copies, default in groups.items()
    }


def state_snapshot(adapter: StreamingStateAdapter, mode_adapter: LogModeAdapter) -> dict[str, Any]:
    revision = adapter.sync_revision()
    state = adapter.state
    own_played = list(getattr(state, "own_played_cards", state.played_cards))
    opponent_played = list(getattr(state, "opponent_played_cards", []))
    remaining = remaining_deck(adapter, mode_adapter)
    track_draws = adapter.tracker_ready
    gated_summary = None if adapter.tracker_only else adapter.last_gated_summary
    if gated_summary is not None and (gated_summary.get("match_id") != state.match_id
                                      or gated_summary.get("state_revision") != revision):
        gated_summary = None
    tracker_summary = {
        "analysis_request_id": gated_summary.get("analysis_request_id") if gated_summary else None,
        "threat_explanation": list(gated_summary.get("threat_explanation") or []) if gated_summary else [],
        "threat_alerts": list(gated_summary.get("threat_alerts") or []) if gated_summary else [],
        "candidate_coverage": gated_summary.get("candidate_coverage") if gated_summary else None,
        "gate3": gated_summary.get("gate3", {"status": "not_run", "reranked": False}) if gated_summary else {"status": "not_run", "reranked": False},
    }
    return {
        "turn": state.turn, "mana": state.mana, "hero_health": state.hero_health,
        "opponent_health": state.opponent_health, "deck_size": remaining["deck_size"],
        "hero_armor": state.hero_armor, "opponent_armor": state.opponent_armor,
        "hero_weapon_attack": state.hero_weapon_attack, "hero_weapon_durability": state.hero_weapon_durability,
        "opponent_weapon_attack": state.opponent_weapon_attack, "opponent_weapon_durability": state.opponent_weapon_durability,
        "hero_can_attack": state.hero_can_attack, "hero_attacks_remaining": state.hero_attacks_remaining,
        "hero_power_available": state.hero_power_available, "hero_power_cost": state.hero_power_cost,
        "hero_power_damage": state.hero_power_damage, "my_hero_attack": state.my_hero_attack,
        "opponent_deck_size": adapter.public_opponent_deck_size, "game_mode": mode_adapter.state.mode,
        "ranked_deck_id": state.ranked_deck_id or mode_adapter.state.decks.ranked_deck_id, "game_over": state.game_over,
        "hand": [card.card_id for card in state.hand],
        "board": [card.card_id for card in state.board],
        "opponent_board": [card.card_id for card in state.opponent_board],
        "match_id": state.match_id, "tracker_only": adapter.tracker_only,
        "state_revision": revision, "current_player": adapter.action_player,
        "analysis_request_id": adapter.active_analysis.analysis_request_id if adapter.active_analysis else None,
        "played_cards": own_played, "completed_steps": adapter.completed_steps[-20:],
        "live_tracker": {
            "deck_size": remaining["deck_size"],
            "own_played_count": len(own_played),
            "own_played_counts": _count_card_ids(own_played),
            "known_remaining_in_loaded_deck": remaining["known_remaining"],
            "remaining_deck": remaining,
            "draw_odds": _draw_odds(remaining),
            "draw_epoch": adapter.draw_epoch if track_draws else None,
            "recent_draws": adapter.recent_draws if track_draws else [],
            **({"manual_reference": True} if adapter.manual_reference else {}),
            **adapter.counters.snapshot(adapter),
            "opponent_played_count": len(opponent_played),
            "opponent_played_counts": _count_card_ids(opponent_played),
            **tracker_summary,
        },
    }


def _count_card_ids(card_ids: list[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for card_id in card_ids:
        if card_id and card_id.lower() != "unknown":
            counts[card_id] = counts.get(card_id, 0) + 1
    return counts


def retrieve_kb_context(store: KnowledgeStore, state: GameState) -> tuple[str, ...]:
    """Rank public board/history evidence without querying either player's hidden zones."""
    visible = state.board + state.opponent_board
    observed = [card.card_id for card in visible] + state.played_cards[-20:]
    ids = {item for item in observed if item and item.lower() != "unknown"}
    if not ids:
        return ()
    placeholders = ",".join("?" for _ in ids)
    names = {card.name for card in visible if card.name and card.name != "未知牌"}
    signature_ids = set(ids)
    for row in store.connection.execute(
        f"SELECT name, dbf_id FROM cards WHERE card_id IN ({placeholders})", sorted(ids)
    ):
        if row["name"]:
            names.add(row["name"])
        if row["dbf_id"] is not None:
            signature_ids.add(str(row["dbf_id"]))

    # Match by the amount of distinct evidence. Prefer rules on ties.
    ranked: dict[str, tuple[int, int]] = {}

    def add(label: str, text: str, hits: int, priority: int) -> None:
        hint = f"[{label}] " + " ".join(text.split())[:150]
        ranked[hint] = min(ranked.get(hint, (0, 0)), (-hits, -priority))

    keywords = names | {tag for card in visible for tag in card.tags}
    for rule in store.active_overrides(ids, " ".join(sorted(keywords))):
        hits = len(ids.intersection(json.loads(rule["card_ids"] or "[]")))
        add("规则", f"{rule['title']} {rule['text']}", max(1, hits), 3)
    for name, deck in store.archetypes().items():
        matches = signature_ids.intersection(map(str, deck.get("signature", [])))
        if matches:
            answers = "、".join(map(str, deck.get("answers", [])[:3]))
            add("套牌", f"{deck.get('title') or name} 命中 {len(matches)} 张 {answers}", len(matches), 2)

    # Limit FTS work, including the store's Chinese substring fallback. Never
    # pass raw user-defined FTS expressions or substring wildcards to search_notes.
    terms = sorted(names) + sorted(ids - names)
    terms = [term for term in terms if re.fullmatch(r"\w{2,64}", term)][:16]
    for term in terms:
        for note in store.search_notes(term):
            text = f"{note['title']} {note['body']}"
            hits = sum(key.casefold() in text.casefold() for key in terms)
            if hits:
                add("笔记", text, hits, 1)

    return tuple(sorted(ranked, key=lambda hint: (ranked[hint], hint))[:3])


def coach_guard(adapter: StreamingStateAdapter):
    async def check() -> None:
        if adapter.tracker_only:
            raise HTTPException(status_code=409, detail="纯记牌模式已停用分析")
    return Depends(check)


def add_phase3a_routes(
    app: FastAPI,
    *,
    get_store,
    adapter: StreamingStateAdapter,
    mode_adapter: LogModeAdapter,
    router: LLMRouter,
    summary_queue: AsyncSummaryQueue | None = None,
    debug_logger: TrackerDebugLogger | None = None,
) -> None:
    coach = coach_guard(adapter)
    debug = debug_logger or TrackerDebugLogger(snapshot_builder=state_snapshot)

    @app.get("/api/tracker/mode")
    async def current_tracker_mode() -> dict[str, Any]:
        return {"tracker_only": adapter.tracker_only, "state_revision": adapter.sync_revision(),
                "mode_epoch": adapter.mode_epoch, "service_id": app.state.service_id}

    @app.post("/api/tracker/mode")
    async def tracker_mode(enabled: bool = Body(embed=True, strict=True)) -> dict[str, Any]:
        if adapter.tracker_only != enabled:
            adapter.mode_epoch += 1
            adapter.last_gated_summary = None
        adapter.tracker_only = enabled
        router.inference_enabled = not enabled
        return await current_tracker_mode()

    def _require_local_debug(request: Request, response: Response) -> None:
        # Null origins include sandboxed web pages. Packaged Electron windows use IPC.
        response.headers["Cache-Control"] = "no-store"
        if (request.headers.get("x-local-debug") != "local" or
                request.headers.get("origin") not in (None, "http://127.0.0.1:5173", "http://localhost:5173")):
            raise HTTPException(status_code=403, detail="请从本机界面操作记牌 Debug 日志")

    @app.get("/api/tracker/debug")
    async def current_tracker_debug(request: Request, response: Response) -> dict[str, Any]:
        _require_local_debug(request, response)
        return debug.status(service_id=getattr(app.state, "service_id", None))

    @app.post("/api/tracker/debug")
    async def set_tracker_debug(
        request: Request,
        response: Response,
        enabled: bool = Body(embed=True, strict=True),
    ) -> dict[str, Any]:
        _require_local_debug(request, response)
        debug.set_enabled(enabled)
        logs = getattr(app.state, "logs", None)
        if logs is not None and hasattr(logs, "notify_clients"):
            logs.notify_clients()
        return debug.status(service_id=getattr(app.state, "service_id", None))

    @app.post("/api/tracker/debug/mark")
    async def mark_tracker_debug(
        request: Request,
        response: Response,
        payload: dict[str, Any] = Body(default_factory=dict),
    ) -> dict[str, Any]:
        _require_local_debug(request, response)
        if not isinstance(payload, dict) or not set(payload) <= {"category", "note"}:
            raise HTTPException(status_code=422, detail="仅支持 category 和 note 字段")
        category = payload.get("category", "other")
        note = payload.get("note", "")
        if not isinstance(category, str) or category not in VALID_CATEGORIES:
            raise HTTPException(status_code=422, detail="无效的异常分类")
        if not isinstance(note, str) or len(note) > MAX_NOTE_LENGTH:
            raise HTTPException(status_code=422, detail=f"备注必须为不超过 {MAX_NOTE_LENGTH} 字的文本")
        logs = getattr(request.app.state, "logs", None)
        log_status = logs.status() if logs is not None else {}
        try:
            event = debug.record_manual(
                adapter,
                mode_adapter,
                category=category,
                note=note,
                log_status=log_status,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except OverflowError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(status_code=503, detail="无法写入本地 Debug 日志") from exc
        return {
            "recorded": True,
            "event": event,
            "status": debug.status(service_id=getattr(app.state, "service_id", None)),
        }

    async def summary_worker(prompt: str) -> str:
        if adapter.tracker_only:
            raise RuntimeError("summaries disabled in tracker-only mode")
        db = get_store()
        endpoint_name = db.llm_bindings().get("local_endpoint") or "local-mock"
        endpoint = router.endpoints.get(endpoint_name)
        if endpoint is None or not endpoint.enabled or not endpoint.base_url.startswith("mock://"):
            raise RuntimeError("local summary endpoint is unavailable")
        response = await router.complete(LLMRequest(prompt, enable_thinking=False, max_tokens=512), endpoint_name)
        return str(response.get("text", ""))

    summaries = summary_queue or AsyncSummaryQueue(summary_worker)

    class OverrideRequest(BaseModel):
        title: str = ""
        text: str
        card_ids: list[str] = Field(default_factory=list)
        keywords: list[str] = Field(default_factory=list)
        patch: str = "current"
        status: str = "active"

    class DeckValidateRequest(BaseModel):
        cards: list[int]
        heroes: list[int]
        allowed: set[int] | None = None

    class DeckBuildRequest(BaseModel):
        hero_id: int
        strategy: str = "节奏"
        mode: str = "standard"
        collection: list[int] = Field(default_factory=list)
        cards: list[dict[str, Any]] | None = None

    class AnalysisRequest(BaseModel):
        state: dict[str, Any] = Field(default_factory=dict)
        strategy: str = "节奏"
        mode: int = 0
        deck_ids: list[str] = Field(default_factory=list)
        notes: str = ""
        local_endpoint: str | None = None
        cloud_endpoint: str | None = None

    @app.get("/api/knowledge/cards")
    async def search_cards(
        q: str = "",
        limit: int = 20,
        collectible: bool = False,
        constructed_only: bool = False,
        card_class: str | None = None,
        card_type: str | None = None,
        cost: int | None = Query(default=None, ge=0, le=7),
    ) -> dict[str, Any]:
        db: KnowledgeStore = get_store()
        cards = db.search_cards(
            q, limit,
            collectible=collectible,
            constructed_only=constructed_only,
            card_class=card_class,
            card_type=card_type,
            cost=cost,
        )
        return {"cards": cards, "returned": len(cards), "total": db.connection.execute("SELECT COUNT(*) FROM cards").fetchone()[0]}

    @app.post("/api/knowledge/card-face")
    async def card_face(request: Request, response: Response) -> dict[str, Any]:
        headers = {"Cache-Control": "no-store"}
        invalid = HTTPException(422, "请仅提供一个有效的卡牌 ID", headers=headers)
        if request.query_params or request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise invalid
        # Avoid echoing malformed input through framework validation errors.
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 2048:
                raise invalid
            raw.extend(chunk)
        try:
            payload = json.loads(raw.decode("utf-8"), object_pairs_hook=lambda pairs: dict(pairs) if len(pairs) == 1 else {})
        except (ValueError, RecursionError):
            raise invalid from None
        key = payload.get("card_id") if isinstance(payload, dict) else None
        if not isinstance(key, str) or not 1 <= len(key) <= 128 or key.strip() != key or not key.isprintable():
            raise invalid
        result = get_store().get_card_face(key)
        if result is None:
            raise HTTPException(404, "本机卡库未收录该卡牌", headers=headers)
        response.headers.update(headers)
        return result

    @app.post("/api/knowledge/cards/import")
    async def import_card_table(request: Request) -> dict[str, Any]:
        # Packaged file:// pages use a dashboard-only IPC bridge. CORS also
        # allows null for other endpoints, which includes sandboxed web pages.
        if (request.headers.get("x-card-import") != "local"
                or request.headers.get("origin") not in (None, "http://127.0.0.1:5173", "http://localhost:5173")):
            raise HTTPException(status_code=403, detail="请从本地卡表导入入口操作")
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise HTTPException(status_code=415, detail="需要 JSON 格式")
        try:
            payload = await request.json()
            result = import_local_cards(get_store(), payload)
            request.app.state.logs.refresh_deck()
            if adapter.manual_reference:
                adapter.reference_catalog_revision += 1
                adapter.sync_revision()
            return result
        except (json.JSONDecodeError, UnicodeError, OverflowError, RecursionError) as exc:
            raise HTTPException(status_code=422, detail="卡表内容无效") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except sqlite3.Error as exc:
            raise HTTPException(status_code=500, detail="无法写入本地卡库") from exc

    @app.get("/api/knowledge/archetypes")
    async def get_archetypes() -> dict[str, Any]:
        return {"archetypes": get_store().archetypes()}

    @app.get("/api/knowledge/overrides")
    async def get_overrides(card_ids: str = "", text: str = "") -> dict[str, Any]:
        ids = [item for item in card_ids.split(",") if item]
        return {"overrides": get_store().active_overrides(ids, text)}

    @app.post("/api/knowledge/overrides")
    async def add_override(request: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            text = str(request["text"])
            card_ids = [str(item) for item in request.get("card_ids", [])]
            keywords = [str(item) for item in request.get("keywords", [])]
            override_id = get_store().add_override(title=str(request.get("title", "")), text=text, card_ids=card_ids, keywords=keywords, patch=str(request.get("patch", "current")), status=str(request.get("status", "active")))
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"id": override_id, "status": "resolved" if "[Resolved]" in text else str(request.get("status", "active"))}

    @app.post("/api/knowledge/overrides/{override_id}/resolve")
    async def resolve_override(override_id: int) -> dict[str, Any]:
        return {"id": override_id, "resolved": get_store().resolve_override(override_id)}

    @app.get("/api/arena/tiers")
    async def arena_tiers() -> dict[str, Any]:
        return {"scores": get_store().arena_tier_scores()}

    @app.post("/api/arena/score", dependencies=[coach])
    async def arena_score(request: dict[str, Any] = Body(...)) -> dict[str, Any]:
        cards = request.get("cards", [])
        picked = request.get("picked", [])
        if not isinstance(cards, list) or not isinstance(picked, list):
            raise HTTPException(status_code=422, detail="cards 和 picked 必须为列表")
        if not all(isinstance(card, dict) for card in cards + picked):
            raise HTTPException(status_code=422, detail="候选和已选牌必须为卡牌对象")
        scores = {row["card_id"]: row["score"] for row in get_store().arena_tier_scores()}
        try:
            picks = tiered_arena_picks(
                [card_from_json(card) for card in cards], [card_from_json(card) for card in picked],
                scores, str(request.get("phase", "early")),
            )
        except (TypeError, ValueError, OverflowError) as exc:
            raise HTTPException(status_code=422, detail="无效的卡牌数值") from exc
        return {"picks": [
            {"card_id": pick.card_id, "name": pick.name, "score": pick.score, "reasons": pick.reasons}
            for pick in picks
        ]}

    add_reference_routes(app, adapter, get_store)

    @app.get("/api/deck/remaining")
    async def deck_remaining(draws: int = Query(default=3, ge=1, le=100)) -> dict[str, Any]:
        return remaining_deck(adapter, mode_adapter, draws)

    @app.post("/api/deck/preview")
    async def preview_deck_code(request: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Look up public card faces without selecting, saving or simulating the deck."""
        if set(request) != {"deckstring"} or not isinstance(request["deckstring"], str):
            raise HTTPException(status_code=422, detail="请仅提供一个套牌码")
        try:
            return preview_deck(request["deckstring"], get_store())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/deck/validate")
    async def validate_deck(request: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            cards = [int(item) for item in request["cards"]]
            heroes = [int(item) for item in request["heroes"]]
            allowed = set(int(item) for item in request["allowed"]) if request.get("allowed") is not None else None
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="cards/heroes/allowed 必须是数字列表") from exc
        errors = DeckCodec.validate(cards, heroes, allowed)
        deckstring = DeckCodec.encode(cards, heroes) if not errors else None
        return {"valid": not errors, "errors": errors, "deckstring": deckstring}

    @app.post("/api/deck/decode")
    async def decode_deck(request: dict[str, str] = Body(...)) -> dict[str, Any]:
        try:
            deck = decode_deckstring(request["deckstring"])
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="无效的 Deckstring") from exc
        return {"cards": deck.cards, "heroes": deck.heroes, "format": deck.format}

    @app.post("/api/deck/build")
    async def make_deck(request: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            hero_id = int(request["hero_id"])
            strategy = str(request.get("strategy", "节奏"))
            mode = str(request.get("mode", "standard"))
            collection = [int(item) for item in request.get("collection", [])]
            cards = request.get("cards")
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="hero_id 和 collection 格式无效") from exc
        if cards is None:
            hero = get_store().connection.execute(
                "SELECT card_class FROM cards WHERE dbf_id = ? AND card_type = 'HERO' LIMIT 1", (hero_id,)
            ).fetchone()
            if hero is None:
                raise HTTPException(status_code=422, detail="hero_id 未对应可识别职业英雄")
            rows = get_store().connection.execute(
                "SELECT card_id, name, text, cost, dbf_id, card_class, card_type, collectible, attack, health, rarity "
                "FROM cards WHERE collectible = 1 AND dbf_id IS NOT NULL AND card_type NOT IN ('HERO', 'HERO_POWER') "
                "AND card_class IN (?, 'NEUTRAL')",
                (hero["card_class"],),
            ).fetchall()
            cards = [dict(row) for row in rows]
        else:
            hero = None
        if strategy not in {"快攻", "节奏", "控场", "贪婪"}:
            raise HTTPException(status_code=422, detail="未知组牌策略")
        try:
            result = build_deck(cards, hero_id, mode=mode, collection=collection, hero_class=hero["card_class"] if hero else None)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"deckstring": result.deckstring, "cards": result.deck.cards, "heroes": result.deck.heroes, "substitutions": result.substitutions, "score": result.score}

    @app.get("/api/mode/status")
    async def mode_status() -> dict[str, Any]:
        return {"mode": mode_adapter.state.mode, "ranked_deck_id": mode_adapter.state.decks.ranked_deck_id, "arena": {"mode": mode_adapter.state.arena.mode, "draft_status": mode_adapter.state.arena.draft_status, "wins": mode_adapter.state.arena.wins, "losses": mode_adapter.state.arena.losses, "redraft_available": mode_adapter.state.arena.redraft_available, "first_pick_legendary_pack": mode_adapter.state.arena.first_pick_legendary_pack}}

    @app.post("/api/llm/analysis/mode", dependencies=[coach])
    async def analysis_mode(request: dict[str, Any] = Body(...)) -> dict[str, Any]:
        payload = request.get("state", {})
        ticket, state = begin_analysis(adapter, mode_adapter, payload, request.get("analysis_request_id"))
        context = ContextAssembler(get_store()).assemble(state, strategy=str(request.get("strategy", "节奏")), deck_ids=request.get("deck_ids", []), notes=str(request.get("notes", "")))
        ticket.require_routes(context["numeric_results"]["routes"])
        db = get_store()
        bindings = db.llm_bindings()
        local_endpoint = request.get("local_endpoint") or bindings.get("local_endpoint") or "llama-local"
        cloud_endpoint = request.get("cloud_endpoint") or bindings.get("cloud_endpoint") or ""
        try:
            result = await analyze_with_dag(int(request.get("mode", 0)), context, router,
                                            local_endpoint=local_endpoint, cloud_endpoint=cloud_endpoint)
            return {**result, **ticket.finish(adapter)}
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/llm/analysis/gated", dependencies=[coach])
    async def gated_analysis_route(request: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            top_k = int(request.get("top_k", 3))
            timeout = float(request.get("timeout", 5.5))
            delta_close = float(request.get("delta_close", 0.25))
            if not 3 <= top_k <= 5:
                raise ValueError("top_k must be in [3, 5]")
            if timeout <= 0:
                raise ValueError("timeout must be positive")
            if delta_close < 0:
                raise ValueError("delta_close must be non-negative")
            tier3_card_ids = frozenset(str(item) for item in request.get("tier3_card_ids", []))
            compiled_card_ids = frozenset(str(item) for item in request.get("compiled_card_ids", []))
            raw_risk_by_line = request.get("risk_by_line")
            risk_by_line = None
            if raw_risk_by_line is not None:
                if not isinstance(raw_risk_by_line, dict):
                    raise ValueError("risk_by_line must be an object")
                required_risk_fields = {
                    "j_risk", "cvar", "mean_value", "die_next_turn_probability",
                    "lethal_probability", "has_uncompiled_tier3_cards",
                }
                risk_by_line = {}
                for raw_line_id, raw_anchor in raw_risk_by_line.items():
                    if not isinstance(raw_anchor, dict) or set(raw_anchor) != required_risk_fields:
                        raise ValueError("each risk_by_line anchor must have the required fields")
                    if str(int(raw_line_id)) != raw_line_id:
                        raise ValueError("invalid risk line ID")
                    risk_by_line[int(raw_line_id)] = SolverAnchor(**raw_anchor)
            use_kb = request.get("kb_context", False)
            if not isinstance(use_kb, bool):
                raise ValueError("kb_context must be a boolean")
            threat_penalties = request.get("threat_penalty_by_line")
            threat_matrix = None
            if threat_penalties is not None:
                if not isinstance(threat_penalties, dict) or not isinstance(threat_penalties.get("posterior"), dict):
                    raise ValueError("threat_penalty_by_line must include a posterior and threat profiles")
                raw_posterior = threat_penalties["posterior"]
                if set(raw_posterior) != {"probabilities", "observation_count"}:
                    raise ValueError("posterior must contain probabilities and observation_count")
                posterior = DeckPosterior(
                    probabilities=raw_posterior["probabilities"],
                    observation_count=raw_posterior["observation_count"],
                )
                raw_profiles = threat_penalties.get("profiles")
                if not isinstance(raw_profiles, list):
                    raise ValueError("threat profiles must be a list")
                profiles = []
                for profile in raw_profiles:
                    if not isinstance(profile, dict) or set(profile) != {"archetype", "threats"} or not isinstance(profile["threats"], dict):
                        raise ValueError("each threat profile must contain archetype and threat mapping")
                    profiles.append(ThreatProfile(profile["archetype"], profile["threats"]))
                threat_matrix = build_threat_matrix(posterior, profiles)
                raw_weights = threat_penalties.get("weights_by_line")
                if not isinstance(raw_weights, dict):
                    raise ValueError("threat weights_by_line must be an object")
                threat_weights_by_line = {}
                for line_id, weights in raw_weights.items():
                    if not isinstance(weights, dict):
                        raise ValueError("each candidate threat weight must be a mapping")
                    threat_weights_by_line[int(line_id)] = weights
            else:
                threat_weights_by_line = None
            payload = request.get("state", {})
            ticket, state = begin_analysis(adapter, mode_adapter, payload, request.get("analysis_request_id"))
            db = get_store()
            bindings = db.llm_bindings()

            def context() -> tuple[str, ...]:
                target = router.endpoints.get(endpoint)
                if target and not (target.base_url.startswith("mock://") or _is_loopback_url(target.base_url)):
                    return ()
                try:
                    return retrieve_kb_context(db, state)
                except (sqlite3.Error, ValueError, TypeError, AttributeError):
                    # A stale or unavailable optional KB must not block engine candidates.
                    return ()

            scene_summary = public_scene(state)
            unknown_ids = {
                card.card_id for card in (*state.hand, *state.board, *state.opponent_board)
                if card.coverage.value != "exact"
                and card.card_id.strip().upper() not in {"", "UNKNOWN", "?", "UNKNOWN_CARD"}
            }
            try:
                card_rows = db.get_public_cards_by_ids(unknown_ids)
                unknown_card_texts = {
                    card_id: " | ".join(
                        "" if (value := card_rows[card_id].get(key)) is None else str(value)
                        for key in ("name", "text", "cost", "card_type", "attack", "health")
                    ).strip(" |")
                    for card_id in sorted(unknown_ids)
                    if card_id in card_rows
                }
            except (sqlite3.Error, ValueError, TypeError, AttributeError):
                unknown_card_texts = {}

            endpoint = str(request.get("endpoint") or bindings.get("local_endpoint") or "llama-local")
            routes = plan_routes(state, str(request.get("strategy", "节奏")), max_routes=top_k)
            ticket.require_routes(routes)
            observed = None
            threat_diagnostics = None
            if ticket.live and risk_by_line is None and threat_matrix is None:
                evidence = adapter.live_evidence
                observed, threat_diagnostics = assess_threats(
                    db, adapter.opponent_evidence(), adapter.public_opponent_deck_size,
                    get_database_path().with_name("threat_decks.json"),
                    {} if evidence.invalid else evidence.metadata,
                )
            if risk_by_line is None:
                if tier3_card_ids or observed:
                    risk_by_line = evaluate_routes_with_cvar(
                        state,
                        routes,
                        tier3_card_ids=tier3_card_ids,
                        compiled_card_ids=compiled_card_ids,
                        threat_matrix=observed,
                    )
                else:
                    risk_by_line = evaluate_routes_with_cvar(state, routes)
            result = await gate_and_rerank(
                state,
                routes,
                router,
                endpoint,
                risk_by_line=risk_by_line,
                risk_anchor_source="injected" if raw_risk_by_line is not None else "cvar",
                tier3_card_ids=tier3_card_ids,
                compiled_card_ids=compiled_card_ids,
                delta_close=delta_close,
                top_k=top_k,
                timeout=timeout,
                threat_matrix=threat_matrix,
                threat_weights_by_line=threat_weights_by_line,
                kb_context=context if use_kb else (),
                unknown_card_texts=unknown_card_texts,
                scene_summary=scene_summary,
            )
        except (TypeError, ValueError, OverflowError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        selected = result["chosen_line_id"]
        chosen_actions = [action.description for action in routes[selected].actions] if 0 <= selected < len(routes) else []
        anchors_summary = {
            line_id: {
                "j_risk": anchor.j_risk,
                "cvar": anchor.cvar,
                "mean_value": anchor.mean_value,
                "has_uncompiled_tier3_cards": anchor.has_uncompiled_tier3_cards,
                "risk_anchor_source": "injected" if raw_risk_by_line is not None else "cvar",
            }
            for line_id, anchor in (risk_by_line or {}).items()
        }
        coverages = [
            _candidate_coverage(state, route, (risk_by_line or {}).get(index), tier3_card_ids, compiled_card_ids)
            for index, route in enumerate(routes)
        ]
        candidate_coverage = coverages[selected].value
        metrics = [
            route.metrics(coverages[index], verified=(index == selected and result.get("gate") == "gate1"
                                                      and chosen_actions == result.get("lethal_actions")))
            for index, route in enumerate(routes)
        ]
        result["candidate_coverage"] = candidate_coverage
        stamp = ticket.finish(adapter)
        alerts = list(result.get("threat_alerts") or [])
        explanation = explain_threats(observed) if observed and result.get("gate") != "gate1" else []
        result["threat_explanation"] = explanation
        if ticket.live:
            result["live_evidence"] = state.live_evidence
            if threat_diagnostics is not None:
                result["threat_diagnostics"] = threat_diagnostics
            adapter.last_gated_summary = {
                **stamp, "match_id": state.match_id,
                "candidate_coverage": candidate_coverage,
                "gate3": {"status": result.get("gate", "not_run"), "reranked": result.get("gate") == "gate3"},
                "threat_alerts": alerts,
                "threat_explanation": explanation,
            }
        return {
            **result, **stamp, "threat_alerts": alerts,
            "chosen_actions": chosen_actions,
            "lethal_actions": result.get("lethal_actions", []),
            "routes": [
                {
                    "line_id": index,
                    "label": route.display_label(metrics[index]["lethal_verified"]),
                    "score": route.score,
                    **metrics[index],
                    "lethal_probability": float(metrics[index]["lethal_verified"]),
                    "die_next_turn_probability": route.die_next_turn_probability,
                    "risk": anchors_summary.get(index),
                    "actions": [action.description for action in route.actions],
                    "action_details": [action.public_dict() for action in route.actions],
                }
                for index, route in enumerate(routes)
            ],
        }


    @app.post("/api/summaries/mulligan/{request_id}", dependencies=[coach])
    async def submit_mulligan_summary(request_id: str, request: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            prompt = mulligan_summary_request(
                profession=str(request.get("profession", "")),
                hand_size=request.get("hand_size"),
                notes=str(request.get("notes", "")),
            )
            summaries.submit(request_id, prompt)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"request_id": request_id, **summaries.get_status(request_id)}


    @app.post("/api/matches/{match_id}/summary", dependencies=[coach])
    async def submit_post_game_summary(match_id: str, request: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            prompt = post_game_summary_request(
                result=str(request.get("result", "")),
                turns=request.get("turns"),
                notes=str(request.get("notes", "")),
            )
            summaries.submit(f"post-game:{match_id}", prompt)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        request_id = f"post-game:{match_id}"
        return {"request_id": request_id, **summaries.get_status(request_id)}


    @app.get("/api/summaries/{request_id}", dependencies=[coach])
    async def get_summary_status(request_id: str) -> dict[str, Any]:
        return {"request_id": request_id, **summaries.get_status(request_id)}


    @app.post("/api/matches/{match_id}/review", dependencies=[coach])
    async def game_over_review(match_id: str, request: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            state = state_from_payload(request.get("state", {}))
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail="Incomplete or invalid match state") from exc
        state.match_id = match_id
        result = await review_game_over(get_store(), state, float(request.get("expected_win_probability", 0.5)), str(request.get("result", "unknown")))
        return result

    @app.get("/api/matches")
    async def match_history(deck_id: str | None = None, limit: int = 20) -> dict[str, Any]:
        matches = get_store().match_history(deck_id, max(1, min(limit, 100)))
        return {"matches": matches, "returned": len(matches)}

    @app.get("/api/strategy/weights")
    async def get_strategy_weights(strategy: str | None = None, version: int | None = None) -> dict[str, Any]:
        db: KnowledgeStore = get_store()
        if strategy is None:
            rows = db.connection.execute("SELECT strategy, weights, version FROM strategy_weights ORDER BY strategy").fetchall()
            return {"weights": {row["strategy"]: json.loads(row["weights"]) for row in rows}, "versions": {row["strategy"]: row["version"] for row in rows}}
        weights = db.strategy_weights(strategy, version)
        if weights is None:
            raise HTTPException(status_code=404, detail="策略权重不存在")
        return {"strategy": strategy, "version": version, "weights": weights}

    @app.post("/api/strategy/weights/{strategy}/tune")
    async def tune_strategy_weights(strategy: str, request: dict[str, Any] = Body(...)) -> dict[str, Any]:
        weights = request.get("weights")
        if not isinstance(weights, dict) or not all(isinstance(value, (int, float)) for value in weights.values()):
            raise HTTPException(status_code=422, detail="weights 必须为数字映射")
        version = get_store().tune_strategy_weights(strategy, weights, str(request.get("source", "manual")))
        return {"strategy": strategy, "version": version, "weights": weights}

    @app.post("/api/strategy/weights/{strategy}/learn")
    async def learn_strategy_weights(strategy: str, request: dict[str, Any] = Body(...)) -> dict[str, Any]:
        base = request.get("base", {})
        if not isinstance(base, dict) or not all(isinstance(value, (int, float)) for value in base.values()):
            raise HTTPException(status_code=422, detail="base 必须为数字映射")
        version = get_store().learn_strategy_weights(strategy, base)
        return {"strategy": strategy, "version": version, "weights": get_store().strategy_weights(strategy)}

    @app.post("/api/strategy/weights/{strategy}/restore/{version}")
    async def restore_strategy_weights(strategy: str, version: int) -> dict[str, Any]:
        if not get_store().restore_strategy_weights(strategy, version):
            raise HTTPException(status_code=404, detail="策略权重版本不存在")
        return {"strategy": strategy, "version": version, "weights": get_store().strategy_weights(strategy)}

    @app.get("/api/vision/pipelines")
    async def vision_pipelines() -> dict[str, Any]:
        from app.vision import list_pipelines
        return list_pipelines()

    @app.post("/api/vision/reload")
    async def vision_reload() -> dict[str, Any]:
        from app.vision import reload_pipelines
        try:
            return reload_pipelines()
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/arena/identify")
    async def identify_arena(request: dict[str, Any] = Body(...)) -> dict[str, Any]:
        from app.arena.vision import recognize_screenshot
        try:
            result = recognize_screenshot(request.get("image"), get_store())
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"cards": result}

    @app.get("/api/arena/fuzzy")
    async def fuzzy_arena(q: str, roi: str = "center", limit: int = 10) -> dict[str, Any]:
        if roi not in {"left", "center", "right"}:
            raise HTTPException(status_code=422, detail="roi 必须为 left、center 或 right")
        db: KnowledgeStore = get_store()
        cards = db.search_cards(q, max(1, min(limit, 100)))
        return {"cards": cards, "returned": len(cards), "roi": roi}

    @app.get("/api/arena/tiers")
    async def arena_tiers() -> dict[str, Any]:
        return {"scores": get_store().arena_tier_scores()}

    @app.post("/api/packs/scan-roi")
    async def scan_pack_roi(request: dict[str, Any] = Body(...)) -> dict[str, Any]:
        from app.arena.vision import _image_from_input
        from app.vision import run_pipeline
        try:
            image = _image_from_input(request["image"])
            result = run_pipeline("pack_opening", image)
        except (KeyError, TypeError, ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"pipeline": "pack_opening", "candidates": result["results"]}

    @app.get("/api/packs/types")
    async def pack_types() -> dict[str, Any]:
        from app.packs import PackReader
        try:
            return {"types": PackReader(get_store().connection).types()}
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail="无法读取卡包类型") from exc

    @app.post("/api/packs/types")
    async def add_pack_type(request: dict[str, Any] = Body(...)) -> dict[str, Any]:
        from app.packs import PackStore
        try:
            return PackStore(get_store().connection).add_type(request)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/packs/open")
    async def open_pack(request: dict[str, Any] = Body(...)) -> dict[str, Any]:
        from app.packs import PackStore
        try:
            return PackStore(get_store().connection).open(str(request["pack_type_id"]), request["pulls"], request.get("opened_at"))
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.delete("/api/packs/open/{opening_id}")
    async def delete_pack(opening_id: int) -> dict[str, Any]:
        from app.packs import PackStore
        if not PackStore(get_store().connection).delete(opening_id):
            raise HTTPException(status_code=404, detail="开包记录不存在")
        return {"id": opening_id, "deleted": True}

    @app.post("/api/packs/calibrate")
    async def calibrate_packs(request: dict[str, Any] = Body(...)) -> dict[str, Any]:
        from app.packs import PackStore
        try:
            return PackStore(get_store().connection).calibrate(str(request["pack_type_id"]), str(request["finish"]), str(request["rarity"]), int(request["offset"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/packs/stats")
    async def packs_stats(pack_type_id: str | None = None) -> dict[str, Any]:
        from app.packs import PackReader
        try:
            return PackReader(get_store().connection).stats(pack_type_id)
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail="无法读取卡包统计") from exc
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.websocket("/ws/knowledge")
    async def knowledge_events(websocket: WebSocket) -> None:
        await websocket.accept()
        try:
            await websocket.send_json({"type": "knowledge", "cards": get_store().connection.execute("SELECT COUNT(*) FROM cards").fetchone()[0], "mode": mode_adapter.state.mode})
            while True:
                message = await websocket.receive_json()
                query = str(message.get("q", ""))
                await websocket.send_json({"type": "search", "cards": get_store().search_cards(query, int(message.get("limit", 20)))})
        except (WebSocketDisconnect, RuntimeError):
            return


def begin_analysis(adapter: StreamingStateAdapter, modes: LogModeAdapter, payload: dict[str, Any],
                   request_id: str | None) -> tuple[AnalysisTicket, GameState]:
    try:
        ticket = AnalysisTicket.begin(adapter, payload, request_id)
        if ticket.live:
            state = ticket.live_copy(adapter)
            state.game_mode = modes.state.mode
            state.ranked_deck_id = modes.state.decks.ranked_deck_id
        else:
            state = state_from_payload(payload)
            if not can_act(state):
                raise ValueError("局面已结束或当前无法确认己方行动")
        return ticket, state
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def state_from_payload(payload: dict[str, Any]) -> GameState:
    if not isinstance(payload, dict):
        raise ValueError("state must be an object")

    def ids(zone: str) -> list[str]:
        values = payload.get(zone, [])
        if not isinstance(values, list) or not all(isinstance(card, str) for card in values):
            raise ValueError(f"{zone} must be an array of card IDs")
        return list(values)

    instances: set[str] = set()

    def cards(zone: str) -> list[Card]:
        items = payload.get(zone, [])
        if not isinstance(items, list):
            raise ValueError("expected a card array")
        result: list[Card] = []
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("expected a card object")
            card = card_from_payload(item)
            if card.instance_id is not None:
                if card.instance_id in instances:
                    raise ValueError("duplicate instance_id")
                instances.add(card.instance_id)
            result.append(card)
        return result

    return GameState(
        turn=int(payload.get("turn", 1)),
        mana=int(payload.get("mana", 1)),
        hero_health=int(payload.get("hero_health", 30)),
        opponent_health=int(payload.get("opponent_health", 30)),
        current_player=payload.get("current_player", "me"),
        game_over=bool(payload.get("game_over", False)),
        game_mode=str(payload.get("game_mode", "unknown")),
        ranked_deck_id=payload.get("ranked_deck_id"),
        fatigue=int(payload.get("fatigue", 0)),
        max_mana=int(payload["max_mana"]) if payload.get("max_mana") is not None else None,
        secrets=ids("secrets"),
        played_cards=ids("played_cards"),
        own_played_cards=ids("own_played_cards"),
        opponent_played_cards=ids("opponent_played_cards"),
        own_drawn_cards=ids("own_drawn_cards"),
        hero_armor=int(payload.get("hero_armor", 0)),
        opponent_armor=int(payload.get("opponent_armor", 0)),
        hero_weapon_attack=int(payload.get("hero_weapon_attack", 0)),
        hero_weapon_durability=int(payload.get("hero_weapon_durability", 0)),
        opponent_weapon_attack=int(payload.get("opponent_weapon_attack", 0)),
        opponent_weapon_durability=int(payload.get("opponent_weapon_durability", 0)),
        hero_can_attack=bool(payload.get("hero_can_attack", True)),
        hero_attacks_remaining=int(payload.get("hero_attacks_remaining", 1)),
        hand=cards("hand"),
        board=cards("board"),
        opponent_board=cards("opponent_board"),
        deck=cards("deck"),
        deck_size=int(payload.get("deck_size", 30)),
        opponent_deck_size=int(payload.get("opponent_deck_size", 30)),
        hero_power_available=bool(payload.get("hero_power_available", False)),
        hero_power_cost=int(payload.get("hero_power_cost", 2)),
        hero_power_damage=int(payload.get("hero_power_damage", 0)),
        match_id=str(payload.get("match_id")) if payload.get("match_id") is not None else None,
        my_hero_attack=int(payload.get("my_hero_attack", 0)),
        opponent_hero_attack=int(payload.get("opponent_hero_attack", 0)),
    )
