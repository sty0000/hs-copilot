"""Small synthetic Electron archives and a disposable staging directory."""
import hashlib
import json
from zipfile import ZipFile

import pytest

from test_stage_portable import workspace


@pytest.fixture
def candidate(workspace, monkeypatch):
    stage, root, dist, out = workspace
    import offline_zip

    monkeypatch.setattr(offline_zip, "_tracked", lambda _: ["backend/app/main.py"])

    def fake_runtime(src, dst):
        dst.mkdir()
        (dst / "python.exe").write_bytes(b"synthetic")

    monkeypatch.setattr(stage, "stage_python", fake_runtime)

    def prepare(extra=None):
        cached = root / "runtime.zip"
        with ZipFile(cached, "x") as runtime:
            for name in ("electron.exe", "LICENSE", "LICENSES.chromium.html", "locales/zh-CN.pak",
                         "electron_wer.dll", "resources/default_app.asar"):
                runtime.writestr(name, name.encode())
            if extra:
                runtime.writestr(extra, b"unexpected")
        checksum = hashlib.sha256(cached.read_bytes()).hexdigest()
        (root / "frontend/node_modules/electron/checksums.json").write_text(
            json.dumps({"electron-v45.6.1-win32-x64.zip": checksum}), encoding="utf-8")
        return cached, lambda: offline_zip.build(root, cached, dist, out)

    return prepare


def test_offline_zip_has_only_runtime_and_staged_resources(candidate):
    _, build = candidate()
    output = build()
    assert output.name == "HS-Copilot-1.2.3-win-x64.zip"
    inventory = (output.parent / "inventory.txt").read_text(encoding="utf-8").splitlines()
    assert inventory[0] == f"{hashlib.sha256(output.read_bytes()).hexdigest()}  {output.name}"
    with ZipFile(output) as archive:
        assert archive.read("HS Copilot.exe") == b"electron.exe"
        assert {"LICENSE", "LICENSES.chromium.html", "electron_wer.dll", "locales/zh-CN.pak",
                "resources/build/icon.ico", "resources/app/electron/main.cjs", "resources/app/dist/index.html",
                "resources/app/dist/assets/index-A.js", "resources/backend/app/main.py",
                "resources/python/python.exe", "resources/LICENSE.txt"} <= set(archive.namelist())
        assert not {"electron.exe", "resources/default_app.asar"} & set(archive.namelist())
        assert json.loads(archive.read("resources/app/package.json")) == {
            "name": "sample", "version": "1.2.3", "main": "electron/main.cjs", "productName": "HS Copilot",
        }
        assert len(inventory) == len(archive.namelist()) + 1
        for name in archive.namelist():
            content = archive.read(name)
            assert b"private-record" not in content
            assert f"{hashlib.sha256(content).hexdigest()}  {name}" in inventory
    with pytest.raises(FileExistsError):
        build()


def test_mismatched_electron_is_rejected_before_staging(candidate):
    cached, build = candidate()
    with cached.open("ab") as archive:
        archive.write(b"modified")
    with pytest.raises(ValueError, match="Electron archive"):
        build()
    assert not (cached.parent / "stage").exists()


@pytest.mark.parametrize("extra", ["../escape", "/absolute", "C:/drive", "payload:stream",
                                   "folder/../outside", "license", "HS Copilot.exe", "resources/app/package.json"])
def test_unsafe_paths_and_case_insensitive_collisions_are_rejected(candidate, extra):
    _, build = candidate(extra)
    with pytest.raises(ValueError, match="archive"):
        build()
