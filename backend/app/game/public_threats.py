"""One-draw proxies from local deck lists and public opponent plays only."""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from pathlib import Path

from .bayesian_threats import ThreatMatrix, ThreatProfile, build_threat_matrix, posterior_from_observations


# Explicit effects only. In particular, minion-only damage is not burn.
FACE = {"CS2_029", "CS2_024", "EX1_238", "CS2_075", "EX1_539"}
CLEAR = {"CS2_093", "CS2_032", "EX1_400", "CS2_062", "EX1_312", "CS1_112"}


def _category(cid: str, row: dict) -> str:
    base = cid.removeprefix("CORE_")
    if base in FACE:
        return "face"
    if base in CLEAR:
        return "clear"
    if row.get("card_type") == "MINION":
        return "develop"
    return "none"


def _lists(store, path: Path):
    rows = list(store.archetypes().items())
    if path.is_file() and path.stat().st_size <= 256_000:
        try:
            extra = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(extra, list):
                rows.extend((row.get("name"), row) for row in extra if isinstance(row, dict))
        except (OSError, ValueError, RecursionError):
            pass
    unique = set()
    for name, row in rows:
        ids = row.get("cards") if isinstance(row, dict) else None
        if (not isinstance(ids, list) or len(ids) not in (30, 40)
                or not all(type(key) is int and 0 < key < 2**31 for key in ids)):
            continue
        key = tuple(sorted(ids))
        if key in unique:
            continue
        unique.add(key)
        cards = store.resolve_deck_ids(ids)
        if len(cards) == len(ids) and all(cards):
            label = name.strip() if isinstance(name, str) else ""
            # Keep source URLs, generated keys and arbitrary titles out of the summary.
            if not label or label.startswith("bilibili-") or not label.isalnum() or len(label) > 10:
                label = "本地样本"
            yield label, Counter(cards)


def public_threats(store, observations: tuple[str, ...], deck_size: int, path: Path) -> ThreatMatrix | None:
    """Compare only compatible lists, preserving copy counts and a neutral remainder."""
    if not observations or deck_size <= 0:
        return None
    seen = Counter(observations)
    try:
        lists = [(name, deck) for name, deck in _lists(store, path) if seen <= deck and deck != seen]
        if not lists:
            return None
        rows = store.get_public_cards_by_ids({cid for _, deck in lists for cid in deck})
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError, RecursionError):
        return None
    prototypes = {f"{i}:{name}": deck for i, (name, deck) in enumerate(lists)}
    profiles = []
    for name, deck in prototypes.items():
        remaining = deck - seen
        counts = Counter()
        for cid, copies in remaining.items():
            counts[_category(cid, rows.get(cid, {}))] += copies
        profiles.append(ThreatProfile(name, {key: counts[key] / remaining.total()
                                             for key in ("face", "clear", "develop", "none")}))
    posterior = posterior_from_observations(prototypes, observations)
    matrix = build_threat_matrix(posterior, profiles)
    return matrix if any(e.probability > 0 and e.threat != "none" for e in matrix.estimates) else None


def explain_threats(matrix: ThreatMatrix) -> list[str]:
    p = {e.threat: e.probability for e in matrix.estimates}
    mass = Counter()
    for key, weight in matrix.posterior.probabilities.items():
        mass[key.partition(":")[2]] += weight
    label, weight = mass.most_common(1)[0]
    count = len(matrix.posterior.probabilities)
    leader = f" · {label}权重 {weight:.0%}" if label != "本地样本" and weight > 0.5 and len(mass) > 1 else ""
    return [
        f"对手公开 {matrix.posterior.observation_count} 张 · 匹配 {count} 套{leader}",
        f"下抽估计 · 直伤 {p['face']:.0%} · 群伤 {p['clear']:.0%} · 随从 {p['develop']:.0%}",
    ]
