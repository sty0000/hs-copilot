"""Stage the Windows CPython 3.13 runtime from an existing wheel installation."""
from __future__ import annotations

import base64
import csv
import hashlib
import re
import stat
from pathlib import Path


CORE = """
python.exe python3.dll python313.dll python313.zip LICENSE.txt
vcruntime140.dll vcruntime140_1.dll sqlite3.dll libcrypto-3.dll libffi-8.dll libssl-3.dll
_asyncio.pyd _bz2.pyd _ctypes.pyd _decimal.pyd _elementtree.pyd _hashlib.pyd _lzma.pyd
_multiprocessing.pyd _overlapped.pyd _queue.pyd _socket.pyd _sqlite3.pyd _ssl.pyd
_uuid.pyd _wmi.pyd _zoneinfo.pyd pyexpat.pyd select.pyd unicodedata.pyd winsound.pyd
""".split()

# Wheel distribution names need not match the packages they install.
PACKAGES = {name: (name,) for name in """
aniso8601 annotated_doc annotated_types anyio certifi charset_normalizer click
fastapi h11 hearthstone hslog httpcore httptools httpx idna imagehash mss
pydantic pydantic_core requests starlette typing_inspection urllib3 uvicorn watchfiles websockets
""".split()}
PACKAGES.update({
    "numpy": ("numpy", "numpy.libs"),
    "opentelemetry_api": ("opentelemetry",),
    "pillow": ("PIL",),
    "python_dotenv": ("dotenv",),
    "pywavelets": ("pywt",),
    "pyyaml": ("yaml", "_yaml"),
    "scipy": ("scipy", "scipy.libs"),
    "typing_extensions": ("typing_extensions.py",),
})
SITE = Path("Lib/site-packages")
LICENSES = {
    "LICENSE", "LICENSE.txt", "LICENSE.md", "LICENSE-MIT", "LICENSE.APACHE", "LICENSE.BSD",
    "LICENSE_numpy.txt", "LICENSE_scipy.txt", "COPYING", "NOTICE", "dragon4_LICENSE.txt", "LICENSE_DOP",
}


def _check_path(path: Path) -> None:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"linked runtime path: {path.name}")
    if not stat.S_ISDIR(info.st_mode) and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise ValueError(f"unexpected runtime file: {path.name}")


def _included(path: str, dist: str, roots: tuple[str, ...]) -> bool:
    # pip also records launchers outside site-packages. Never follow them.
    if re.fullmatch(r"\.\./\.\./bin/[\w.-]+\.(exe|py)", path) or path == "../../images/imagehash.png":
        return False
    parts = path.split("/")
    if any(not re.fullmatch(r"[\w.+ -]+", part) or part.endswith((".", " "))
           or re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?", part) for part in parts):
        raise ValueError("unsafe wheel path")
    if any(p.startswith(".") or p.lower() in {"tests", "test", "__pycache__", "bin"} for p in parts):
        return False
    if parts[0] == dist:
        return parts[1:] in (["METADATA"], ["entry_points.txt"]) or parts[-1] in LICENSES
    if parts[0] not in roots:
        return False
    return (
        parts[-1] in LICENSES
        or (parts[-1].endswith((".py", ".pyd", ".dll")) and not parts[-1].startswith("test_"))
        or path in {"certifi/cacert.pem", "scipy/stats/_sobol_direction_numbers.npz"}
    )


def _matches_record(data: bytes, checksum: str, size: str) -> bool:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
    return checksum == f"sha256={digest}" and size == str(len(data))


def _copy_package(site: Path, dest: Path, name: str, roots: tuple[str, ...]) -> None:
    matches = [item for item in site.glob("*.dist-info") if item.name.split("-", 1)[0].lower() == name]
    if len(matches) != 1 or not re.fullmatch(r"[\w.]+-[\w.+]+\.dist-info", matches[0].name):
        raise ValueError(f"expected one installed distribution for {name}")
    dist = matches[0]
    _check_path(dist)
    record = dist / "RECORD"
    _check_path(record)
    seen = set()
    with record.open(encoding="utf-8", newline="") as fh:
        for path, checksum, size in csv.reader(fh):
            if not _included(path, dist.name, roots):
                continue
            file = site / path
            for parent in reversed(file.relative_to(site).parents):
                if parent != Path("."):
                    _check_path(site / parent)
            _check_path(file)
            data = file.read_bytes()
            if not _matches_record(data, checksum, size):
                # prepare-embed-python.ps1 masks Windows profile prefixes. Verify
                # the original wheel bytes in memory, ship only the masked form.
                original = data.replace(b"%USERPROFILE%\\\\", b"C:\\Users\\")
                if not path.endswith(".py") or not _matches_record(original, checksum, size):
                    raise ValueError(f"wheel RECORD mismatch: {path}")
            target = dest / path
            target.parent.mkdir(exist_ok=True, parents=True)
            with target.open("xb") as out:
                out.write(data)
            seen.add(path)
    if f"{dist.name}/METADATA" not in seen or not any(p.split("/")[0] in roots for p in seen):
        raise ValueError(f"incomplete wheel RECORD: {name}")


def stage_python(source: Path, target: Path) -> None:
    """Only build in a new directory. A failed stage must not be packaged."""
    for path in (source.parent, source, source / "Lib", source / SITE, target.parent):
        _check_path(path)
    target.mkdir()
    for filename in CORE:
        file = source / filename
        _check_path(file)
        with (target / filename).open("xb") as out:
            out.write(file.read_bytes())
    for name, roots in PACKAGES.items():
        _copy_package(source / SITE, target / SITE, name, roots)
    with (target / "python313._pth").open("x", encoding="ascii") as fh:
        fh.write("python313.zip\n.\nLib/site-packages\n../backend\n")
