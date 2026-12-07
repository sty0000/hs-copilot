from app.knowledge import KnowledgeStore


def test_card_search_falls_back_to_chinese_substring_after_no_fts_match():
    store = KnowledgeStore()
    store.import_cards([{"id": "CS2_029", "name": "火球术", "text": "造成 6 点伤害", "dbfId": 315, "collectible": True}])
    assert store.search_cards("火球")[0]["card_id"] == "CS2_029"
    assert store.search_cards('"broken') == []
    assert store.search_cards('火球')
