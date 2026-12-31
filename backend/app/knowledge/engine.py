from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Iterable

from .secrets import SecretEncryptionError, decrypt_secret, encrypt_secret


def public_card_label(name: str, cost: int | None, card_type: object) -> dict[str, Any]:
    """Limit tracker labels to printed display fields, even for custom imports."""
    label = {"name": name, "cost": cost}
    if isinstance(card_type, str) and card_type in {"MINION", "SPELL", "WEAPON", "HERO", "LOCATION", "HERO_POWER"}:
        label["card_type"] = card_type
    return label


PERMANENT_RULES = (
    {
        "title": "战吼在随从落地后触发",
        "text": "随从先进入战场，随后触发战吼；战吼结算时该随从已在场，相关光环与进场触发可参与结算。",
        "keywords": ["战吼", "落地", "进场时"]
    },
    {
        "title": "亡语按死亡事件顺序进入结算",
        "text": "多个亡语由死亡清算阶段处理，按对应死亡事件的进场顺序队列逐项结算；结算中新产生的死亡可能进入后续清算。",
        "keywords": ["亡语", "死亡顺序", "死亡清算"]
    },
    {
        "title": "死亡清算阶段",
        "text": "伤害与效果造成生命值归零后进入死亡清算；清算期间处理死亡、亡语与相关触发，完成后再继续后续动作。",
        "keywords": ["死亡清算", "同时死亡", "生命值归零"]
    },
    {
        "title": "光环、变形与沉默覆盖",
        "text": "沉默移除目标随从自身的可移除附加效果；变形以新随从实体替换旧实体。持续光环按来源与目标当前状态重新计算，不把被移除实体的附加效果当作常驻属性。",
        "keywords": ["光环", "变形", "沉默", "覆盖优先级"]
    },
)

DEFAULT_ARCHETYPES = {
    "快攻": {"signature": [], "answers": ["嘲讽", "范围清场"], "prior": 0.25, "class": "UNKNOWN"},
    "节奏": {"signature": [], "answers": ["高效解牌", "争夺场面"], "prior": 0.35, "class": "UNKNOWN"},
    "控制": {"signature": [], "answers": ["持续资源", "爆发斩杀"], "prior": 0.25, "class": "UNKNOWN"},
    "组合技": {"signature": [], "answers": ["关键组件", "打断窗口"], "prior": 0.15, "class": "UNKNOWN"},
}

DEFAULT_ARENA_TIER_SCORES = {
    "neutral": {"premium": 1.0, "removal": 0.9, "curve": 0.65},
    "early_game": {"premium": 0.6, "removal": 0.55, "curve": 1.0},
}


