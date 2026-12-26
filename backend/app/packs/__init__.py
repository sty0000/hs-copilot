from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any


# The defaults are configurable estimates, not a source of live game data.  Each
# expansion/type can override them through POST /api/packs/types.
DEFAULT_PACK_TYPES = (
    {
        "id": "standard", "name": "标准卡包", "legendary_mean": 20.0,
        "legendary_hard": 40, "epic_mean": 5.0, "epic_hard": 10,
        "first_10_legendary": True, "golden_pack_policy": "mixed",
    },
    {
        "id": "golden", "name": "金色卡包", "legendary_mean": 20.0,
        "legendary_hard": 40, "epic_mean": 5.0, "epic_hard": 10,
        "first_10_legendary": False, "golden_pack_policy": "all_golden",
    },
)
TRACKS = ("epic", "legendary")
FINISHES = ("normal", "golden")
VALID_RARITIES = {"common", "rare", "epic", "legendary", "signature"}
DUST = {
    "normal": {"common": 5, "rare": 20, "epic": 100, "legendary": 400, "signature": 0},
    "golden": {"common": 50, "rare": 100, "epic": 400, "legendary": 1600, "signature": 0},
}


def _utc(value: str | None) -> str:
    if value is None:
        return datetime.now(timezone.utc).isoformat()
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("opened_at 必须为 ISO 时间") from exc
    return (parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)).isoformat()


@lru_cache(maxsize=128)
def _gamma(mean: float, hard: int) -> float:
    """Solve gamma for h=p0+(1-p0)*(k/(N-1))**gamma with E[interval]=mean."""
    p0 = 1.0 / hard
    lo, hi = 0.001, 128.0
    for _ in range(64):
        gamma = (lo + hi) / 2
        survival = 1.0
        interval = 0.0
        for k in range(hard):
            chance = 1.0 if k == hard - 1 else p0 + (1 - p0) * (k / max(1, hard - 1)) ** gamma
            interval += survival
            survival *= 1 - chance
        # Larger gamma suppresses the ramp for longer and increases the interval.
        if interval < mean:
            lo = gamma
        else:
            hi = gamma
    return (lo + hi) / 2


def _hazard(mean: float, hard: int, offset: int, *, first_ten: bool = False, openings: int = 0) -> float:
    """Conditional chance h=p0+(1-p0)*(k/(N-1))**gamma, mean-calibrated."""
    if first_ten and openings < 10:
        return 1.0 / max(1, 10 - openings)
    if offset >= hard - 1:
        return 1.0
    p0 = 1.0 / hard
    return min(1.0, p0 + (1 - p0) * (offset / max(1, hard - 1)) ** _gamma(mean, hard))


def _future_probability(mean: float, hard: int, offset: int, count: int, *, first_ten: bool, openings: int) -> float:
    survival = 1.0
    for index in range(count):
        chance = _hazard(mean, hard, offset + index, first_ten=first_ten, openings=openings + index)
        survival *= 1 - chance
        if chance == 1.0:
            break
    return 1 - survival


