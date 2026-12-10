from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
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
        left, top, right, bottom = self.content_box
        return (max(left, round(x1)), max(top, round(y1)), min(right, round(x2)), min(bottom, round(y2)))


class WindowCaptureAdapter:
    """Pure image-coordinate mapper; accepts caller-supplied client-area PIL images only."""

    @staticmethod
    def map_client_image(image: Image.Image, logical_size: tuple[int, int], dpi_scale: float = 1.0,
                         ultrawide: bool = False, black_threshold: int = 8) -> CaptureMapping:
        if not isinstance(image, Image.Image):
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
                left, right = pad, pad + active_w
                strip = rgb.crop((0, 0, left, rgb.height))
                if left > 0 and ImageStat.Stat(strip).mean and max(ImageStat.Stat(strip).mean) <= black_threshold:
                    pass
                else:
                    left, right = 0, rgb.width
        return CaptureMapping(rgb, dpi_scale, 0, 0, (left, top, right, bottom))


class PipelineRegistry:
    def __init__(self, resource_dir: Path | str | None = None):
        self.resource_dir = Path(resource_dir) if resource_dir else get_pipeline_resource_dir()
        self.pipelines: dict[str, dict[str, Any]] = {}
        self.reload()

    def reload(self) -> dict[str, Any]:
        loaded: dict[str, dict[str, Any]] = {}
        if self.resource_dir.exists():
            for path in sorted(self.resource_dir.glob("*.json")):
                data = json.loads(path.read_text(encoding="utf-8"))
                _check_safe(data)
                if not isinstance(data, dict) or not isinstance(data.get("nodes"), list):
                    raise ValueError(f"invalid pipeline resource: {path.name}")
                data.setdefault("id", path.stem)
                loaded[data["id"]] = data
        self.pipelines = loaded
        return self.list()

    def list(self) -> dict[str, Any]:
        return {"pipelines": [{"id": key, "name": value.get("name", key), "nodes": len(value["nodes"])} for key, value in self.pipelines.items()]}

    def run(self, pipeline_id: str, image: Image.Image) -> dict[str, Any]:
        try:
            pipeline = self.pipelines[pipeline_id]
        except KeyError as exc:
            raise ValueError(f"unknown pipeline: {pipeline_id}") from exc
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
                result = _run_node(node, image)
                results.append({"node": current, "result": result})
                current = node.get("next") if result.get("matched") else node.get("on_error")
            except (ValueError, KeyError, TypeError) as exc:
                results.append({"node": current, "error": str(exc)})
                current = node.get("on_error")
        return {"pipeline": pipeline_id, "results": results, "completed": current is None}


def _box(image: Image.Image, node: dict[str, Any]) -> Image.Image:
    roi = node.get("roi", [0, 0, 1, 1])
    if isinstance(roi, dict):
        roi = [roi.get("x", 0), roi.get("y", 0), roi.get("width", 1), roi.get("height", 1)]
    x, y, w, h = map(float, roi)
    if max(abs(x), abs(y), abs(w), abs(h)) <= 1:
        x, y, w, h = x * image.width, y * image.height, w * image.width, h * image.height
    return image.crop((max(0, round(x)), max(0, round(y)), min(image.width, round(x + w)), min(image.height, round(y + h))))


def _rgb_pixels(image: Image.Image):
    rgb = image.convert("RGB")
    flattened = getattr(rgb, "get_flattened_data", None)
    return flattened() if flattened else rgb.getdata()


def _run_node(node: dict[str, Any], image: Image.Image) -> dict[str, Any]:
    kind = str(node.get("type", "")).lower()
    patch = _box(image, node)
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
    if kind in {"templatematch", "template_match"}:
        if patch.width <= 0 or patch.height <= 0:
            raise ValueError("template match ROI must have positive dimensions")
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
    if kind in {"perceptualhash", "perceptual_hash"}:
        from app.arena.vision import _hash_image
        return {"matched": _hash_image(patch) == str(node.get("hash", "")), "hash": _hash_image(patch)}
    if kind in {"customrecognition", "custom_recognition"}:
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


def run_pipeline(pipeline_id: str, image: Image.Image) -> dict[str, Any]:
    return registry.run(pipeline_id, image)
