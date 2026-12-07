from __future__ import annotations

import json
from pathlib import Path

from app.knowledge import DATABASE_PATH, KnowledgeStore, ensure_data_dir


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
