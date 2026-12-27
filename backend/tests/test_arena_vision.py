from __future__ import annotations

import io
import os
import subprocess
import sys
from pathlib import Path

from PIL import Image
from fastapi.testclient import TestClient

from app import main
from app.arena.vision import recognize_screenshot
from app.knowledge.engine import KnowledgeStore


def test_tracker_starts_without_loading_screenshot_math(tmp_path):
    # A fresh interpreter matters: other tests use NumPy and train the CPU valuator.
    script = """
import sys
sys.path.insert(0, sys.argv[1])
from app import main
from fastapi.testclient import TestClient

with TestClient(main.app) as client:
    client.post("/api/tracker/mode", json={"enabled": True}).raise_for_status()
    assert client.get("/api/state").json()["tracker_only"]
    assert client.get("/api/diagnostics").status_code == 200
    assert client.post("/api/arena/identify", json={"image": "bad"}).status_code == 422
    assert "imagehash" not in sys.modules
    assert "numpy" not in sys.modules

from PIL import Image
from app.arena.vision import _hash_image
image = Image.new("RGB", (60, 100), "white")
image.paste("black", (9, 11, 29, 60))
actual = _hash_image(image)
assert "imagehash" in sys.modules
import imagehash
assert actual == str(imagehash.phash(image))
"""
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, str(Path(__file__).resolve().parents[1])],
        cwd=tmp_path, check=True, timeout=30,
        env={**os.environ, "HS_LOGS_DIR": str(tmp_path / "Logs"),
             "HS_COPILOT_DATA_DIR": str(tmp_path / "data")},
    )


def test_hash_fallback_when_imagehash_is_missing(monkeypatch):
    from app.arena.vision import _hash_image

    monkeypatch.setitem(sys.modules, "imagehash", None)
    image = Image.new("L", (8, 8), 0)
    image.paste(255, (0, 0, 4, 8))
    assert _hash_image(image) == "f0" * 8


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
