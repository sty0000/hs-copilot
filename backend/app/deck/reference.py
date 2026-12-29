"""One-match, tracker-only reference. Never substitute a pasted list for log evidence."""
from __future__ import annotations

import json

from fastapi import FastAPI, HTTPException, Request, Response

from app.knowledge.engine import public_card_label

from .preview import _parse


def _blocked(adapter) -> str | None:
    if not adapter.tracker_only:
        return "请先开启纯记牌模式"
    if adapter.state.game_over:
        return "本局已结束"
    if not adapter.reference_ready:
        return "等待日志同步、确认己方牌库和换牌结束"
    if adapter.instances.unknown_original:
        return "变形前的牌名未知，暂停手选估算"
    if adapter.instances.unknown_transfer:
        return "转手的牌尚未确认，核实后恢复手选估算"
    return None


def _project(adapter, store, reference) -> list[dict]:
    dbfs, ids = zip(*reference)
    if store.resolve_deck_ids(list(dbfs)) != list(ids):
        raise ValueError("主牌映射缺失、冲突或已改变，请核对卡库后重新选择")
    counts, consistent = adapter.instances.remaining(list(ids))
    if not consistent or sum(counts.values()) != adapter.public_deck_size or sum(counts.values()) > 100:
        raise ValueError("套牌与本局的已知卡牌或数量不符，或记录不完整")
    faces = store.get_card_labels(counts)
    cards = []
    for cid, n in sorted(counts.items()):
        face = faces.get(cid, {})
        label = public_card_label(face.get("name") or cid, face.get("cost"), face.get("card_type"))
        cards.append({"card_id": cid, "remaining": n, **label})
    return cards


async def _change(request: Request) -> dict:
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 2048:
            raise HTTPException(413, "请求过长")
        raw.extend(chunk)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        data = None
    if (not isinstance(data, dict) or set(data) != {"service_id", "state_revision", "deckstring"}
            or type(data["state_revision"]) is not int or not isinstance(data["service_id"], str)
            or (data["deckstring"] is not None and not isinstance(data["deckstring"], str))):
        raise HTTPException(422, "请选择有效的本局套牌")
    return data


def add_reference_routes(app: FastAPI, adapter, get_store) -> None:
    @app.get("/api/tracker/reference")
    @app.post("/api/tracker/reference")
    async def reference(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        if (request.headers.get("x-local-reference") != "local" or
                request.headers.get("origin") not in (None, "http://127.0.0.1:5173", "http://localhost:5173")):
            raise HTTPException(403, "请从本机控制台选择套牌")
        change = await _change(request) if request.method == "POST" else None
        # All reads and updates below are synchronous, including the revision
        # comparison. A reset advances state_revision even if match_id is reused.
        revision = adapter.sync_revision()
        service_id = request.app.state.service_id
        reason = _blocked(adapter)
        cards = []
        if change is not None:
            if change["service_id"] != service_id or change["state_revision"] != revision:
                raise HTTPException(409, "局面已变化，请重新确认")
            code = change["deckstring"]
            if code is None:
                adapter.manual_reference = ()
            else:
                if reason:
                    raise HTTPException(409, reason)
                try:
                    _, _, main, _ = _parse(code)
                    dbfs = list(main.elements())
                    store = get_store()
                    ids = store.resolve_deck_ids(dbfs)
                    if len(ids) != len(dbfs):
                        raise ValueError("主牌映射缺失或有冲突，请先核对本机卡库")
                    candidate = tuple(zip(dbfs, ids))
                    cards = _project(adapter, store, candidate)
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from None
                adapter.manual_reference = candidate
            revision = adapter.sync_revision()
        elif adapter.manual_reference and not reason:
            try:
                cards = _project(adapter, get_store(), adapter.manual_reference)
            except ValueError as exc:
                reason = str(exc)
        return {"service_id": service_id, "state_revision": revision, "turn": adapter.state.turn,
                "active": bool(adapter.manual_reference), "eligible": not reason,
                "reason": reason, "cards": cards}
