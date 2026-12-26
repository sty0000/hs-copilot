"""Build a Windows x64 candidate from a local Electron archive and a fresh stage."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import stat
import subprocess
from zipfile import ZIP_DEFLATED, ZipFile

import stage_portable as portable


def _tracked(root: Path) -> list[str]:
    files = subprocess.check_output(["git", "ls-files", "-z", "--", "backend/app/*.py"], cwd=root)
    return [name for name in files.decode("utf-8").split("\0") if name]


def _reserve(name: str, used: set[str]) -> None:
    # Windows also folds case and treats trailing dots and spaces as aliases.
    for part in name.split("/"):
        if (not re.fullmatch(r"[\w.+ -]+", part) or part.endswith((".", " "))
                or re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?", part)):
            raise ValueError("unsafe archive path")
    if name.casefold() in used:
        raise ValueError("duplicate archive path")
    used.add(name.casefold())


def _copy(archive, name, source, inventory):
    digest = hashlib.sha256()
    with archive.open(name, "w") as out:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
            out.write(chunk)
    inventory.append(f"{digest.hexdigest()}  {name}\n")


def build(root: Path, electron: Path, dist: Path, target: Path) -> Path:
    package = "frontend/node_modules/electron/"
    version = json.loads(portable._file(root, package + "package.json").read_bytes())["version"]
    checksums = json.loads(portable._file(root, package + "checksums.json").read_bytes())
    expected = checksums[f"electron-v{version}-win32-x64.zip"]
    with electron.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError("Electron archive does not match the installed Windows x64 release")
        stream.seek(0)
        with ZipFile(stream) as runtime:
            return _assemble(root, runtime, dist, target)


def _assemble(root: Path, runtime: ZipFile, dist: Path, target: Path) -> Path:
    used = set()
    entries = {}
    for member in runtime.infolist():
        if stat.S_ISLNK(member.external_attr >> 16) or member.orig_filename != member.filename:
            raise ValueError("unexpected archive link or name")
        if member.is_dir() or member.filename == "resources/default_app.asar":
            _reserve(member.filename.removesuffix("/"), used)
            continue
        name = "HS Copilot.exe" if member.filename == "electron.exe" else member.filename
        _reserve(name, used)
        entries[name] = member
    if "electron.exe" not in runtime.namelist() or "LICENSE" not in entries:
        raise ValueError("incomplete Electron archive")

    target.mkdir(parents=True, exist_ok=False)
    stage = target / "stage"
    portable.stage(root, dist, stage, _tracked(root))
    app = stage / "app"
    manifest = json.loads(portable._file(app, "package.json").read_bytes())
    metadata = {key: manifest[key] for key in ("name", "version", "main")}
    metadata["productName"] = manifest["build"]["productName"]
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:-[\w.-]+)?", metadata["version"]):
        raise ValueError("invalid application version")

    files = {}
    _reserve("resources/app/package.json", used)
    for rel in (stage / "files.txt").read_text(encoding="utf-8").splitlines():
        if rel == "package.json":
            continue
        if rel.startswith("payload/"):
            name = "resources/" + rel.removeprefix("payload/")
        elif rel == "build/icon.ico":
            name = "resources/" + rel
        elif rel in manifest["build"]["files"] and rel.startswith(("dist/", "electron/")):
            name = "resources/app/" + rel
        else:
            raise ValueError("unexpected staged resource")
        _reserve(name, used)
        files[name] = portable._file(app, rel)

    output = target / f"HS-Copilot-{metadata['version']}-win-x64.zip"
    inventory = []
    with ZipFile(output, "x", compression=ZIP_DEFLATED, compresslevel=3) as archive:
        for name, member in entries.items():
            with runtime.open(member) as source:
                _copy(archive, name, source, inventory)
        for name, path in files.items():
            with path.open("rb") as source:
                _copy(archive, name, source, inventory)
        _copy(archive, "resources/app/package.json", io.BytesIO(json.dumps(metadata).encode()), inventory)
    with output.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    with (target / "inventory.txt").open("x", encoding="utf-8", newline="\n") as listing:
        listing.write(f"{digest}  {output.name}\n")
        listing.writelines(inventory)
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--electron", type=Path, required=True)
    parser.add_argument("--dist", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    args = parser.parse_args()
    print(build(portable.ROOT, args.electron, args.dist.absolute(), args.target.absolute()).name)
