from __future__ import annotations

import asyncio
import configparser
import hashlib
import os
import re
import sys
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import BinaryIO
from pathlib import Path

LOG_NAMES = ("Power.log", "LoadingScreen.log", "Decks.log", "Arena.log")
SESSION_PATTERN = re.compile(r"^Hearthstone_(\d{4}_\d{2}_\d{2}_\d{2}_\d{2}_\d{2})$")
_REGISTRY_UNINSTALL_KEYS = (
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Hearthstone",
    r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\Hearthstone",
)
_REGISTRY_CACHE: tuple[float, tuple[Path, ...]] = (0.0, ())
_REGISTRY_TTL_SECONDS = 30.0

LOG_CONFIG_SNIPPET = (
    "[Power]\n"
    "LogLevel=1\n"
    "FilePrinting=True\n"
    "ConsolePrinting=False\n"
    "ScreenPrinting=False\n"
    "Verbose=True\n\n"
    "[Decks]\n"
    "LogLevel=1\n"
    "FilePrinting=True\n"
    "ConsolePrinting=False\n"
    "ScreenPrinting=False\n"
)


def inspect_log_config() -> dict:
    """Read-only check of %LOCALAPPDATA%\\Blizzard\\Hearthstone\\log.config without exposing paths."""
    if "HS_LOGS_DIR" in os.environ:
        return {"status": "override", "missing": []}
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        return {"status": "unknown", "missing": []}
    config_path = Path(local_app_data) / "Blizzard" / "Hearthstone" / "log.config"
    if not config_path.is_file():
        return {"status": "missing", "missing": ["Power.FilePrinting", "Power.Verbose", "Decks.FilePrinting"]}
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        with config_path.open("r", encoding="utf-8-sig", errors="replace") as handle:
            parser.read_file(handle)

        def enabled(section: str, key: str) -> bool:
            for name in parser.sections():
                if name.strip().lower() == section:
                    raw = parser.get(name, key, fallback="").strip().lower()
                    return raw in {"true", "1", "yes"}
            return False

        missing: list[str] = []
        if not enabled("power", "fileprinting"):
            missing.append("Power.FilePrinting")
        if not enabled("power", "verbose"):
            missing.append("Power.Verbose")
        if not enabled("decks", "fileprinting"):
            missing.append("Decks.FilePrinting")
        return {"status": "incomplete" if missing else "ok", "missing": missing}
    except (OSError, configparser.Error):
        return {"status": "unreadable", "missing": []}


def _registry_logs_roots() -> Iterable[Path]:
    """从已知 Hearthstone 卸载项只读推导 Logs 目录（带 30 秒缓存）。"""
    global _REGISTRY_CACHE
    if sys.platform != "win32":
        return ()
    now = time.monotonic()
    cached_at, cached_roots = _REGISTRY_CACHE
    if cached_at and now - cached_at < _REGISTRY_TTL_SECONDS:
        return cached_roots
    try:
        import winreg
    except ImportError:
        return ()

    roots: list[Path] = []
    for subkey in _REGISTRY_UNINSTALL_KEYS:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey) as key:
                install_location, _ = winreg.QueryValueEx(key, "InstallLocation")
        except OSError:
            continue
        if isinstance(install_location, str) and install_location.strip():
            roots.append(Path(install_location) / "Logs")
    _REGISTRY_CACHE = (now, tuple(roots))
    return _REGISTRY_CACHE[1]


def _candidate_logs_roots() -> Iterable[Path]:
    local_app_data = os.environ.get("LOCALAPPDATA")
    program_data = os.environ.get("PROGRAMDATA")
    program_files = os.environ.get("PROGRAMFILES")
    program_files_x86 = os.environ.get("PROGRAMFILES(X86)")
    for base in (local_app_data, program_data, program_files, program_files_x86):
        if base:
            root = Path(base)
            yield root / "Blizzard" / "Hearthstone" / "Logs"
            yield root / "Hearthstone" / "Logs"
            yield root / "Battle.net" / "Hearthstone" / "Logs"


def discover_logs_roots(extra_roots: Iterable[str | Path] = ()) -> list[Path]:
    """返回可访问的 Logs 根目录；不会创建、修改或删除用户文件。"""
    override = os.environ.get("HS_LOGS_DIR")
    if override is not None:
        candidates = [Path(override).expanduser()] if override.strip() else []
    else:
        candidates = [Path(item).expanduser() for item in extra_roots]
        candidates.extend(_registry_logs_roots())
        candidates.extend(_candidate_logs_roots())

    found: list[Path] = []
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved.is_dir() and resolved not in found:
            found.append(resolved)
    return found


def newest_session(logs_root: str | Path) -> Path | None:
    root = Path(logs_root)
    sessions: list[tuple[str, Path]] = []
    try:
        children = list(root.iterdir())
    except OSError:
        return None
    for child in children:
        if not child.is_dir():
            continue
        match = SESSION_PATTERN.match(child.name)
        if match:
            sessions.append((match.group(1), child))
    return max(sessions, key=lambda item: item[0])[1] if sessions else None


