from app.knowledge import KnowledgeStore


def test_file_store_uses_wal_and_busy_timeout(tmp_path):
    store = KnowledgeStore(tmp_path / "knowledge.db")

    assert store.connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert store.connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"



def test_fts_and_override_injection():
    store = KnowledgeStore()
    store.seed([{"id": "A", "name": "测试牌", "text": "嘲讽", "cost": 2}], {"快攻": {"signature": ["A"]}}, [{"card_ids": ["A"], "keywords": [], "text": "机制覆盖", "status": "active"}])
    assert store.active_overrides(["A"])


def test_fts_search_falls_back_to_chinese_and_substrings(monkeypatch):
    import sqlite3

    store = KnowledgeStore()
    store.import_cards([
        {"id": "A", "name": "烈焰清场", "text": "对敌方造成伤害"},
        {"id": "B", "name": "闪电箭", "text": "伤害一个随从"},
    ])
    assert [row["card_id"] for row in store.search_cards("焰清")] == ["A"]
    assert [row["card_id"] for row in store.search_cards("闪电")] == ["B"]

    original = store.connection.execute

    class FailingConnection:
        def execute(self, sql, params=()):
            if "cards_fts MATCH" in sql:
                raise sqlite3.OperationalError("malformed MATCH expression")
            if "SELECT * FROM cards WHERE name LIKE" in sql:
                return original("SELECT * FROM cards WHERE name LIKE ? OR text LIKE ? LIMIT ?", ("%", "%", params[-1]))
            return original(sql, params)

    monkeypatch.setattr(store, "connection", FailingConnection())
    assert {row["card_id"] for row in store.search_cards('"invalid')} == {"A", "B"}


def test_importer_only_marks_explicit_collectible_true():
    store = KnowledgeStore()
    store.import_cards([{"id": "A", "name": "默认否"}, {"id": "B", "name": "明确是", "collectible": True}])
    rows = {row["card_id"]: row for row in store.connection.execute("SELECT * FROM cards")}
    assert rows["A"]["collectible"] == 0
    assert rows["B"]["collectible"] == 1
    assert rows["A"]["card_set"] == ""
    assert rows["A"]["source_data"]
