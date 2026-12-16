from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageStat


PROJECT_ROOT = Path(__file__).resolve().parents[3]


def get_pipeline_resource_dir() -> Path:
    configured_root = os.environ.get("HS_COPILOT_ROOT")
    if configured_root:
        configured_path = Path(configured_root) / "resources" / "pipelines"
        if configured_path.exists():
            return configured_path
    return PROJECT_ROOT / "resources" / "pipelines"


def get_template_resource_dir() -> Path:
    configured_root = os.environ.get("HS_COPILOT_ROOT")
    if configured_root:
        configured_path = Path(configured_root) / "resources" / "templates"
        if configured_path.exists():
            return configured_path
    return PROJECT_ROOT / "resources" / "templates"


_FORBIDDEN = re.compile(r"action|click|input|key|controller", re.IGNORECASE)


def _check_safe(value: Any, path: str = "pipeline") -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if _FORBIDDEN.search(str(key)):
                raise ValueError(f"pipeline contains forbidden field: {path}.{key}")
            _check_safe(child, f"{path}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _check_safe(child, f"{path}[{index}]")


OCRCallback = Callable[[Image.Image], str]
_COMMON_FIELDS = {"id", "type", "roi", "next", "on_error"}
_NODE_FIELDS = {
    "roi": set(),
    "anchor": {"color", "tolerance", "min_pixels"},
    "colormatch": {"color", "hsv", "min_pixels"},
    "templatematch": {"template", "threshold"},
    "perceptualhash": {"hash"},
    "customrecognition": {"mode", "color", "tolerance"},
    "ocr": {"expected", "match", "threshold"},
}


def _number(value: Any) -> bool:
    return type(value) in (int, float) and abs(value) <= 2**31 - 1


def _name(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _roi(node: dict[str, Any]) -> list[float]:
    roi = node.get("roi", [0, 0, 1, 1])
    if isinstance(roi, dict):
        if roi.keys() - {"x", "y", "width", "height"}:
            raise ValueError("unexpected ROI field")
        roi = [roi.get("x", 0), roi.get("y", 0), roi.get("width", 1), roi.get("height", 1)]
    if not isinstance(roi, list) or len(roi) != 4 or not all(map(_number, roi)):
        raise ValueError("ROI must contain four finite numbers")
    x, y, width, height = roi
    if x < 0 or y < 0 or width <= 0 or height <= 0:
        raise ValueError("ROI must have positive dimensions and a nonnegative origin")
    if max(roi) <= 1 and (x + width > 1 or y + height > 1):
        raise ValueError("normalized ROI outside image")
    return roi


def _patterns(node: dict[str, Any]) -> list[str]:
    expected = node.get("expected", [])
    return [expected] if isinstance(expected, str) else expected


def _validate_node(node: dict[str, Any]) -> None:
    kind = str(node.get("type", "")).lower().replace("_", "")
    if kind not in _NODE_FIELDS or node.keys() - _COMMON_FIELDS - _NODE_FIELDS[kind]:
        raise ValueError(f"invalid type or fields for node {node['id']}")
    _roi(node)
    if "color" in node:
        color = node["color"]
        if not isinstance(color, list) or len(color) != 3 or not all(type(c) is int and 0 <= c <= 255 for c in color):
            raise ValueError("invalid RGB color")
    if "hsv" in node:
        bounds = node["hsv"]
        if not isinstance(bounds, dict) or set(bounds) != {"h", "s", "v"}:
            raise ValueError("invalid HSV channels")
        for channel, pair in bounds.items():
            maximum = 360 if channel == "h" else 100
            if (not isinstance(pair, list) or len(pair) != 2 or not all(map(_number, pair))
                    or not 0 <= pair[0] <= pair[1] <= maximum):
                raise ValueError("invalid HSV range")
    minimum = node.get("min_pixels", 1)
    if type(minimum) is not int or minimum < 1:
        raise ValueError("invalid min_pixels")
    for field, maximum in (("threshold", 1), ("tolerance", 255)):
        if field in node and (not _number(node[field]) or not 0 <= node[field] <= maximum):
            raise ValueError(f"invalid {field}")
    if kind == "templatematch" and not _name(node.get("template")):
        raise ValueError("missing template")
    if kind == "perceptualhash" and not _name(node.get("hash")):
        raise ValueError("missing hash")
    if kind == "customrecognition" and node.get("mode", "mean_color") != "mean_color":
        raise ValueError("unsupported custom recognition")
    if kind == "ocr":
        patterns = _patterns(node)
        if "expected" in node and (not isinstance(patterns, list) or not patterns or not all(map(_name, patterns))):
            raise ValueError("expected must be a nonempty string or list of strings")
        if node.get("match", "regex") not in ("regex", "fuzzy"):
            raise ValueError("invalid OCR match mode")
        if node.get("match", "regex") == "regex":
            try:
                for pattern in patterns:
                    re.compile(pattern)
            except (re.error, OverflowError) as exc:
                raise ValueError("invalid OCR regex") from exc


def _validate_pipeline(data: Any) -> None:
    _check_safe(data)
    if not isinstance(data, dict) or data.keys() - {"schema_version", "id", "name", "start", "nodes"}:
        raise ValueError("invalid pipeline resource")
    version = data.get("schema_version", 1)
    if type(version) is not int or version != 1:
        raise ValueError("unsupported pipeline schema_version")
    nodes = data.get("nodes")
    if not _name(data.get("id")) or not _name(data.get("name", data["id"])) or not isinstance(nodes, list) or not nodes:
        raise ValueError("invalid pipeline id, name or nodes")
    ids: set[str] = set()
    for node in nodes:
        if not isinstance(node, dict) or not _name(node.get("id")) or node["id"] in ids:
            raise ValueError("invalid or duplicate node id")
        ids.add(node["id"])
        _validate_node(node)
    start = data.get("start", nodes[0]["id"])
    if not _name(start) or start not in ids:
        raise ValueError("invalid start node")
    for node in nodes:
        for edge in ("next", "on_error"):
            target = node.get(edge)
            if target is not None and (not _name(target) or target not in ids):
                raise ValueError(f"invalid {edge} target for node {node['id']}")


@dataclass(frozen=True)
class CaptureMapping:
    image: Image.Image
    scale: float
    offset_x: float
    offset_y: float
    content_box: tuple[int, int, int, int]

    def map_point(self, x: float, y: float) -> tuple[float, float]:
        return ((x - self.offset_x) / self.scale, (y - self.offset_y) / self.scale)

    def map_box(self, box: tuple[float, float, float, float]) -> tuple[int, int, int, int]:
        x1, y1 = self.map_point(box[0], box[1])
        x2, y2 = self.map_point(box[2], box[3])
        # content_box is in pixels; clamp in the same logical units as map_point.
        left, top, right, bottom = self.content_box
        x_min, y_min = self.map_point(left, top)
        x_max, y_max = self.map_point(right, bottom)
        return (
            round(min(x_max, max(x_min, x1))), round(min(y_max, max(y_min, y1))),
            round(min(x_max, max(x_min, x2))), round(min(y_max, max(y_min, y2))),
        )


class WindowCaptureAdapter:
    """Pure image-coordinate mapper; accepts caller-supplied client-area PIL images only."""

    @staticmethod
    def map_client_image(image: Image.Image, logical_size: tuple[int, int], dpi_scale: float = 1.0,
                         ultrawide: bool = False, black_threshold: int = 8) -> CaptureMapping:
        if not isinstance(image, Image.Image) or not image.width or not image.height:
            raise ValueError("仅接受调用方提供的 PIL 客户区图片")
        if dpi_scale <= 0 or not math.isfinite(dpi_scale):
            raise ValueError("dpi_scale 必须为正数")
        logical_w, logical_h = logical_size
        if logical_w <= 0 or logical_h <= 0:
            raise ValueError("logical_size 无效")
        rgb = image.convert("RGB")
        left, top, right, bottom = 0, 0, rgb.width, rgb.height
        if ultrawide:
            expected = logical_w * dpi_scale / (logical_h * dpi_scale)
            actual = rgb.width / rgb.height
            if actual > expected * 1.03:
                active_w = round(rgb.height * expected)
                pad = (rgb.width - active_w) // 2
                if pad > 0:
                    bars = ((0, 0, pad, bottom), (pad + active_w, 0, right, bottom))
                    if all(max(ImageStat.Stat(rgb.crop(bar)).mean) <= black_threshold for bar in bars):
                        left, right = pad, pad + active_w
        return CaptureMapping(rgb, dpi_scale, 0, 0, (left, top, right, bottom))


class PipelineRegistry:
    def __init__(self, resource_dir: Path | str | None = None, *, ocr: OCRCallback | None = None):
        self.ocr = ocr
        self.resource_dir = Path(resource_dir) if resource_dir else get_pipeline_resource_dir()
        self.pipelines: dict[str, dict[str, Any]] = {}
        self.reload()

    def reload(self) -> dict[str, Any]:
        loaded: dict[str, dict[str, Any]] = {}
        if self.resource_dir.exists():
            for path in sorted(self.resource_dir.glob("*.json")):
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data.setdefault("id", path.stem)
                try:
                    _validate_pipeline(data)
                except ValueError as exc:
                    raise ValueError(f"{path.name}: {exc}") from exc
                if data["id"] in loaded:
                    raise ValueError(f"duplicate pipeline id: {data['id']}")
                loaded[data["id"]] = data
        self.pipelines = loaded
        return self.list()

    def list(self) -> dict[str, Any]:
        return {"pipelines": [{"id": key, "name": value.get("name", key), "nodes": len(value["nodes"])} for key, value in self.pipelines.items()]}

    def run(self, pipeline_id: str, image: Image.Image, *, ocr: OCRCallback | None = None) -> dict[str, Any]:
        try:
            pipeline = self.pipelines[pipeline_id]
        except KeyError as exc:
            raise ValueError(f"unknown pipeline: {pipeline_id}") from exc
        _check_safe(pipeline)
        nodes = {node["id"]: node for node in pipeline["nodes"]}
        current = pipeline.get("start", pipeline["nodes"][0]["id"] if pipeline["nodes"] else None)
        results: list[dict[str, Any]] = []
        for _ in range(max(1, len(nodes) * 3)):
            if current is None:
                break
            node = nodes.get(current)
            if not node:
                raise ValueError(f"unknown node: {current}")
            try:
                result = _run_node(node, image, ocr if ocr is not None else self.ocr)
                results.append({"node": current, "result": result})
                current = node.get("next") if result.get("matched") else node.get("on_error")
            except (ValueError, KeyError, TypeError, OSError) as exc:
                results.append({"node": current, "error": str(exc)})
                current = node.get("on_error")
        return {"pipeline": pipeline_id, "results": results, "completed": current is None}


def _box(image: Image.Image, node: dict[str, Any]) -> Image.Image:
    x, y, w, h = _roi(node)
    if max(x, y, w, h) <= 1:
        x, y, w, h = x * image.width, y * image.height, w * image.width, h * image.height
    box = (round(x), round(y), min(image.width, round(x + w)), min(image.height, round(y + h)))
    if box[0] >= box[2] or box[1] >= box[3]:
        raise ValueError("ROI must have positive dimensions inside image")
    return image.crop(box)


def _rgb_pixels(image: Image.Image):
    rgb = image.convert("RGB")
    flattened = getattr(rgb, "get_flattened_data", None)
    return flattened() if flattened else rgb.getdata()


def _run_ocr(node: dict[str, Any], patch: Image.Image, ocr: OCRCallback | None) -> dict[str, Any]:
    """Recognize only the cropped ROI. Missing providers follow the error edge."""
    if ocr is None:
        return {"matched": False, "degraded": True, "reason": "ocr_unavailable"}
    try:
        text = ocr(patch)
        if not isinstance(text, str):
            raise TypeError("OCR must return text")
        text = text.strip()
    except Exception as exc:
        # Never expose provider messages, which may contain sensitive data.
        return {"matched": False, "degraded": True, "reason": "ocr_failed", "error_type": type(exc).__name__}
    patterns = _patterns(node)
    if not patterns or not text:
        return {"matched": bool(text), "text": text}
    if node.get("match", "regex") == "fuzzy":
        score = max(SequenceMatcher(None, p.casefold(), text.casefold()).ratio() for p in patterns)
        return {"matched": score >= node.get("threshold", 0.8), "text": text, "score": score}
    return {"matched": any(re.search(p, text) for p in patterns), "text": text}


def _run_node(node: dict[str, Any], image: Image.Image, ocr: OCRCallback | None = None) -> dict[str, Any]:
    kind = str(node.get("type", "")).lower().replace("_", "")
    patch = _box(image, node)
    if kind == "ocr":
        return _run_ocr(node, patch, ocr)
    if kind == "roi":
        return {"matched": patch.width > 0 and patch.height > 0, "size": [patch.width, patch.height]}
    if kind == "anchor":
        target = tuple(node.get("color", [255, 255, 255]))
        tolerance = int(node.get("tolerance", 12))
        pixels = _rgb_pixels(patch.resize((min(patch.width, 80), min(patch.height, 80))))
        hits = sum(1 for pixel in pixels if max(abs(pixel[i] - target[i]) for i in range(3)) <= tolerance)
        return {"matched": hits >= int(node.get("min_pixels", 1)), "pixels": hits}
    if kind == "colormatch":
        # RGB target is used to keep this dependency-free, then hue/saturation/value bounds are tested.
        import colorsys
        target = tuple(node.get("color", [255, 0, 0]))
        hsv = colorsys.rgb_to_hsv(*(v / 255 for v in target))
        target_hsv = [hsv[0] * 360, hsv[1] * 100, hsv[2] * 100]
        bounds = node.get("hsv", {"h": [target_hsv[0] - 12, target_hsv[0] + 12], "s": [max(0, target_hsv[1] - 20), 100], "v": [max(0, target_hsv[2] - 20), 100]})
        pixels = _rgb_pixels(patch.resize((min(patch.width, 80), min(patch.height, 80))))
        hits = 0
        for rgb in pixels:
            h, s, v = colorsys.rgb_to_hsv(*(c / 255 for c in rgb))
            values = (h * 360, s * 100, v * 100)
            if all(bounds[key][0] <= val <= bounds[key][1] for key, val in zip(("h", "s", "v"), values)):
                hits += 1
        return {"matched": hits >= int(node.get("min_pixels", 1)), "pixels": hits}
    if kind == "templatematch":
        template_dir = get_template_resource_dir().resolve()
        template_path = Path(node["template"])
        resolved_template_path = (template_dir / template_path).resolve() if not template_path.is_absolute() else template_path.resolve()
        if not resolved_template_path.is_relative_to(template_dir):
            raise ValueError("template path must remain within the template resource directory")
        with Image.open(resolved_template_path) as source_template:
            template = source_template.convert("RGB").resize(patch.size)
        diff = ImageStat.Stat(ImageChops.difference(patch.convert("RGB"), template)).mean
        score = 1 - sum(diff) / (3 * 255)
        return {"matched": score >= float(node.get("threshold", 0.9)), "score": score}
    if kind == "perceptualhash":
        from app.arena.vision import _hash_image
        return {"matched": _hash_image(patch) == str(node.get("hash", "")), "hash": _hash_image(patch)}
    if kind == "customrecognition":
        mode = node.get("mode", "mean_color")
        if mode != "mean_color":
            raise ValueError("unsupported custom recognition")
        mean = ImageStat.Stat(patch.convert("RGB")).mean
        expected = node.get("color", [0, 0, 0])
        distance = sum(abs(mean[i] - expected[i]) for i in range(3)) / 3
        return {"matched": distance <= float(node.get("tolerance", 20)), "mean": mean}
    raise ValueError(f"unsupported node type: {kind}")


registry = PipelineRegistry()


def list_pipelines() -> dict[str, Any]:
    return registry.list()


def reload_pipelines() -> dict[str, Any]:
    return registry.reload()


def run_pipeline(pipeline_id: str, image: Image.Image, *, ocr: OCRCallback | None = None) -> dict[str, Any]:
    return registry.run(pipeline_id, image, ocr=ocr)
