"""Exercise packaging with synthetic CPython and wheel files only."""
import base64
import csv
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import stage_python as st

    assert {"pytest", "packaging", "colorama"}.isdisjoint(st.PACKAGES)
    monkeypatch.setattr(st, "PACKAGES", {"example": ("example",)})
    source = tmp_path / "embed"
    site = source / st.SITE
    dist = site / "example-1.0.dist-info"
    dist.mkdir(parents=True)
    for name in st.CORE:
        (source / name).write_bytes(b"runtime")
    marker = b"private-fixture"
    (source / "python313._pth").write_bytes(marker)
    (site / "extra.pth").write_bytes(marker)
    (source / "personal.log").write_bytes(marker)
    with (dist / "RECORD").open("w", encoding="utf8", newline="") as fh:
        writer = csv.writer(fh)
        for name, data in {
            f"{dist.name}/METADATA": b"Name: example",
            f"{dist.name}/licenses/LICENSE": b"public",
            f"{dist.name}/direct_url.json": marker,
            "example/__init__.py": b"pass",
            "example/tests/test.py": marker,
            "example/notes.txt": marker,
            "example/endpoints.json": marker,
            "example/__pycache__/module.pyc": marker,
            "example/credentials.pem": marker,
            "example/weights.gguf": marker,
        }.items():
            path = site / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            writer.writerow([name, "sha256=" + digest, len(data)])
        writer.writerow(["../../bin/example.exe", "", ""])
    (site / "example/untracked.py").write_bytes(marker)
    return st, source, tmp_path / "python", dist / "RECORD"


def test_only_runtime_files_reach_staging(runtime):
    st, source, target, record = runtime
    st.stage_python(source, target)
    assert (target / "python313._pth").read_text().splitlines() == [
        "python313.zip", ".", "Lib/site-packages", "../backend",
    ]
    dest = target / st.SITE
    assert {p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()} == {
        "example/__init__.py", "example-1.0.dist-info/METADATA", "example-1.0.dist-info/licenses/LICENSE",
    }
    assert all(b"private-fixture" not in p.read_bytes() for p in target.rglob("*") if p.is_file())
    with pytest.raises(FileExistsError):
        st.stage_python(source, target)


@pytest.mark.parametrize("unsafe", ["../private.py", "/outside.py", "example/../secret.py",
                                    "example/C:/secret.py", "example/private:stream.py", r"example\file.py"])
def test_wheel_rejects_unsafe_paths(runtime, unsafe):
    st, source, target, record = runtime
    with record.open("a", encoding="utf8", newline="") as fh:
        csv.writer(fh).writerow([unsafe, "", ""])
    with pytest.raises(ValueError, match="unsafe wheel path"):
        st.stage_python(source, target)


def test_wheel_rejects_modified_module(runtime):
    st, source, target, _ = runtime
    (source / st.SITE / "example/__init__.py").write_bytes(b"fail")
    with pytest.raises(ValueError, match="RECORD mismatch"):
        st.stage_python(source, target)


def test_wheel_rejects_hard_link(runtime, monkeypatch):
    st, source, target, _ = runtime
    module = source / st.SITE / "example/__init__.py"
    try:
        (source / "alias").hardlink_to(module)
    except PermissionError:
        # Some Windows sandbox tokens cannot create links. Exercise the same
        # guard with a simulated link count even under those tokens.
        original = Path.lstat

        def metadata(path):
            info = original(path)
            return SimpleNamespace(st_mode=info.st_mode, st_nlink=2) if path == module else info

        monkeypatch.setattr(Path, "lstat", metadata)
    with pytest.raises(ValueError, match="unexpected runtime file"):
        st.stage_python(source, target)


def test_masked_profile_only_passes_when_original_matches_wheel(runtime):
    st, source, target, record = runtime
    name = "example/profile.py"
    original = b"# C:\\Users\\example"
    masked = b"# %USERPROFILE%\\\\example"
    digest = base64.urlsafe_b64encode(hashlib.sha256(original).digest()).rstrip(b"=").decode()
    with record.open("a", encoding="utf8", newline="") as fh:
        csv.writer(fh).writerow([name, "sha256=" + digest, len(original)])
    (source / st.SITE / name).write_bytes(masked)
    st.stage_python(source, target)
    assert (target / st.SITE / name).read_bytes() == masked