class PackReader:
    """Read pack history without initializing, migrating or committing the shared database."""

    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection

    def _rows(self, table: str, query: str, args: tuple = ()) -> list[sqlite3.Row]:
        cursor = self.connection.cursor()
        cursor.row_factory = sqlite3.Row
        if not cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            return []
        return cursor.execute(query, args).fetchall()

    @staticmethod
    def _config(item: dict[str, Any]) -> dict[str, Any]:
        config = {
            "legendary_mean": float(item.get("legendary_mean", 20)), "legendary_hard": int(item.get("legendary_hard", 40)),
            "epic_mean": float(item.get("epic_mean", 5)), "epic_hard": int(item.get("epic_hard", 10)),
            "first_10_legendary": bool(item.get("first_10_legendary", False)),
            "golden_pack_policy": str(item.get("golden_pack_policy", "mixed")),
        }
        if config["golden_pack_policy"] not in {"mixed", "all_golden"}:
            raise ValueError("golden_pack_policy 必须为 mixed 或 all_golden")
        if not all(1 <= config[f"{tier}_mean"] <= config[f"{tier}_hard"] for tier in TRACKS):
            raise ValueError("均值与硬保底配置无效")
        return config

    def types(self) -> list[dict[str, Any]]:
        # Mirror the writer's INSERT OR IGNORE without persisting missing defaults.
        items = {item["id"]: dict(item) for item in DEFAULT_PACK_TYPES}
        for row in self._rows("pack_types", "SELECT id, name, config FROM pack_types"):
            items[row["id"]] = {"id": row["id"], "name": row["name"], **json.loads(row["config"])}
        return [items[key] for key in sorted(items)]

    def _type(self, ident: str) -> dict[str, Any]:
        rows = self._rows("pack_types", "SELECT name, config FROM pack_types WHERE id=?", (ident,))
        if rows:
            return {"id": ident, "name": rows[0]["name"], **self._config(json.loads(rows[0]["config"]))}
        for item in DEFAULT_PACK_TYPES:
            if item["id"] == ident:
                return dict(item)
        raise ValueError("未知卡包类型")

    def list_openings(self, ident: str, limit: int = 20) -> list[dict[str, Any]]:
        self._type(ident)
        rows = self._rows(
            "pack_openings",
            "SELECT id, pack_type_id, opened_at, pulls FROM pack_openings WHERE pack_type_id=? ORDER BY opened_at DESC, id DESC LIMIT ?",
            (ident, max(1, min(limit, 100))),
        )
        return [{**dict(row), "pulls": json.loads(row["pulls"])} for row in rows]

    def stats(self, ident: str | None = None) -> dict[str, Any]:
        identifiers = [item["id"] for item in self.types()] if ident is None else [ident]
        packs = []
        for pack_id in identifiers:
            item = self._type(pack_id)
            openings = self._rows("pack_openings", "SELECT pulls FROM pack_openings WHERE pack_type_id=?", (pack_id,))
            offsets = {(row["finish"], row["rarity"]): int(row["offset"]) for row in self._rows("pack_pity_offsets", "SELECT finish,rarity,offset FROM pack_pity_offsets WHERE pack_type_id=?", (pack_id,))}
            pity = {finish: {tier: offsets.get((finish, tier), 0) for tier in TRACKS} for finish in FINISHES}
            total_pulls, rarity_counts, dust = 0, {rarity: 0 for rarity in VALID_RARITIES}, 0
            for opening in openings:
                for pull in json.loads(opening["pulls"]):
                    rarity, finish = str(pull["rarity"]).lower(), "golden" if pull.get("golden", False) else "normal"
                    total_pulls += 1; rarity_counts[rarity] += 1; dust += DUST[finish][rarity]
            first_ten_active = item["first_10_legendary"] and not any(
                "legendary" in {str(pull.get("rarity", "")).lower() for pull in json.loads(opening["pulls"])
                if not bool(pull.get("golden", False))}
                for opening in openings
            )
            next_risk = {finish: {tier: _hazard(item[f"{tier}_mean"], item[f"{tier}_hard"], pity[finish][tier], first_ten=item["first_10_legendary"] and finish == "normal" and tier == "legendary", openings=len(openings)) for tier in TRACKS} for finish in FINISHES}
            future = {finish: {tier: {str(count): _future_probability(item[f"{tier}_mean"], item[f"{tier}_hard"], pity[finish][tier], count, first_ten=item["first_10_legendary"] and finish == "normal" and tier == "legendary", openings=len(openings)) for count in (1, 5, 10, max(1, int(item[f"{tier}_hard"]) - pity[finish][tier]))} for tier in TRACKS} for finish in FINISHES}
            probability_summary = {
                finish: {
                    tier: {
                        "pity_count": pity[finish][tier],
                        "pity_limit": 10 if first_ten_active and finish == "normal" and tier == "legendary" else int(item[f"{tier}_hard"]),
                        "next_pack_probability": next_risk[finish][tier],
                        "prob_within_5": future[finish][tier]["5"],
                        "prob_within_10": future[finish][tier]["10"],
                        "packs_until_guaranteed": max(1, (10 if first_ten_active and finish == "normal" and tier == "legendary" else int(item[f"{tier}_hard"])) - pity[finish][tier]),
                        "estimate": "均值校准估算" if next_risk[finish][tier] < 1 else "硬保底精确值",
                    }
                    for tier in TRACKS
                }
                for finish in FINISHES
            }
            expected_legendary = len(openings) / item["legendary_mean"] if openings else 0.0
            legendary_total = rarity_counts["legendary"]
            item.update({"openings": len(openings), "pity": pity, "next_risk": next_risk, "future_probability": future, "probabilities": probability_summary, "observed": {"pulls": total_pulls, "rarities": rarity_counts, "rates": {rarity: (count / total_pulls if total_pulls else 0.0) for rarity, count in rarity_counts.items()}, "dust": dust}, "luck": {"legendary_delta": legendary_total - expected_legendary, "legendary_ratio": legendary_total / expected_legendary if expected_legendary else None}})
            packs.append(item)
        return {"packs": packs, "openings": self.list_openings(ident, 20) if ident is not None else []}


