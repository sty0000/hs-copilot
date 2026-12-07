from __future__ import annotations

import json

import pytest
from PIL import Image, ImageDraw

from app.arena.vision import recognize_screenshot
from app.vision import pipeline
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
