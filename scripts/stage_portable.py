"""Prepare a fresh Electron Builder project without enumerating application data."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess

from stage_python import stage_python


ROOT = Path(__file__).resolve().parents[1]
SHELL = ("main.cjs", "preload.cjs", "runtime-paths.cjs", "overlay-preferences.cjs")
PUBLIC = ("backend/app/game/calibrated_weights.json",
          "resources/pipelines/arena_draft.json", "resources/pipelines/pack_opening.json")


def _file(root: Path, rel: str) -> Path:
    path = root / rel
    if (not path.is_relative_to(root) or path.resolve(strict=True) != path.absolute()
            or not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError(f"expected a regular, unlinked file: {rel}")
    return path


def _copy(root: Path, rel: str, destination: Path) -> None:
    source = _file(root, rel)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as src, destination.open("xb") as dst:
        shutil.copyfileobj(src, dst)


def stage(root: Path, dist: Path, target: Path, tracked: list[str]) -> None:
    target.mkdir(parents=True, exist_ok=False)
    app = target / "app"
    extra = app / "payload"
    for path in [*PUBLIC, *sorted(tracked)]:
        if path not in PUBLIC and not re.fullmatch(r"backend/app/(?:[A-Za-z_]\w*/)*[A-Za-z_]\w*\.py", path):
            raise ValueError(f"unexpected backend module: {path}")
        _copy(root, path, extra / path)
    if not (extra / "backend/app/main.py").is_file():
        raise ValueError("missing backend entry point")
    for name in SHELL:
        _copy(root, f"frontend/electron/{name}", app / "electron" / name)
    _copy(root, "frontend/build/icon.ico", app / "build/icon.ico")
    _copy(root, "LICENSE", extra / "LICENSE.txt")

    # Only the entry's own compiled chunks are allowed. Do not copy Vite
    # public files, source maps or old builds alongside the current UI.
    _copy(dist, "index.html", app / "dist/index.html")
    index = (app / "dist/index.html").read_text(encoding="utf-8")
    assets = re.findall(r'(?:src|href)="\./(assets/index-[\w-]+\.(?:css|js))"', index)
    if sorted(Path(path).suffix for path in assets) != [".css", ".js"]:
        raise ValueError("unexpected renderer entry assets")
    for path in assets:
        _copy(dist, path, app / "dist" / path)

    package = json.loads(_file(root, "frontend/package.json").read_bytes())
    electron = json.loads(_file(root, "frontend/node_modules/electron/package.json").read_bytes())
    stage_python(root / "runtime/python-embed", extra / "python")
    # Build metadata is reconstructed here. No development dependencies, hooks,
    # node_modules or caller-specified resource roots enter the packaged app.
    manifest = {
        "name": package["name"], "version": package["version"], "main": "electron/main.cjs",
        "build": {
            "appId": "com.hscopilot.desktop", "productName": "HS Copilot",
            "electronVersion": electron["version"], "asar": True, "npmRebuild": False,
            "directories": {"output": "../release"},
            "files": ["package.json", *("electron/" + f for f in SHELL),
                      "dist/index.html", *("dist/" + a for a in assets)],
            "extraResources": [{"from": "payload", "to": ".", "filter": ["**/*"]},
                               {"from": "build/icon.ico", "to": "build/icon.ico"}],
            "win": {"icon": "build/icon.ico", "signExecutable": False,
                    "target": [{"target": "portable", "arch": ["x64"]}]},
            "portable": {"artifactName": "${productName}-${version}-portable.${ext}"},
        },
    }
    (app / "package.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    files = sorted(p.relative_to(app).as_posix() for p in app.rglob("*") if p.is_file())
    (target / "files.txt").write_text("\n".join(files) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    args = parser.parse_args()
    tracked = subprocess.check_output(
        ["git", "ls-files", "-z", "--", "backend/app/*.py"], cwd=ROOT,
    ).decode("utf-8").split("\0")
    stage(ROOT, args.dist.absolute(), args.target, [path for path in tracked if path])


if __name__ == "__main__":
    main()