class PackStore(PackReader):
    def __init__(self, connection: sqlite3.Connection):
        super().__init__(connection)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.executescript("""
        CREATE TABLE IF NOT EXISTS pack_types(id TEXT PRIMARY KEY, name TEXT NOT NULL, config TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS pack_openings(id INTEGER PRIMARY KEY AUTOINCREMENT, pack_type_id TEXT NOT NULL, opened_at TEXT NOT NULL, pulls TEXT NOT NULL, FOREIGN KEY(pack_type_id) REFERENCES pack_types(id));
        CREATE INDEX IF NOT EXISTS pack_openings_order ON pack_openings(pack_type_id, opened_at, id);
        CREATE TABLE IF NOT EXISTS pack_pity_offsets(pack_type_id TEXT NOT NULL, finish TEXT NOT NULL, rarity TEXT NOT NULL, offset INTEGER NOT NULL DEFAULT 0, baseline INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(pack_type_id, finish, rarity), FOREIGN KEY(pack_type_id) REFERENCES pack_types(id));
        """)
        # Databases created before baseline support receive this additive migration.
        columns = {row[1] for row in self.connection.execute("PRAGMA table_info(pack_pity_offsets)")}
        if "baseline" not in columns:
            self.connection.execute("ALTER TABLE pack_pity_offsets ADD COLUMN baseline INTEGER NOT NULL DEFAULT 0")
        for item in DEFAULT_PACK_TYPES:
            self.connection.execute("INSERT OR IGNORE INTO pack_types(id,name,config) VALUES (?,?,?)", (item["id"], item["name"], json.dumps(item, ensure_ascii=False)))
        self.connection.commit()

    def add_type(self, item: dict[str, Any]) -> dict[str, Any]:
        ident, name = str(item.get("id", "")).strip(), str(item.get("name", "")).strip()
        if not ident or not name:
            raise ValueError("卡包类型需要 id 和 name")
        config = self._config(item)
        self.connection.execute("INSERT INTO pack_types(id,name,config) VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name, config=excluded.config", (ident, name, json.dumps(config, ensure_ascii=False)))
        self.connection.commit()
        return {"id": ident, "name": name, **config}

    def _baseline(self, ident: str, finish: str, tier: str) -> int:
        row = self.connection.execute("SELECT baseline FROM pack_pity_offsets WHERE pack_type_id=? AND finish=? AND rarity=?", (ident, finish, tier)).fetchone()
        return int(row["baseline"]) if row else 0

    def _recompute(self, ident: str, finish: str) -> None:
        config, counts = self._type(ident), {tier: self._baseline(ident, finish, tier) for tier in TRACKS}
        for row in self.connection.execute("SELECT pulls FROM pack_openings WHERE pack_type_id=? ORDER BY opened_at, id", (ident,)):
            pulls = json.loads(row["pulls"])
            rarities = {str(pull.get("rarity", "common")).lower() for pull in pulls if bool(pull.get("golden", False)) == (finish == "golden")}
            if not rarities:
                continue
            for tier in TRACKS:
                # A configured history baseline represents the state before retained
                # records. A hit within retained history resets the corresponding tier.
                hit = "legendary" in rarities if tier == "legendary" else bool(rarities & {"epic", "legendary"})
                counts[tier] = 0 if hit else min(counts[tier] + 1, int(config[f"{tier}_hard"]))
        for tier, offset in counts.items():
            self.connection.execute("INSERT INTO pack_pity_offsets(pack_type_id,finish,rarity,offset,baseline) VALUES (?,?,?,?,?) ON CONFLICT(pack_type_id,finish,rarity) DO UPDATE SET offset=excluded.offset, baseline=pack_pity_offsets.baseline, updated_at=CURRENT_TIMESTAMP", (ident, finish, tier, offset, self._baseline(ident, finish, tier)))

    def open(self, ident: str, pulls: list[dict[str, Any]], opened_at: str | None = None) -> dict[str, Any]:
        config = self._type(ident)
        if not isinstance(pulls, list) or not pulls or any(not isinstance(pull, dict) or str(pull.get("rarity", "")).lower() not in VALID_RARITIES for pull in pulls):
            raise ValueError("pulls 必须是含有效 rarity 的非空列表")
        if config["golden_pack_policy"] == "all_golden" and any(not bool(pull.get("golden", False)) for pull in pulls):
            raise ValueError("all_golden 卡包的每张牌必须标记 golden=true")
        when = _utc(opened_at)
        cursor = self.connection.execute("INSERT INTO pack_openings(pack_type_id,opened_at,pulls) VALUES (?,?,?)", (ident, when, json.dumps(pulls, ensure_ascii=False)))
        for finish in FINISHES:
            self._recompute(ident, finish)
        self.connection.commit()
        return {"id": int(cursor.lastrowid), "pack_type_id": ident, "opened_at": when, "pulls": pulls}

    def delete(self, opening_id: int) -> bool:
        row = self.connection.execute("SELECT pack_type_id FROM pack_openings WHERE id=?", (opening_id,)).fetchone()
        if row is None:
            return False
        self.connection.execute("DELETE FROM pack_openings WHERE id=?", (opening_id,))
        for finish in FINISHES:
            self._recompute(row["pack_type_id"], finish)
        self.connection.commit()
        return True

    def calibrate(self, ident: str, finish: str, rarity: str, offset: int) -> dict[str, Any]:
        self._type(ident)
        if finish not in FINISHES or rarity not in TRACKS or offset < 0:
            raise ValueError("finish、rarity 或 offset 无效")
        # Preserve an explicit calibration across replay/delete: baseline is adjusted
        # relative to the currently observed history instead of being overwritten.
        self._recompute(ident, finish)
        row = self.connection.execute("SELECT offset FROM pack_pity_offsets WHERE pack_type_id=? AND finish=? AND rarity=?", (ident, finish, rarity)).fetchone()
        observed = int(row["offset"]) if row else 0
        baseline = self._baseline(ident, finish, rarity) + int(offset) - observed
        self.connection.execute("INSERT INTO pack_pity_offsets(pack_type_id,finish,rarity,offset,baseline) VALUES (?,?,?,?,?) ON CONFLICT(pack_type_id,finish,rarity) DO UPDATE SET offset=excluded.offset, baseline=excluded.baseline, updated_at=CURRENT_TIMESTAMP", (ident, finish, rarity, int(offset), baseline))
        self.connection.commit()
        return {"pack_type_id": ident, "finish": finish, "rarity": rarity, "offset": int(offset), "baseline": baseline}
