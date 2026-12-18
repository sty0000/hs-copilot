from __future__ import annotations

import base64
import io
import re
from typing import Any

from PIL import Image

try:
    import imagehash
except ImportError:
    imagehash = None

from app.vision.pipeline import run_pipeline


ROI_NAMES = ("left", "center", "right")


def _image_from_input(source: Any) -> Image.Image:
    if isinstance(source, Image.Image):
        return source.convert("RGB")
    if not isinstance(source, str):
        raise ValueError("必须提供图片数据或仅包含三个 ROI 的图片映射")
    match = re.fullmatch(r"data:image/(?:png|jpeg|webp);base64,([A-Za-z0-9+/=]+)", source)
    if not match:
        raise ValueError("图片必须为 base64 PNG/JPEG/WebP data URI")
    try:
        data = base64.b64decode(match.group(1), validate=True)
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception as exc:
        raise ValueError("图片数据无效") from exc
    return image.convert("RGB")


def _hash_image(image: Image.Image) -> str:
    if imagehash is not None:
        return str(imagehash.phash(image))
    # Keep the read-only OCR endpoint usable in minimal CPU installs. This
    # deterministic fallback is intentionally a compact image signature, not a
    # perceptual-hash substitute for production-quality matching.
    sample = image.convert("L").resize((8, 8))
    mean = sum(sample.getdata()) / 64
    bits = "".join("1" if pixel >= mean else "0" for pixel in sample.getdata())
    return f"fallback-{int(bits, 2):016x}"


def recognize_screenshot(source: Any, store: Any) -> list[dict[str, Any]]:
    """Recognize exactly three supplied card ROI images; full-screen captures are rejected."""
    if isinstance(source, dict) and set(source) == {"capture", "pipeline"}:
        image = _image_from_input(source["capture"])
        return [{"roi": roi, "card": result} for roi, result in zip(ROI_NAMES, run_pipeline(str(source["pipeline"]), image).get("results", []))]
    if not isinstance(source, dict) or set(source) != set(ROI_NAMES):
        raise ValueError("仅接受 left、center、right 三个 ROI 图片，不接受全屏截图")
    images = {roi: _image_from_input(source[roi]) for roi in ROI_NAMES}
    if any(image.width / image.height > 0.8 for image in images.values()):
        raise ValueError("ROI 图片尺寸无效，请仅提交单个选牌区域")
    results = []
    for roi in ROI_NAMES:
        card = store.find_arena_card(roi, _hash_image(images[roi]))
        results.append({"roi": roi, "card": card})
    return results


def fuzzy_cards(store: Any, query: str, roi: str = "center", limit: int = 10) -> list[dict[str, Any]]:
    if roi not in ROI_NAMES:
        raise ValueError("roi 必须为 left、center 或 right")
    query = query.strip()
    if not query:
        return []
    cards = store.search_cards(query, max(1, min(int(limit), 100)))
    return [{**card, "roi": roi} for card in cards]
