"""One-draw proxies from local deck lists and public opponent plays only."""
from __future__ import annotations

import json
import re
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


def _build(value) -> int | None:
    if type(value) is int:
        return value if 0 < value < 10**9 else None
    if isinstance(value, str) and re.fullmatch("[1-9][0-9]{0,8}", value):
        return int(value)
    return None


def _format(value) -> str | None:
    if type(value) not in (str, int):
        return None
    return {"1": "wild", "2": "standard", "wild": "wild", "standard": "standard"}.get(str(value).lower())


def _optional_rows(path: Path, report: dict) -> list:
    try:
        if not path.is_file():
            return []
        with path.open("rb") as handle:
            payload = handle.read(256_001)
        extra = json.loads(payload.decode("utf-8-sig")) if len(payload) <= 256_000 else None
        if isinstance(extra, list):
            return extra
    except (OSError, ValueError, RecursionError):
        pass
    report["invalid"] += 1
    return []


def _lists(store, path: Path | None, report: dict):
    rows = [(name, row) for name, row in store.archetypes().items() if isinstance(row, dict) and "cards" in row]
    if path is not None:
        rows.extend((row.get("name") if isinstance(row, dict) else None, row) for row in _optional_rows(path, report))
    unique = {}
    for name, row in rows:
        ids = row.get("cards") if isinstance(row, dict) else None
        if (not isinstance(ids, list) or len(ids) not in (30, 40)
                or not all(type(key) is int and 0 < key < 2**31 for key in ids)
                or max(Counter(ids).values()) > 2):
            report["invalid"] += 1
            continue
        report["sizes"][str(len(ids))] += 1
        # Scope first. A stale duplicate must never shadow a current list.
        if (_build(row.get("build", row.get("patch"))) != report["build"]
                or ("patch" in row and _build(row["patch"]) != report["build"])
                or _format(row.get("format")) != report["format"]
                or ("game_type" in row and row["game_type"] != report["game_type"])):
            report["outdated"] += 1
            continue
        key = tuple(sorted(ids))
        if key in unique:
            report["duplicates"] += 1
            continue
        unique[key] = name
    matches = store.deck_id_matches(key for ids in unique for key in ids)
    for ids, name in unique.items():
        cards = []
        for key in ids:
            values = matches[key]
            if len(values) == 1 and values[0]:
                report["mapped"] += 1
                cards.append(values[0])
            else:
                report["ambiguous" if len(values) > 1 else "missing"] += 1
        if len(cards) == len(ids) and all(cards):
            label = name.strip() if isinstance(name, str) else ""
            # Keep source URLs, generated keys and arbitrary titles out of the summary.
            if not label or label.startswith("bilibili-") or not label.isalnum() or len(label) > 10:
                label = "本地样本"
            yield label, Counter(cards)


def assess_threats(store, observations: tuple[str, ...], deck_size: int | None, path: Path | None,
                   metadata: dict) -> tuple[ThreatMatrix | None, dict]:
    """Report aggregate sample health without returning any deck rows or private labels."""
    mode = metadata.get("GameType")
    report = {
        "build": _build(metadata.get("BuildNumber")),
        "format": {"FT_STANDARD": "standard", "FT_WILD": "wild"}.get(metadata.get("FormatType")),
        "game_type": mode if mode in ("GT_RANKED", "GT_CASUAL", "GT_VS_AI") else None,
        "sizes": {"30": 0, "40": 0}, "invalid": 0, "outdated": 0, "duplicates": 0,
        "mapped": 0, "missing": 0, "ambiguous": 0, "mapping_rate": None,
        "usable": 0, "candidates": 0, "observations": len(observations),
    }
    if not all(report[field] for field in ("build", "format", "game_type")):
        return None, dict(report, status="missing_context")
    if not observations:
        return None, dict(report, status="no_evidence")
    if deck_size is None:
        return None, dict(report, status="unknown_deck_size")
    if deck_size <= 0:
        return None, dict(report, status="empty_deck")
    seen = Counter(observations)
    try:
        available = list(_lists(store, path, report))
        total = report["mapped"] + report["missing"] + report["ambiguous"]
        report["mapping_rate"] = report["mapped"] / total if total else None
        report["usable"] = len(available)
        if not available:
            return None, dict(report, status="no_samples")
        lists = [(name, deck) for name, deck in available if seen <= deck and deck != seen]
        report["candidates"] = len(lists)
        if not lists:
            return None, dict(report, status="no_match")
        ids = {cid for _, deck in lists for cid in deck}
        rows = store.get_public_cards_by_ids(ids)
        if rows.keys() != ids:
            return None, dict(report, status="unavailable")
        matrix = _matrix(lists, observations, rows)
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError, RecursionError):
        return None, dict(report, status="unavailable")
    return matrix, dict(report, status="active" if matrix else "no_signal")


def _matrix(lists, observations, rows):
    seen = Counter(observations)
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
