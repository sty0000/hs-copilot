from __future__ import annotations

import json
from pathlib import Path

from app.knowledge import DATABASE_PATH, KnowledgeStore, ensure_data_dir


def import_local_cards(store: KnowledgeStore, payload: object) -> dict:
    """Validate a whole HearthstoneJSON array before merging (or replacing) by card ID."""
    if not isinstance(payload, dict) or set(payload) - {"cards", "patch", "replace"}:
        raise ValueError("仅接受卡表与版本")
    replace = payload.get("replace", False)
    if type(replace) is not bool:
        raise ValueError("replace 必须为布尔值")
    cards = payload.get("cards")
    version = payload.get("patch", "")
    if not isinstance(version, str) or len(version) > 64:
        raise ValueError("版本应为不超过 64 字符的文本")
    version = version.strip() or "unknown"
    if not isinstance(cards, list) or not cards:
        raise ValueError("请选择非空 HearthstoneJSON 卡牌数组")

    ids = set()
    by_dbf = {}
    for index, card in enumerate(cards, 1):
        if not isinstance(card, dict):
            raise ValueError(f"第 {index} 项不是卡牌对象")
        key = card.get("id")
        dbf = card.get("dbfId")
        if (not isinstance(key, str) or not key or key.strip() != key
                or not isinstance(card.get("name"), str) or not card["name"].strip()
                or type(dbf) is not int or not 0 < dbf < 2**63):
            raise ValueError(f"第 {index} 张牌需要有效的 id、name 和正整数 dbfId")
        if key in ids or dbf in by_dbf:
            raise ValueError(f"第 {index} 张牌的 id 或 dbfId 重复")
        if any(type(card.get(k, 0)) is not int for k in ("cost", "attack", "health")):
            raise ValueError(f"第 {index} 张牌的费用、攻击和生命须为整数")
        ids.add(key)
        by_dbf[dbf] = key
    db = store.connection
    if not replace:
        for row in db.execute("SELECT card_id, dbf_id FROM cards WHERE dbf_id IS NOT NULL"):
            if ((row["dbf_id"] in by_dbf or row["card_id"] in ids)
                    and by_dbf.get(row["dbf_id"]) != row["card_id"]):
                raise ValueError("dbfId 与现有卡库冲突，请检查文件版本或勾选清空重导")
    # REPLACE must run the deletion trigger for the external-content FTS index.
    previous = db.execute("PRAGMA recursive_triggers").fetchone()[0]
    try:
        db.execute("PRAGMA recursive_triggers = ON")
        with db:
            if replace:
                db.execute("DELETE FROM cards")
            count = store.import_cards({**card, "patch": version} for card in cards)
    finally:
        if not previous:
            db.execute("PRAGMA recursive_triggers = OFF")
    return {"imported": count, "patch": version}


def main() -> None:
    root = Path(__file__).resolve().parents[3]
    source = root / "backend" / "data" / "cards_zhCN.json"
    with source.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, list):
        raise ValueError("cards source must be a JSON list")
    ensure_data_dir()
    store = KnowledgeStore(DATABASE_PATH)
    count = store.import_cards(payload)
    print(f"cards_imported={count}")
    total = store.connection.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
    fts_total = store.connection.execute("SELECT COUNT(*) FROM cards_fts").fetchone()[0]
    samples = store.connection.execute("SELECT card_id, name, cost FROM cards ORDER BY rowid LIMIT 3").fetchall()
    print(f"cards_total={total} cards_fts_total={fts_total}")
    print("samples=" + json.dumps([dict(row) for row in samples], ensure_ascii=False))


if __name__ == "__main__":
    main()