class KnowledgeStore:
    def __init__(self, path: str | Path = ":memory:") -> None:
        self.connection = sqlite3.connect(path, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA busy_timeout = 5000")
        if str(path) != ":memory:":
            self.connection.execute("PRAGMA journal_mode = WAL")
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.executescript("""
        CREATE TABLE IF NOT EXISTS cards(
            card_id TEXT PRIMARY KEY, name TEXT, text TEXT, cost INTEGER, patch TEXT,
            dbf_id INTEGER, card_class TEXT, collectible INTEGER, attack INTEGER,
            health INTEGER, rarity TEXT, card_set TEXT, card_type TEXT,
            mechanics TEXT, source_data TEXT
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS cards_fts USING fts5(card_id UNINDEXED, name, text, content='cards', content_rowid='rowid');
        CREATE TRIGGER IF NOT EXISTS cards_ai AFTER INSERT ON cards BEGIN INSERT INTO cards_fts(rowid, card_id, name, text) VALUES (new.rowid, new.card_id, new.name, new.text); END;
        CREATE TRIGGER IF NOT EXISTS cards_ad AFTER DELETE ON cards BEGIN INSERT INTO cards_fts(cards_fts, rowid, card_id, name, text) VALUES ('delete', old.rowid, old.card_id, old.name, old.text); END;
        CREATE TRIGGER IF NOT EXISTS cards_au AFTER UPDATE ON cards BEGIN INSERT INTO cards_fts(cards_fts, rowid, card_id, name, text) VALUES ('delete', old.rowid, old.card_id, old.name, old.text); INSERT INTO cards_fts(rowid, card_id, name, text) VALUES (new.rowid, new.card_id, new.name, new.text); END;
        CREATE TABLE IF NOT EXISTS meta_archetypes(name TEXT PRIMARY KEY, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS rule_overrides(
            id INTEGER PRIMARY KEY, card_ids TEXT, keywords TEXT, text TEXT,
            status TEXT, patch TEXT, title TEXT, source TEXT, override_key TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP, resolved_at TEXT
        );
        CREATE TABLE IF NOT EXISTS matches(match_id TEXT PRIMARY KEY, deck_id TEXT, opponent_class TEXT, result TEXT, notes TEXT);
        CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(title, body, source);
        CREATE TABLE IF NOT EXISTS arena_tier_scores(card_id TEXT PRIMARY KEY, score REAL NOT NULL, patch TEXT NOT NULL DEFAULT 'offline');
        CREATE TABLE IF NOT EXISTS strategy_weight_versions(
            version INTEGER PRIMARY KEY AUTOINCREMENT, strategy TEXT NOT NULL,
            weights TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            source TEXT NOT NULL DEFAULT 'manual'
        );
        CREATE TABLE IF NOT EXISTS strategy_weights(
            strategy TEXT PRIMARY KEY, weights TEXT NOT NULL, version INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS arena_card_hashes(
            card_id TEXT NOT NULL, roi TEXT NOT NULL, phash TEXT NOT NULL,
            PRIMARY KEY(card_id, roi)
        );
        CREATE TABLE IF NOT EXISTS pack_types(
            id TEXT PRIMARY KEY, name TEXT NOT NULL, config TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS pack_openings(
            id INTEGER PRIMARY KEY AUTOINCREMENT, pack_type_id TEXT NOT NULL,
            opened_at TEXT NOT NULL, pulls TEXT NOT NULL,
            FOREIGN KEY(pack_type_id) REFERENCES pack_types(id)
        );
        CREATE INDEX IF NOT EXISTS pack_openings_order ON pack_openings(pack_type_id, opened_at, id);
        CREATE TABLE IF NOT EXISTS pack_pity_offsets(
            pack_type_id TEXT NOT NULL, finish TEXT NOT NULL, rarity TEXT NOT NULL,
            offset INTEGER NOT NULL DEFAULT 0, baseline INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(pack_type_id, finish, rarity),
            FOREIGN KEY(pack_type_id) REFERENCES pack_types(id)
        );
        CREATE TABLE IF NOT EXISTS llm_endpoints(
            name TEXT PRIMARY KEY, base_url TEXT NOT NULL, model TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1, api_key_env TEXT, api_key TEXT,
            supports_thinking INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS llm_role_bindings(
            role TEXT PRIMARY KEY, endpoint_name TEXT
        );
        """)
        self._migrate_schema()
        self.connection.commit()

    def _migrate_schema(self) -> None:
        additions = {
            "cards": {
                "dbf_id": "INTEGER", "card_class": "TEXT", "collectible": "INTEGER",
                "attack": "INTEGER", "health": "INTEGER", "rarity": "TEXT",
                "card_set": "TEXT", "card_type": "TEXT", "mechanics": "TEXT", "source_data": "TEXT",
            },
            "rule_overrides": {
                "title": "TEXT", "source": "TEXT", "override_key": "TEXT",
                "created_at": "TEXT", "resolved_at": "TEXT",
            },
            "pack_pity_offsets": {
                "baseline": "INTEGER NOT NULL DEFAULT 0",
            },
        }
        for table, columns in additions.items():
            existing = {row[1] for row in self.connection.execute(f"PRAGMA table_info({table})")}
            for name, kind in columns.items():
                if name not in existing:
                    self.connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
        self.connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS rule_overrides_key ON rule_overrides(override_key) WHERE override_key IS NOT NULL")

    def seed(self, cards: Iterable[dict[str, Any]], archetypes: dict[str, dict[str, Any]], overrides: Iterable[dict[str, Any]] = ()) -> None:
        self.import_cards(cards, patch="seed")
        self.connection.executemany(
            "INSERT OR REPLACE INTO meta_archetypes(name, payload) VALUES (?, ?)",
            [(name, json.dumps(data, ensure_ascii=False, sort_keys=True)) for name, data in archetypes.items()],
        )
        for item in overrides:
            self.add_override(**item)
        self.connection.commit()

    def seed_defaults(self) -> None:
        for rule in PERMANENT_RULES:
            self.add_override(
                title=rule["title"], text=rule["text"], keywords=rule["keywords"],
                status="permanent", patch="permanent", source="core",
            )
        self.connection.executemany(
            "INSERT OR IGNORE INTO meta_archetypes(name, payload) VALUES (?, ?)",
            [(name, json.dumps(data, ensure_ascii=False, sort_keys=True)) for name, data in DEFAULT_ARCHETYPES.items()],
        )
        for card_id, score in DEFAULT_ARENA_TIER_SCORES.items():
            self.connection.execute(
                "INSERT OR IGNORE INTO arena_tier_scores(card_id, score, patch) VALUES (?, ?, 'offline')",
                (card_id, float(score.get("premium", 0))),
            )
        default_weights = json.dumps(
            {"face_damage": 1.0, "board": 1.0, "resource": 1.0, "safety": 1.0},
            sort_keys=True,
        )
        for strategy in ("快攻", "节奏", "控场", "贪婪"):
            self.connection.execute(
                "INSERT OR IGNORE INTO strategy_weights(strategy, weights, version) VALUES (?, ?, 0)",
                (strategy, default_weights),
            )
        self.connection.commit()

    def catalog_diagnostics(self, dbf_ids: list[int], card_ids: list[str]) -> dict[str, Any]:
        """Count mapped copies without returning the deck, file names or raw catalog rows."""
        db = self.connection
        keys = dbf_ids or card_ids
        # The dashboard polls while idle. Reuse a single snapshot until either
        # this connection or another connection commits a change.
        stamp = (db.total_changes, db.execute("PRAGMA data_version").fetchone()[0],
                 bool(dbf_ids), tuple(keys))
        if getattr(self, "_catalog_stamp", None) != stamp:
            total, low, high = db.execute(
                "SELECT COUNT(*), MIN(COALESCE(patch, '')), MAX(COALESCE(patch, '')) FROM cards"
            ).fetchone()
            counts = {}
            if keys:
                column = "dbf_id" if dbf_ids else "card_id"
                marks = ",".join("?" for _ in keys)
                counts = dict(db.execute(
                    f"SELECT {column}, COUNT(*) FROM cards WHERE {column} IN ({marks}) GROUP BY {column}",
                    keys,
                ))
            self._catalog_summary = {
                "catalog": {"total": total, "patch": (low or None) if low == high else None, "mixed": low != high},
                "mapped": sum(counts.get(key) == 1 for key in keys),
                "missing": sum(key not in counts for key in keys),
                "ambiguous": sum(counts.get(key, 0) > 1 for key in keys),
            }
            self._catalog_stamp = stamp
        return self._catalog_summary.copy()

    def resolve_deck_ids(self, dbf_ids: list[int]) -> list[str]:
        """Map the active deck only. Missing or ambiguous matches invalidate the whole list."""
        if not dbf_ids or len(dbf_ids) > 100 or any(type(key) is not int or not 0 < key < 2**31 for key in dbf_ids):
            return []
        matches = self.deck_id_matches(dbf_ids)
        return [matches[k][0] for k in dbf_ids] if all(len(matches[k]) == 1 for k in dbf_ids) else []

    def deck_id_matches(self, dbf_ids: Iterable[int]) -> dict[int, list[str]]:
        """Batch public catalog lookups across reference decks, preserving conflicts."""
        matches = {key: [] for key in dbf_ids}
        keys = sorted(matches)
        for start in range(0, len(keys), 900):
            group = keys[start:start + 900]
            marks = ",".join("?" for _ in group)
            for row in self.connection.execute(
                f"SELECT dbf_id, card_id FROM cards WHERE dbf_id IN ({marks})", group
            ):
                matches[row["dbf_id"]].append(row["card_id"])
        return matches

    def get_public_cards_by_ids(self, card_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """Read compact public card-face fields for a batch of card IDs."""
        ids = sorted({str(card_id).strip() for card_id in card_ids if str(card_id).strip()})
        if not ids:
            return {}
        rows: dict[str, dict[str, Any]] = {}
        for start in range(0, len(ids), 900):
            batch = ids[start:start + 900]
            placeholders = ",".join("?" for _ in batch)
            for row in self.connection.execute(
                f"SELECT card_id, name, text, cost, card_type, attack, health "
                f"FROM cards WHERE card_id IN ({placeholders}) ORDER BY card_id",
                batch,
            ):
                rows[row["card_id"]] = dict(row)
        return rows

    @staticmethod
    def _printed_stats(row, *keys: str) -> dict[str, int | None]:
        try:
            source = json.loads(row["source_data"] or "null")
        except (ValueError, TypeError, RecursionError):
            source = None
        if not isinstance(source, dict) or source.get("id", source.get("cardId")) != row["card_id"]:
            source = None
        result = {}
        for key in keys:
            # import_cards stores zero for absent fields. Only the original
            # record distinguishes those defaults from a printed zero.
            if source is not None:
                value = source.get(key)
            else:
                value = row[key] if key != "durability" and row[key] != 0 else None
            result[key] = value if type(value) is int and abs(value) < 2**53 else None
        return result

    def get_card_labels(self, card_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """Batch display lookup, keeping label costs consistent with the inspected face."""
        ids = sorted(set(card_ids))
        labels = {}
        for start in range(0, len(ids), 900):
            batch = ids[start:start + 900]
            placeholders = ",".join("?" for _ in batch)
            for row in self.connection.execute(
                f"SELECT card_id, name, cost, card_type, source_data FROM cards WHERE card_id IN ({placeholders})", batch
            ):
                cost = self._printed_stats(row, "cost")["cost"]
                labels[row["card_id"]] = public_card_label(row["name"] or "", cost, row["card_type"])
        return labels

    def get_card_mechanic_hints(self, card_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """Read strictly public printed mechanic hints (blood runes, kindred) for known cards."""
        ids = sorted({str(cid) for cid in card_ids if cid})
        hints: dict[str, dict[str, Any]] = {}
        for start in range(0, len(ids), 900):
            batch = ids[start:start + 900]
            placeholders = ",".join("?" for _ in batch)
            for row in self.connection.execute(
                f"SELECT card_id, text, mechanics, source_data FROM cards WHERE card_id IN ({placeholders})", batch
            ):
                blood_runes = 0
                try:
                    sd = json.loads(row["source_data"] or "null")
                except (ValueError, TypeError, RecursionError):
                    sd = None
                if isinstance(sd, dict):
                    runes = sd.get("runeCost")
                    if isinstance(runes, dict):
                        try:
                            blood_runes = max(0, int(runes.get("blood", 0) or 0))
                        except (TypeError, ValueError):
                            blood_runes = 0
                txt = row["text"] or ""
                mechs = row["mechanics"] or ""
                is_kindred = "<b>延系" in txt or "<b>kindred" in txt.lower() or "KINDRED" in mechs
                hints[row["card_id"]] = {"blood_runes": blood_runes, "is_kindred": is_kindred}
        return hints

    def get_card_face(self, card_id: str) -> dict[str, Any] | None:
        """Read one printed face, independent of the current game and user notes."""
        row = self.connection.execute(
            "SELECT card_id, name, text, card_type, cost, attack, health, source_data "
            "FROM cards WHERE card_id = ? COLLATE BINARY", (card_id,)
        ).fetchone()
        if row is None:
            return None
        return {
            "card_id": row["card_id"], "name": row["name"] or "",
            "text": row["text"] or "", "card_type": row["card_type"] or "",
            **self._printed_stats(row, "cost", "attack", "health", "durability"),
        }

    def search_cards(
        self,
        query: str,
        limit: int = 20,
        *,
        collectible: bool = False,
        constructed_only: bool = False,
        card_class: str | None = None,
        card_type: str | None = None,
        cost: int | None = None,
    ) -> list[dict[str, Any]]:
        bounded_limit = max(1, min(limit, 100))
        clauses: list[str] = []
        params: list[Any] = []
        if collectible:
            clauses.append("cards.collectible = 1")
        if constructed_only:
            clauses.append(
                "UPPER(COALESCE(cards.card_set, '')) NOT IN "
                "('BATTLEGROUNDS','LETTUCE','TB','HERO_SKINS','MISSIONS','CREDITS','TUTORIAL','VANILLA','CORE_HIDDEN')"
            )
            clauses.append(
                "UPPER(COALESCE(cards.card_type, '')) IN ('MINION','SPELL','WEAPON','HERO','LOCATION')"
            )
        if card_class and card_class.strip():
            clauses.append("UPPER(COALESCE(cards.card_class, '')) = ?")
            params.append(card_class.strip().upper())
        if card_type and card_type.strip():
            clauses.append("UPPER(COALESCE(cards.card_type, '')) = ?")
            params.append(card_type.strip().upper())
        if cost is not None:
            if cost >= 7:
                clauses.append("cards.cost >= 7")
            elif cost >= 0:
                clauses.append("cards.cost = ?")
                params.append(int(cost))
        extra_where = (" AND " + " AND ".join(clauses)) if clauses else ""
        order = " ORDER BY cards.collectible DESC, cards.cost ASC, cards.name ASC" if (collectible or constructed_only or clauses) else ""
        if not query.strip():
            where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            order_sql = order or " ORDER BY cards.name"
            return [dict(row) for row in self.connection.execute(
                f"SELECT cards.* FROM cards{where}{order_sql} LIMIT ?", (*params, bounded_limit)
            ).fetchall()]
        rows = []
        try:
            rows = self.connection.execute(
                f"SELECT cards.* FROM cards_fts JOIN cards ON cards.rowid = cards_fts.rowid "
                f"WHERE cards_fts MATCH ?{extra_where}{order} LIMIT ?",
                (query, *params, bounded_limit),
            ).fetchall()
        except sqlite3.OperationalError:
            pass
        if not rows:
            pattern = f"%{query}%"
            try:
                if clauses:
                    rows = self.connection.execute(
                        f"SELECT cards.* FROM cards WHERE (cards.name LIKE ? OR cards.text LIKE ?){extra_where}{order} LIMIT ?",
                        (pattern, pattern, *params, bounded_limit),
                    ).fetchall()
                else:
                    rows = self.connection.execute(
                        "SELECT * FROM cards WHERE name LIKE ? OR text LIKE ? LIMIT ?",
                        (pattern, pattern, bounded_limit),
                    ).fetchall()
            except sqlite3.OperationalError:
                return []
        return [dict(row) for row in rows]

    def import_cards(self, cards: Iterable[dict[str, Any]], patch: str = "hearthstonejson") -> int:
        rows = []
        for card in cards:
            card_id = card.get("id", card.get("cardId"))
            if not card_id:
                continue
            rows.append((
                str(card_id), str(card.get("name", "")), str(card.get("text", "")),
                int(card.get("cost", 0) or 0), str(card.get("patch", patch)),
                int(card["dbfId"]) if card.get("dbfId") is not None else None,
                str(card.get("cardClass", "NEUTRAL")), int(card.get("collectible") is True),
                int(card.get("attack", 0) or 0), int(card.get("health", 0) or 0),
                str(card.get("rarity", "COMMON")), str(card.get("set", "")),
                str(card.get("type", "")), json.dumps(card.get("mechanics", []), ensure_ascii=False),
                json.dumps(card, ensure_ascii=False, sort_keys=True),
            ))
        self.connection.executemany("""
            INSERT OR REPLACE INTO cards(
                card_id, name, text, cost, patch, dbf_id, card_class,
                collectible, attack, health, rarity, card_set, card_type, mechanics, source_data
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, rows)
        self.connection.commit()
        return len(rows)

    def save_llm_endpoint(self, endpoint: Any) -> None:
        self.connection.execute(
            """INSERT INTO llm_endpoints(name, base_url, model, enabled, api_key_env, api_key, supports_thinking)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET base_url=excluded.base_url, model=excluded.model,
                enabled=excluded.enabled, api_key_env=excluded.api_key_env,
                api_key=COALESCE(excluded.api_key, llm_endpoints.api_key),
                supports_thinking=excluded.supports_thinking""",
            (endpoint.name, endpoint.base_url, endpoint.model, int(endpoint.enabled), endpoint.api_key_env, encrypt_secret(endpoint.api_key), int(endpoint.supports_thinking)),
        )
        self.connection.commit()

    def load_llm_endpoints(self) -> list[dict[str, Any]]:
        endpoints = [dict(row) for row in self.connection.execute("SELECT * FROM llm_endpoints ORDER BY name")]
        migrations: list[tuple[str, str]] = []
        for endpoint in endpoints:
            stored_key = endpoint["api_key"]
            decrypted_key = decrypt_secret(stored_key)
            endpoint["api_key"] = decrypted_key
            if stored_key and not stored_key.startswith("dpapi:") and sys.platform == "win32":
                try:
                    encrypted_key = encrypt_secret(stored_key)
                except SecretEncryptionError:
                    continue
                if encrypted_key:
                    migrations.append((encrypted_key, endpoint["name"]))
        if migrations:
            self.connection.executemany("UPDATE llm_endpoints SET api_key = ? WHERE name = ?", migrations)
            self.connection.commit()
        return endpoints

    def delete_llm_endpoint(self, name: str) -> bool:
        cursor = self.connection.execute("DELETE FROM llm_endpoints WHERE name = ?", (name,))
        self.connection.execute("DELETE FROM llm_role_bindings WHERE endpoint_name = ?", (name,))
        self.connection.commit()
        return cursor.rowcount > 0

    def set_llm_binding(self, role: str, endpoint_name: str | None) -> None:
        self.connection.execute(
            "INSERT OR REPLACE INTO llm_role_bindings(role, endpoint_name) VALUES (?, ?)",
            (role, endpoint_name),
        )
        self.connection.commit()

    def llm_bindings(self) -> dict[str, str]:
        return {row["role"]: row["endpoint_name"] for row in self.connection.execute("SELECT role, endpoint_name FROM llm_role_bindings") if row["endpoint_name"]}

    def add_override(
        self, *, title: str = "", text: str, card_ids: Iterable[str] = (),
        keywords: Iterable[str] = (), status: str = "active", patch: str = "current",
        source: str = "user",
    ) -> int:
        ids = sorted({str(card_id) for card_id in card_ids if str(card_id)})
        keyword_list = sorted({str(keyword).strip() for keyword in keywords if str(keyword).strip()})
        if status != "permanent" and len(ids) > 2:
            raise ValueError("机制覆写最多关联两张牌")
        if "[Resolved]" in text:
            status = "resolved"
        key_payload = json.dumps([title, ids, keyword_list, text, patch, source], ensure_ascii=False, sort_keys=True)
        key = hashlib.sha256(key_payload.encode("utf-8")).hexdigest()
        cursor = self.connection.execute("""
            INSERT OR IGNORE INTO rule_overrides(card_ids, keywords, text, status, patch, title, source, override_key, resolved_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, CASE WHEN ? = 'resolved' THEN CURRENT_TIMESTAMP ELSE NULL END)
        """, (json.dumps(ids), json.dumps(keyword_list), text, status, patch, title, source, key, status))
        self.connection.commit()
        if cursor.lastrowid:
            return int(cursor.lastrowid)
        row = self.connection.execute("SELECT id FROM rule_overrides WHERE override_key = ?", (key,)).fetchone()
        return int(row["id"])

    def resolve_override(self, override_id: int) -> bool:
        cursor = self.connection.execute(
            "UPDATE rule_overrides SET status = 'resolved', resolved_at = CURRENT_TIMESTAMP WHERE id = ? AND status NOT IN ('resolved', 'permanent')",
            (override_id,),
        )
        self.connection.commit()
        return cursor.rowcount > 0

    def active_overrides(self, card_ids: Iterable[str] = (), text: str = "") -> list[dict[str, Any]]:
        ids = {str(card_id) for card_id in card_ids}
        rows = self.connection.execute(
            "SELECT * FROM rule_overrides WHERE status != 'resolved' ORDER BY id"
        ).fetchall()
        matched = []
        for row in rows:
            rule = dict(row)
            required_ids = set(json.loads(rule["card_ids"] or "[]"))
            keywords = json.loads(rule["keywords"] or "[]")
            card_match = bool(required_ids) and required_ids.issubset(ids)
            text_match = any(_contains_keyword(text, keyword) for keyword in keywords)
            if card_match or text_match:
                matched.append(rule)
        return matched

    def archetypes(self) -> dict[str, dict[str, Any]]:
        return {
            row["name"]: json.loads(row["payload"])
            for row in self.connection.execute("SELECT name, payload FROM meta_archetypes ORDER BY name")
        }

    def upsert_archetype(self, name: str, payload: dict[str, Any]) -> None:
        self.connection.execute(
            "INSERT OR REPLACE INTO meta_archetypes(name, payload) VALUES (?, ?)",
            (name, json.dumps(payload, ensure_ascii=False, sort_keys=True)),
        )
        self.connection.commit()

    def arena_tier_scores(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.connection.execute("SELECT card_id, score, patch FROM arena_tier_scores ORDER BY score DESC, card_id")]

    def set_arena_tier_score(self, card_id: str, score: float, patch: str = "offline") -> None:
        self.connection.execute(
            "INSERT OR REPLACE INTO arena_tier_scores(card_id, score, patch) VALUES (?, ?, ?)",
            (card_id, float(score), patch),
        )
        self.connection.commit()

    def find_arena_card(self, roi: str, phash: str, max_distance: int = 8) -> dict[str, Any] | None:
        if roi not in {"left", "center", "right"} or not re.fullmatch(r"[0-9a-fA-F]{16}", phash):
            raise ValueError("roi 或 pHash 格式无效")
        target = int(phash, 16)
        rows = self.connection.execute(
            "SELECT card_id, phash FROM arena_card_hashes WHERE roi = ?", (roi,)
        ).fetchall()
        matches = [((int(row["phash"], 16) ^ target).bit_count(), row["card_id"]) for row in rows]
        if not matches:
            return None
        distance, card_id = min(matches)
        if distance > max(0, int(max_distance)):
            return None
        card = self.connection.execute("SELECT * FROM cards WHERE card_id = ?", (card_id,)).fetchone()
        return {**dict(card), "distance": distance} if card else {"card_id": card_id, "distance": distance}

    def set_arena_card_hash(self, card_id: str, roi: str, phash: str) -> None:
        if roi not in {"left", "center", "right"} or not re.fullmatch(r"[0-9a-fA-F]{16}", phash):
            raise ValueError("roi 或 pHash 格式无效")
        self.connection.execute(
            "INSERT OR REPLACE INTO arena_card_hashes(card_id, roi, phash) VALUES (?, ?, ?)",
            (card_id, roi, phash.lower()),
        )
        self.connection.commit()

    def add_match(self, match_id: str, *, deck_id: str = "", opponent_class: str = "", result: str = "unknown", notes: str = "") -> None:
        self.connection.execute(
            "INSERT OR REPLACE INTO matches(match_id, deck_id, opponent_class, result, notes) VALUES (?, ?, ?, ?, ?)",
            (match_id, deck_id, opponent_class, result, notes),
        )
        self.connection.commit()

    def match_history(self, deck_id: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        if deck_id:
            rows = self.connection.execute("SELECT * FROM matches WHERE deck_id = ? ORDER BY rowid DESC LIMIT ?", (deck_id, limit))
        else:
            rows = self.connection.execute("SELECT * FROM matches ORDER BY rowid DESC LIMIT ?", (limit,))
        return [dict(row) for row in rows]

    def add_note(self, title: str, body: str, source: str = "match_review") -> None:
        self.connection.execute("INSERT INTO notes_fts(title, body, source) VALUES (?, ?, ?)", (title, body, source))
        self.connection.commit()

    def search_notes(self, query: str) -> list[dict[str, Any]]:
        if not query.strip():
            return []
        try:
            rows = self.connection.execute(
                "SELECT rowid, title, body, source FROM notes_fts WHERE notes_fts MATCH ? LIMIT 10", (query,)
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []
        if not rows and re.search(r"[㐀-鿿]", query):
            pattern = f"%{query}%"
            rows = self.connection.execute(
                "SELECT rowid, title, body, source FROM notes_fts WHERE title LIKE ? OR body LIKE ? LIMIT 10",
                (pattern, pattern),
            ).fetchall()
        return [dict(row) for row in rows]

    def tune_strategy_weights(self, strategy: str, weights: dict[str, float], source: str = "sqlite_history") -> int:
        payload = json.dumps(weights, sort_keys=True)
        cursor = self.connection.execute(
            "INSERT INTO strategy_weight_versions(strategy, weights, source) VALUES (?, ?, ?)",
            (strategy, payload, source),
        )
        version = int(cursor.lastrowid)
        self.connection.execute(
            "INSERT OR REPLACE INTO strategy_weights(strategy, weights, version) VALUES (?, ?, ?)",
            (strategy, payload, version),
        )
        self.connection.commit()
        return version

    def strategy_weights(self, strategy: str, version: int | None = None) -> dict[str, float] | None:
        if version is None:
            row = self.connection.execute("SELECT weights FROM strategy_weights WHERE strategy = ?", (strategy,)).fetchone()
        else:
            row = self.connection.execute(
                "SELECT weights FROM strategy_weight_versions WHERE strategy = ? AND version = ?",
                (strategy, version),
            ).fetchone()
        return json.loads(row["weights"]) if row else None

    def learn_strategy_weights(self, strategy: str, base: dict[str, float]) -> int:
        rows = self.connection.execute("SELECT result FROM matches WHERE result IN ('win', 'won', 'loss', 'lost')").fetchall()
        wins = sum(str(row["result"]).lower() in {"win", "won"} for row in rows)
        total = len(rows)
        if not total:
            return self.tune_strategy_weights(strategy, base, source="sqlite_history_no_samples")
        win_rate = (wins + 1) / (total + 2)
        adjusted = dict(base)
        adjusted["face_damage"] = round(base.get("face_damage", 1.0) * (0.75 + win_rate / 2), 4)
        adjusted["safety"] = round(base.get("safety", 1.0) * (1.25 - win_rate / 2), 4)
        return self.tune_strategy_weights(strategy, adjusted, source=f"sqlite_history:{total}_matches")

    def restore_strategy_weights(self, strategy: str, version: int) -> bool:
        weights = self.strategy_weights(strategy, version)
        if weights is None:
            return False
        self.connection.execute(
            "INSERT OR REPLACE INTO strategy_weights(strategy, weights, version) VALUES (?, ?, ?)",
            (strategy, json.dumps(weights, sort_keys=True), version),
        )
        self.connection.commit()
        return True


def _contains_keyword(text: str, keyword: str) -> bool:
    if not keyword:
        return False
    if re.search(r"[㐀-鿿]", keyword):
        return keyword.casefold() in text.casefold()
    return re.search(rf"(?<!\w){re.escape(keyword)}(?!\w)", text, re.IGNORECASE) is not None
