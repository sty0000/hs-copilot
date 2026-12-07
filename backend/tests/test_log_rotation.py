import asyncio
from pathlib import Path

from app.logs import HearthstoneLogWatcher


def test_watcher_restarts_offset_after_log_truncation(tmp_path: Path, monkeypatch):
    root = tmp_path / "Logs"
    session = root / "Hearthstone_2026_01_02_01_00_00"
    session.mkdir(parents=True)
    power = session / "Power.log"
    power.write_text("first-event-long\n", encoding="utf-8")
    monkeypatch.setenv("HS_LOGS_DIR", str(root))
    watcher = HearthstoneLogWatcher([root])
    assert len(asyncio.run(watcher.poll_once())) == 1
    power.write_text("new\n", encoding="utf-8")
    events = asyncio.run(watcher.poll_once())
    assert [(name, line) for name, line, _ in events] == [("Power.log", "new")]
