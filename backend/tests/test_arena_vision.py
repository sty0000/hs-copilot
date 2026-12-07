from __future__ import annotations

import io

from PIL import Image
from fastapi.testclient import TestClient

from app import main
from app.arena.vision import recognize_screenshot
from app.knowledge.engine import KnowledgeStore



def test_three_roi_phash_and_sqlite_fuzzy_search(monkeypatch, tmp_path):
    store = KnowledgeStore()
    store.import_cards([{"id": "CS2_029", "name": "火球术", "text": "造成 6 点伤害", "dbfId": 315, "collectible": True}])
    rois = {"left": Image.new("RGB", (60, 100), (20, 30, 40)), "center": Image.new("RGB", (60, 100), (60, 30, 20)), "right": Image.new("RGB", (60, 100), (30, 60, 20))}
    from app.arena.vision import _hash_image
    for roi, image in rois.items():
        store.set_arena_card_hash("CS2_029", roi, _hash_image(image))
    result = recognize_screenshot(rois, store)
    assert [item["roi"] for item in result] == ["left", "center", "right"]
    assert all(item["card"]["card_id"] == "CS2_029" for item in result)
    assert store.search_cards("火球")[0]["card_id"] == "CS2_029"


def test_arena_api_requires_exact_roi_contract(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "DATABASE_PATH", tmp_path / "arena-api.db")
    with TestClient(main.app) as client:
        invalid = client.post("/api/arena/identify", json={"image": "not-an-image"})
        assert invalid.status_code == 422
        response = client.get("/api/arena/fuzzy", params={"q": "火球", "roi": "center"})
        assert response.status_code == 200
        assert response.json()["roi"] == "center"
