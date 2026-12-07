from __future__ import annotations

import base64
import io

import pytest
from PIL import Image, ImageDraw

from app.arena import score_arena_pick
from app.arena.vision import recognize_screenshot
from app.game import Card
from app.knowledge import KnowledgeStore


def _data_uri(image: Image.Image) -> str:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def test_arena_scores_low_curve_early():
    cards = [Card("a", "低费", 2, 2, 2), Card("b", "高费", 8, 8, 8)]
    picks = score_arena_pick(cards, [], "early")
    assert picks[0].name == "低费"


def test_arena_vision_matches_three_synthetic_roi_images():
    from app.arena.vision import _hash_image

    store = KnowledgeStore()
    store.import_cards([{"id": "A", "name": "测试牌"}, {"id": "B", "name": "测试牌乙"}, {"id": "C", "name": "测试牌丙"}])
    images = []
    for index, card_id in enumerate(("A", "B", "C")):
        image = Image.new("RGB", (100, 150), "white")
        draw = ImageDraw.Draw(image)
        draw.rectangle((10 + index * 3, 20, 70, 100), fill=(20 + index * 50, 80, 140))
        draw.ellipse((25, 35 + index * 5, 55, 65), fill="gold")
        images.append(image)
        store.set_arena_card_hash(card_id, ("left", "center", "right")[index], _hash_image(image))
    result = recognize_screenshot({roi: _data_uri(image) for roi, image in zip(("left", "center", "right"), images)}, store)
    assert [item["card"]["card_id"] for item in result] == ["A", "B", "C"]


def test_arena_vision_rejects_non_three_roi_input():
    store = KnowledgeStore()
    with pytest.raises(ValueError):
        recognize_screenshot({"left": _data_uri(Image.new("RGB", (50, 100), "white"))}, store)