def _cursor_marker(handle: BinaryIO, end: int) -> bytes:
    """Detect a rewritten prefix with bounded IO and without retaining log text."""
    handle.seek(0)
    marker = hashlib.blake2s(handle.read(min(end, 512)))
    if end > 512:
        start = max(512, end - 512)
        handle.seek(start)
        marker.update(handle.read(end - start))
    return marker.digest()


class HearthstoneLogWatcher:
    """轮询最新日志会话，只读增量读取并回调原始日志行。"""

    LOG_NAMES = LOG_NAMES

    def __init__(
        self,
        roots: Iterable[str | Path] = (),
        callback: Callable[[str, str, Path], Awaitable[None] | None] | None = None,
        interval: float = 0.5,
    ) -> None:
        self._configured_roots = [Path(root).expanduser() for root in roots]
        self.callback = callback
        self.interval = max(0.05, interval)
        self.active_root: Path | None = None
        self.active_session: Path | None = None
        self._offsets: dict[Path, int] = {}
        self.power_mtime: float | None = None
        self.power_reset = False
        self.deck_reset = False
        self._identities: dict[str, tuple[int, int]] = {}
        self._markers: dict[str, bytes] = {}
        self._stop = asyncio.Event()
        self._discovery = self._discovery_summary(None)

    def _discovery_summary(self, root_count: int | None) -> dict:
        return {
            "source": "override" if "HS_LOGS_DIR" in os.environ else "auto",
            "root_count": root_count,
            "session_found": self.active_session is not None,
            "power_found": self.power_mtime is not None,
        }

    @property
    def discovery(self) -> dict:
        """Return only the last completed poll, without rescanning or exposing paths."""
        return self._discovery.copy()

    @property
    def discovered_roots(self) -> list[Path]:
        return discover_logs_roots(self._configured_roots)

    def stop(self) -> None:
        self._stop.set()

    async def poll_once(self) -> list[tuple[str, str, Path]]:
        events, discovery = await asyncio.to_thread(self._read_events)
        if self.callback:
            for event in events:
                result = self.callback(*event)
                if asyncio.iscoroutine(result):
                    await result
        self._discovery = discovery
        return events

    def _read_events(self) -> tuple[list[tuple[str, str, Path]], dict]:
        self.power_mtime = None
        self.power_reset = False
        self.deck_reset = False
        roots = self.discovered_roots
        events: list[tuple[str, str, Path]] = []
        sessions = [(session, root) for root in roots if (session := newest_session(root))]
        if not sessions:
            self.active_root = None
            self.active_session = None
            return events, self._discovery_summary(len(roots))
        session, root = max(sessions, key=lambda item: item[0].name)
        if session != self.active_session:
            self._offsets.clear()
            self._identities.clear()
            self._markers.clear()
            self.active_session = session
        self.active_root = root
        for name in LOG_NAMES:
            path = session / name
            try:
                with path.open("rb") as handle:
                    stat = os.fstat(handle.fileno())
                    offset = self._offsets.get(path, 0)
                    if name in ("Power.log", "Decks.log"):
                        identity = (stat.st_dev, stat.st_ino)
                        # A truncate followed by a rewrite may already have
                        # passed our cursor by the next poll, on the same inode.
                        if (stat.st_size < offset or identity != self._identities.get(name, identity)
                                or (offset and _cursor_marker(handle, offset) != self._markers[name])):
                            if name == "Power.log":
                                self.power_reset = True
                            else:
                                self.deck_reset = True
                            offset = 0
                    elif stat.st_size < offset:
                        offset = 0
                    handle.seek(offset)
                    lines = handle.readlines()
                    # A writer can be halfway through a tag or UTF-8 code point.
                    partial = lines.pop() if lines and not lines[-1].endswith(b"\n") else b""
                    end = handle.tell() - len(partial)
                    if name in ("Power.log", "Decks.log"):
                        if end != offset or not offset:
                            self._markers[name] = _cursor_marker(handle, end)
                        self._identities[name] = identity
                    self._offsets[path] = end
                if name == "Power.log":
                    self.power_mtime = stat.st_mtime
            except OSError:
                if name == "Decks.log" and name in self._identities:
                    self.deck_reset = True
                    self._identities.pop(name)
                    self._markers.pop(name)
                    self._offsets.pop(path, None)
                continue
            for line in lines:
                events.append((name, line.rstrip(b"\r\n").decode("utf-8", errors="replace"), path))
        return events, self._discovery_summary(len(roots))

    async def run(self) -> None:
        while not self._stop.is_set():
            await self.poll_once()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                pass


if __name__ == "__main__":
    roots = discover_logs_roots(sys.argv[1:])
    for root in roots:
        print(root)
