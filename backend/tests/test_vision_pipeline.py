from __future__ import annotations

import json

import pytest
from PIL import Image, ImageDraw

from app.arena.vision import recognize_screenshot
from app.vision import capture, pipeline
from app.vision.pipeline import PipelineRegistry, WindowCaptureAdapter


def test_capture_mapping_handles_dpi_and_ultrawide_black_bars():
    image = Image.new("RGB", (2220, 1080), "black")
    ImageDraw.Draw(image).rectangle((150, 0, 2069, 1079), fill="white")
    mapped = WindowCaptureAdapter.map_client_image(image, (1920, 1080), dpi_scale=1.25, ultrawide=True)
    assert mapped.content_box == (150, 0, 2070, 1080)
    assert mapped.map_point(125, 250) == (100.0, 200.0)


@pytest.mark.parametrize("size", [(1600, 900), (2520, 1080)])
def test_roi_pipeline_maps_normal_and_ultrawide_images(size):
    registry = PipelineRegistry()
    image = Image.new("RGB", size, "black")
    result = registry.run("arena_draft", image)
    assert len(result["results"]) == 3
    assert [row["node"] for row in result["results"]] == ["left", "center", "right"]


def test_anchor_and_next_on_error(tmp_path):
    path = tmp_path / "pipelines"
    path.mkdir()
    (path / "flow.json").write_text(json.dumps({"id": "flow", "start": "anchor", "nodes": [
        {"id": "anchor", "type": "Anchor", "roi": [0, 0, 1, 1], "color": [0, 255, 0], "next": "done", "on_error": "fallback"},
        {"id": "fallback", "type": "ROI", "roi": [0, 0, 1, 1], "next": None},
        {"id": "done", "type": "ROI", "roi": [0, 0, 1, 1], "next": None},
    ]}), encoding="utf-8")
    registry = PipelineRegistry(path)
    assert registry.run("flow", Image.new("RGB", (40, 40), (0, 255, 0)))["results"][1]["node"] == "done"
    assert registry.run("flow", Image.new("RGB", (40, 40), "red"))["results"][1]["node"] == "fallback"


