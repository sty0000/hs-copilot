"""Exercise the release boundary with a synthetic workspace."""
import json
from pathlib import Path

import pytest


def test_release_versions_agree():
    from app.main import app

    frontend = Path(__file__).resolve().parents[2] / "frontend"
    package = json.loads((frontend / "package.json").read_bytes())
    lock = json.loads((frontend / "package-lock.json").read_bytes())
    assert app.version == package["version"] == lock["version"] == lock["packages"][""]["version"]


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import stage_portable as stage

    def write(rel, data="public"):
        path = tmp_path / rel
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(data, encoding="utf8")

    for path in (*stage.PUBLIC, "LICENSE", "backend/app/main.py", "frontend/build/icon.ico",
                 "renderer/assets/index-A.js", "renderer/assets/index-B.css"):
        write(path)
    for name in stage.SHELL:
        write("frontend/electron/" + name)
    for path in ("backend/data/hs-copilot.db", "backend/data/hs-copilot.db-wal",
                 "backend/app/untracked.py", "frontend/electron/extra.cjs", "backend/.env",
                 "renderer/assets/index-extra.js", "renderer/trace.log", "resources/model.gguf",
                 "resources/pipelines/notes.json", "frontend/node_modules/other/index.js"):
        write(path, "private-record")
    write("frontend/package.json", '{"name":"sample","version":"1.2.3","secret":"private-record"}')
    write("frontend/node_modules/electron/package.json", '{"version":"45.6.1"}')
    write("renderer/index.html", '<script src="./assets/index-A.js"></script><link href="./assets/index-B.css">')
    monkeypatch.setattr(stage, "stage_python", lambda src, dst: dst.mkdir())
    return stage, tmp_path, tmp_path / "renderer", tmp_path / "stage"


def test_only_explicit_release_inputs_are_staged(workspace):
    stage, root, dist, out = workspace
    stage.stage(root, dist, out, ["backend/app/main.py"])
    manifest = (out / "files.txt").read_text(encoding="utf8").splitlines()
    for item in manifest:
        assert b"private-record" not in (out / "app" / item).read_bytes()
    assert "payload/backend/app/main.py" in manifest
    assert "dist/assets/index-A.js" in manifest
    assert "electron/preload.cjs" in manifest
    assert "electron/overlay-preferences.cjs" in manifest
    config = json.loads((out / "app/package.json").read_bytes())
    assert config["build"]["win"]["signExecutable"] is False
    assert "dependencies" not in config and "scripts" not in config
    assert {item["from"] for item in config["build"]["extraResources"]} == {"payload", "build/icon.ico"}
    with pytest.raises(FileExistsError):
        stage.stage(root, dist, out, ["backend/app/main.py"])


@pytest.mark.parametrize("path", ["backend/app/../data/personal.py", "backend/app/secret.db"])
def test_reject_unexpected_module_paths(workspace, path):
    stage, root, dist, out = workspace
    with pytest.raises(ValueError, match="unexpected backend module"):
        stage.stage(root, dist, out, [path])
