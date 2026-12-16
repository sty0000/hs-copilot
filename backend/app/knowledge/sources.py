from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Iterator, Protocol

from app.deck import decode_deckstring


class KnowledgeSourceAdapter(Protocol):
    """远程知识源契约；调用方提供网络访问，本模块不主动联网。"""

    def fetch_archetypes(self, patch: str) -> dict[str, dict[str, Any]]: ...

    def fetch_arena_scores(self, patch: str) -> list[dict[str, Any]]: ...


class OfflineKnowledgeSource:
    def fetch_archetypes(self, patch: str) -> dict[str, dict[str, Any]]:
        return {}

    def fetch_arena_scores(self, patch: str) -> list[dict[str, Any]]:
        return []


def _rows(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ValueError("expected an array of JSON objects")
    return value


def _tier1_videos(data: Any) -> Iterator[dict[str, Any]]:
    # A full screener report contains more videos than each UP's three representatives.
    if isinstance(data, dict) and "videos" in data:
        from app.training.bilibili_screener import classify_video, offline_metadata

        for video in offline_metadata(data).videos:
            if classify_video(video) == "tier1_teaching":
                yield {"bvid": video.bvid, "title": video.title, "verified_deckstrings": video.verified_deckstrings}
        return
    if isinstance(data, dict) and "candidates" in data:
        for candidate in _rows(data["candidates"]):
            yield from _tier1_videos(candidate.get("representative_videos", []))
        return
    for row in _rows(data.get("decks") if isinstance(data, dict) else data):
        if row.get("tier") == "tier1_teaching":
            yield row


class JsonDeckKnowledgeSource:
    """Explicit local file source. Only sync_remote_source writes to a caller-selected store.

    decks_path accepts a Bilibili screener report or Tier 1 video rows with
    verified_deckstrings (or a single deckstring). arena_path accepts a card_id
    to score map, an array of card_id/score rows, or the arena tiers response.
    """

    def __init__(self, decks_path: str | Path | None = None, arena_path: str | Path | None = None) -> None:
        self.decks_path = Path(decks_path) if decks_path is not None else None
        self.arena_path = Path(arena_path) if arena_path is not None else None

    def fetch_archetypes(self, patch: str) -> dict[str, dict[str, Any]]:
        if self.decks_path is None:
            return {}
        from app.training.bilibili_screener import extract_verified_deckstrings

        data = json.loads(self.decks_path.read_text(encoding="utf-8-sig"))
        result = {}
        for row in _tier1_videos(data):
            codes = row.get("verified_deckstrings", [row["deckstring"]] if "deckstring" in row else [])
            if not isinstance(codes, (list, tuple)):
                raise ValueError("expected verified_deckstrings array")
            for code in codes:
                # Recheck the full string, including the screener's pre-expansion size/count bounds.
                if not isinstance(code, str) or extract_verified_deckstrings(code) != (code,):
                    raise ValueError("invalid Tier 1 deckstring")
                deck = decode_deckstring(code)
                key = "bilibili-" + hashlib.sha256(code.encode("ascii")).hexdigest()[:16]
                result.setdefault(key, {
                    "signature": sorted({str(card) for card in deck.cards}),
                    "cards": deck.cards, "heroes": deck.heroes, "format": deck.format,
                    "source": "bilibili", "bvid": str(row.get("bvid", "")), "patch": patch,
                    "title": str(row.get("title") or row.get("name") or key)[:100],
                })
        return result

    def fetch_arena_scores(self, patch: str) -> list[dict[str, Any]]:
        if self.arena_path is None:
            return []
        data = json.loads(self.arena_path.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            data = data.get("scores", data)
        if isinstance(data, dict):
            data = [{"card_id": key, "score": value} for key, value in data.items()]
        scores = {}
        for row in _rows(data):
            card_id, score = row.get("card_id"), row.get("score")
            if not isinstance(card_id, str) or not card_id.strip() or card_id.strip() in scores:
                raise ValueError("expected a non-empty unique arena card_id")
            if type(score) not in (float, int) or not -sys.float_info.max <= score <= sys.float_info.max:
                raise ValueError("expected a finite numeric arena score")
            scores[card_id.strip()] = float(score)
        return [{"card_id": key, "score": value} for key, value in scores.items()]


def sync_remote_source(store: Any, source: KnowledgeSourceAdapter, patch: str) -> dict[str, int]:
    archetypes = source.fetch_archetypes(patch)
    scores = source.fetch_arena_scores(patch)
    for name, payload in archetypes.items():
        store.upsert_archetype(name, payload)
    for item in scores:
        store.set_arena_tier_score(str(item["card_id"]), float(item["score"]), patch)
    return {"archetypes": len(archetypes), "arena_scores": len(scores)}