def test_pipeline_recursively_rejects_action_fields(tmp_path):
    path = tmp_path / "pipelines"
    path.mkdir()
    (path / "unsafe.json").write_text(json.dumps({"id": "unsafe", "nodes": [{"id": "x", "type": "ROI", "config": {"nested": {"click": True}}}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="forbidden"):
        PipelineRegistry(path)


def test_template_match_uses_template_resource(tmp_path, monkeypatch):
    template_dir = tmp_path / "templates"
    template_dir.mkdir()
    Image.new("RGB", (8, 8), "gold").save(template_dir / "anchor.png")
    monkeypatch.setattr(pipeline, "get_template_resource_dir", lambda: template_dir)
    registry = PipelineRegistry(tmp_path / "pipelines")
    registry.pipelines = {"match": {"id": "match", "nodes": [
        {"id": "template", "type": "TemplateMatch", "template": "anchor.png", "threshold": 1.0, "next": None},
    ]}}

    result = registry.run("match", Image.new("RGB", (8, 8), "gold"))

    assert result["results"][0]["result"]["matched"] is True


def test_template_match_rejects_path_outside_template_resource(tmp_path, monkeypatch):
    template_dir = tmp_path / "templates"
    template_dir.mkdir()
    outside_template = tmp_path / "outside.png"
    Image.new("RGB", (8, 8), "gold").save(outside_template)
    monkeypatch.setattr(pipeline, "get_template_resource_dir", lambda: template_dir)
    registry = PipelineRegistry(tmp_path / "pipelines")
    registry.pipelines = {"match": {"id": "match", "nodes": [
        {"id": "template", "type": "TemplateMatch", "template": "../outside.png", "next": None},
    ]}}

    result = registry.run("match", Image.new("RGB", (8, 8), "gold"))

    assert "template path must remain" in result["results"][0]["error"]

    registry.pipelines["match"]["nodes"][0]["template"] = str(outside_template)
    result = registry.run("match", Image.new("RGB", (8, 8), "gold"))
    assert "template path must remain" in result["results"][0]["error"]


def test_template_match_rejects_external_symlink(tmp_path, monkeypatch):
    template_dir = tmp_path / "templates"
    template_dir.mkdir()
    outside_template = tmp_path / "outside.png"
    Image.new("RGB", (8, 8), "gold").save(outside_template)
    linked_template = template_dir / "linked.png"
    try:
        linked_template.symlink_to(outside_template)
    except OSError as exc:
        pytest.skip(f"symlink unavailable: {exc}")
    monkeypatch.setattr(pipeline, "get_template_resource_dir", lambda: template_dir)
    registry = PipelineRegistry(tmp_path / "pipelines")
    registry.pipelines = {"match": {"id": "match", "nodes": [
        {"id": "template", "type": "TemplateMatch", "template": "linked.png", "next": None},
    ]}}

    result = registry.run("match", Image.new("RGB", (8, 8), "gold"))

    assert "template path must remain" in result["results"][0]["error"]


def test_template_match_rejects_zero_size_roi(tmp_path, monkeypatch):
    template_dir = tmp_path / "templates"
    template_dir.mkdir()
    Image.new("RGB", (8, 8), "gold").save(template_dir / "anchor.png")
    monkeypatch.setattr(pipeline, "get_template_resource_dir", lambda: template_dir)
    registry = PipelineRegistry(tmp_path / "pipelines")
    registry.pipelines = {"match": {"id": "match", "nodes": [
        {"id": "template", "type": "TemplateMatch", "roi": [1, 1, 0, 0], "template": "anchor.png", "next": None},
    ]}}

    result = registry.run("match", Image.new("RGB", (8, 8), "gold"))

    assert "positive dimensions" in result["results"][0]["error"]



def test_pack_opening_has_five_color_slots():
    registry = PipelineRegistry()
    image = Image.new("RGB", (1000, 500), "black")
    draw = ImageDraw.Draw(image)
    for x in (80, 250, 420, 590, 760):
        draw.rectangle((x, 120, x + 130, 370), fill=(255, 215, 0))
    result = registry.run("pack_opening", image)
    assert len(result["results"]) == 5
    assert all(item["result"]["matched"] for item in result["results"])


def test_pack_scan_roi_route_uses_read_only_pipeline(monkeypatch, tmp_path):
    from app import main
    import base64
    import io
    from fastapi.testclient import TestClient

    image = Image.new("RGB", (1000, 500), "black")
    stream = io.BytesIO(); image.save(stream, format="PNG")
    monkeypatch.setattr(main, "DATABASE_PATH", tmp_path / "vision.db")
    with TestClient(main.app) as client:
        response = client.post("/api/packs/scan-roi", json={"image": "data:image/png;base64," + base64.b64encode(stream.getvalue()).decode("ascii")})
    assert response.status_code == 200
    assert len(response.json()["candidates"]) == 5

def test_arena_pipeline_contract_returns_three_roi_results():
    image = Image.new("RGB", (1600, 900), "black")
    result = recognize_screenshot({"capture": image, "pipeline": "arena_draft"}, store=None)
    assert [item["roi"] for item in result] == ["left", "center", "right"]


def _ocr_flow(path, **options):
    nodes = [
        {"id": "read", "type": "OCR", "roi": [0.25, 0.5, 0.5, 0.5],
         "next": "ok", "on_error": "fallback", **options},
        {"id": "ok", "type": "ROI"},
        {"id": "fallback", "type": "ROI"},
    ]
    (path / "flow.json").write_text(json.dumps({"nodes": nodes}), encoding="utf-8")
    return PipelineRegistry(path)


def test_ocr_only_receives_crop_and_follows_regex_edges(tmp_path, monkeypatch):
    registry = _ocr_flow(tmp_path, expected=[r"^法力 \d+$", "费用"])
    monkeypatch.setattr(pipeline, "registry", registry)
    image = Image.new("RGB", (20, 10), "black")
    ImageDraw.Draw(image).rectangle((5, 5, 14, 9), fill="red")
    seen = []

    def read(patch):
        seen.append((patch.size, patch.getcolors()))
        patch.paste("blue", (0, 0, 10, 5))
        return " 法力 10\n"

    rows = pipeline.run_pipeline("flow", image, ocr=read)["results"]
    assert seen == [((10, 5), [(50, (255, 0, 0))])]
    assert image.getpixel((5, 5)) == (255, 0, 0)
    assert rows[0]["result"] == {"matched": True, "text": "法力 10"}
    assert rows[1]["node"] == "ok"
    assert registry.run("flow", image, ocr=lambda _: "空")["results"][1]["node"] == "fallback"
    # A per-run provider never becomes an implicit default on subsequent calls.
    missing = pipeline.run_pipeline("flow", image)
    assert missing["completed"]
    assert missing["results"][0]["result"] == {"matched": False, "degraded": True, "reason": "ocr_unavailable"}
    assert missing["results"][1]["node"] == "fallback"


def test_ocr_unconstrained_text_and_provider_failures(tmp_path):
    image = Image.new("RGB", (20, 10))
    _ocr_flow(tmp_path)
    registry = PipelineRegistry(tmp_path, ocr=lambda _: "  奥术智慧 ")
    assert registry.run("flow", image)["results"][0]["result"] == {"matched": True, "text": "奥术智慧"}
    assert registry.run("flow", image, ocr=lambda _: " ")["results"][1]["node"] == "fallback"

    def broken(_):
        raise RuntimeError("provider internal diagnostics")

    for provider in (broken, lambda _: None):
        rows = registry.run("flow", image, ocr=provider)["results"]
        assert rows[0]["result"]["reason"] == "ocr_failed"
        assert rows[0]["result"]["degraded"] and rows[1]["node"] == "fallback"
        assert "internal diagnostics" not in str(rows)


def test_ocr_fuzzy_score_uses_threshold_and_best_expected(tmp_path):
    registry = _ocr_flow(tmp_path, expected=["冰枪术", "奥术智慧"], match="fuzzy", threshold=0.75)
    image = Image.new("RGB", (20, 20))
    rows = registry.run("flow", image, ocr=lambda _: "奥术智彗")["results"]
    assert rows[0]["result"]["score"] == 0.75
    assert rows[1]["node"] == "ok"
    assert registry.run("flow", image, ocr=lambda _: "奥秘")["results"][1]["node"] == "fallback"


@pytest.mark.parametrize("field", ["action", "Click", "INPUT", "hotKey", "Controller"])
def test_recognition_rejects_forbidden_fields_inside_nested_lists(tmp_path, field):
    with pytest.raises(ValueError, match="forbidden field"):
        _ocr_flow(tmp_path, expected=[{"nested": [{field: "x"}]}])


@pytest.mark.parametrize("overrides", [
    {"type": "unknown"}, {"id": "ok"}, {"next": "lost"}, {"on_error": False},
    {"roi": [0, 0, -1, 1]}, {"roi": [1, 2, 3]}, {"roi": [0, 0, True, 1]},
    {"roi": [0.4, 0.2, 0.8, 0.1]}, {"expected": "["}, {"expected": [1]}, {"match": "unknown"},
    {"threshold": 1.01}, {"type": "ColorMatch", "color": [1, 0, 256]},
    {"type": "ColorMatch", "hsv": {"h": [90, 80], "s": [0, 1], "v": [0, 2]}},
    {"type": "TemplateMatch"}, {"type": "ROI", "min_pixels": 1},
])
def test_schema_rejects_invalid_nodes_before_any_recognition(tmp_path, overrides):
    with pytest.raises(ValueError, match="flow.json"):
        _ocr_flow(tmp_path, **overrides)


def test_invalid_reload_preserves_last_valid_pipeline(tmp_path):
    registry = _ocr_flow(tmp_path)
    path = tmp_path / "flow.json"
    original = json.loads(path.read_text(encoding="utf-8"))
    for invalid in ({"schema_version": 2}, {"start": "absent"}, {"nodes": []}):
        path.write_text(json.dumps({**original, **invalid}), encoding="utf-8")
        with pytest.raises(ValueError):
            registry.reload()
        assert registry.pipelines["flow"]["nodes"] == original["nodes"]


def test_color_and_pixel_roi_fallback_without_matches(tmp_path):
    registry = _ocr_flow(tmp_path, type="ColorMatch", color=[255, 0, 0],
                         roi={"x": 3, "y": 2, "width": 2, "height": 3}, min_pixels=6)
    image = Image.new("RGB", (10, 8), "red")
    assert registry.run("flow", image)["results"][0]["result"] == {"matched": True, "pixels": 6}
    image.putpixel((3, 2), (0, 0, 0))
    rows = registry.run("flow", image)["results"]
    assert rows[0]["result"]["pixels"] == 5
    assert rows[1]["node"] == "fallback"


def test_capture_is_explicit_and_supplied_pixels_take_priority(monkeypatch):
    image = Image.new("RGB", (16, 9))
    calls = []

    class Provider:
        def capture(self):
            calls.append("capture")
            return image

    provider = Provider()
    assert isinstance(provider, capture.ReadOnlyWindowCapturer)
    monkeypatch.setattr(capture, "find_spec", lambda name: calls.append(name))
    assert capture.capture_client_image(image, capturer=provider) is image
    assert capture.capture_client_image(image) is image
    assert calls == []
    assert capture.capture_client_image(capturer=provider) is image
    assert calls == ["capture"]
    with pytest.raises(ValueError, match="PIL"):
        capture.capture_client_image()
    with pytest.raises(ValueError, match="PIL"):
        capture.capture_client_image("not an image")


def test_backend_discovery_is_lazy_and_only_checks_windows_capture(monkeypatch):
    probes = []

    def discover(name):
        probes.append(name)
        return object()

    monkeypatch.setattr(capture, "find_spec", discover)
    monkeypatch.setattr(capture.sys, "platform", "linux")
    assert capture.detect_capture_backend() is None and probes == []
    monkeypatch.setattr(capture.sys, "platform", "win32")
    assert capture.detect_capture_backend() == "windows_capture"
    assert probes == ["windows_capture"]
    monkeypatch.setattr(capture, "find_spec", lambda _: None)
    assert capture.detect_capture_backend() is None
    image = Image.new("RGB", (4, 2))
    assert capture.capture_client_image(image) is image


def test_map_box_uses_logical_dpi_units_and_requires_two_black_bars():
    image = Image.new("RGB", (240, 90), "black")
    ImageDraw.Draw(image).rectangle((40, 0, 199, 89), fill="white")
    mapped = WindowCaptureAdapter.map_client_image(image, (160, 90), dpi_scale=2, ultrawide=True)
    assert mapped.content_box == (40, 0, 200, 90)
    assert mapped.map_box((0, 0, 240, 90)) == (20, 0, 100, 45)
    assert mapped.map_box((0, 0, 30, 80)) == (20, 0, 20, 40)
    ImageDraw.Draw(image).rectangle((200, 0, 239, 89), fill="red")
    assert WindowCaptureAdapter.map_client_image(image, (160, 90), ultrawide=True).content_box == (0, 0, 240, 90)
    with pytest.raises(ValueError, match="dpi_scale"):
        WindowCaptureAdapter.map_client_image(image, (160, 90), dpi_scale=float("nan"))
