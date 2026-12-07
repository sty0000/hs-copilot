import asyncio
from pathlib import Path

import app.logs.watcher as watcher_module
from app.logs import HearthstoneLogWatcher, discover_logs_roots, newest_session


def test_newest_session_and_incremental_read(tmp_path: Path, monkeypatch):
    root = tmp_path / "Logs"
    monkeypatch.setenv("HS_LOGS_DIR", str(root))
    old = root / "Hearthstone_2026_01_01_01_00_00"
    new = root / "Hearthstone_2026_01_02_01_00_00"
    new.mkdir(parents=True)
    old.mkdir(parents=True)
    assert newest_session(root) == new
    (new / "Power.log").write_text("DAMAGE player=opponent amount=3\n", encoding="utf-8")
    watcher = HearthstoneLogWatcher([root])
    first = asyncio.run(watcher.poll_once())
    assert [(name, line) for name, line, _ in first] == [("Power.log", "DAMAGE player=opponent amount=3")]
    assert asyncio.run(watcher.poll_once()) == []
    with (new / "Power.log").open("a", encoding="utf-8") as handle:
        handle.write("TURN_START turn=2\n")
    second = asyncio.run(watcher.poll_once())
    assert [(name, line) for name, line, _ in second] == [("Power.log", "TURN_START turn=2")]


def test_hs_logs_dir_is_the_only_override(monkeypatch, tmp_path: Path):
    override = tmp_path / "override" / "Logs"
    configured = tmp_path / "configured" / "Logs"
    override.mkdir(parents=True)
    configured.mkdir(parents=True)
    monkeypatch.setenv("HS_LOGS_DIR", str(override))
    monkeypatch.setattr(watcher_module, "_registry_logs_roots", lambda: [tmp_path / "registry" / "Logs"])
    assert discover_logs_roots([configured]) == [override.resolve()]


def test_invalid_hs_logs_dir_does_not_fall_back(monkeypatch, tmp_path: Path):
    configured = tmp_path / "configured" / "Logs"
    configured.mkdir(parents=True)
    monkeypatch.setenv("HS_LOGS_DIR", str(tmp_path / "missing"))
    assert discover_logs_roots([configured]) == []


def test_registry_roots_are_filtered_and_deduplicated(monkeypatch, tmp_path: Path):
    root = tmp_path / "Hearthstone" / "Logs"
    root.mkdir(parents=True)
    monkeypatch.delenv("HS_LOGS_DIR", raising=False)
    monkeypatch.setattr(watcher_module, "_registry_logs_roots", lambda: [root, root, tmp_path / "missing"])
    monkeypatch.setattr(watcher_module, "_candidate_logs_roots", lambda: [])
    assert discover_logs_roots() == [root.resolve()]


def test_registry_errors_do_not_block_configured_roots(monkeypatch, tmp_path: Path):
    root = tmp_path / "Logs"
    root.mkdir()
    monkeypatch.delenv("HS_LOGS_DIR", raising=False)
    monkeypatch.setattr(watcher_module, "_registry_logs_roots", lambda: ())
    monkeypatch.setattr(watcher_module, "_candidate_logs_roots", lambda: [])
    assert discover_logs_roots([root]) == [root.resolve()]
