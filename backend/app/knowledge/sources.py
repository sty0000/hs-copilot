from __future__ import annotations

from typing import Any, Protocol


class KnowledgeSourceAdapter(Protocol):
    """远程知识源契约；调用方提供网络访问，本模块不主动联网。"""

    def fetch_archetypes(self, patch: str) -> dict[str, dict[str, Any]]: ...

    def fetch_arena_scores(self, patch: str) -> list[dict[str, Any]]: ...


class OfflineKnowledgeSource:
    def fetch_archetypes(self, patch: str) -> dict[str, dict[str, Any]]:
        return {}

    def fetch_arena_scores(self, patch: str) -> list[dict[str, Any]]:
        return []


def sync_remote_source(store: Any, source: KnowledgeSourceAdapter, patch: str) -> dict[str, int]:
    archetypes = source.fetch_archetypes(patch)
    scores = source.fetch_arena_scores(patch)
    for name, payload in archetypes.items():
        store.upsert_archetype(name, payload)
    for item in scores:
        store.set_arena_tier_score(str(item["card_id"]), float(item["score"]), patch)
    return {"archetypes": len(archetypes), "arena_scores": len(scores)}
