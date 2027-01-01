from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastapi.testclient import TestClient
from hearthstone.enums import Zone

from app import main
from app.game import Card, StreamingStateAdapter
from app.logs import HearthstoneLogWatcher, LogModeAdapter, TrackerDebugLogger
from app.logs.debug_log import _is_mid_packet, sanitize_log_line
from app.logs.live import LiveLogs

LOCAL_HEADERS = {"X-Local-Debug": "local"}


def _read_jsonl(directory: Path) -> list[dict]:
    rows: list[dict] = []
    for path in sorted(directory.glob("tracker_debug_*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def _make_active_adapter(deck_ids: list[str] | None = None) -> tuple[StreamingStateAdapter, LogModeAdapter]:
    adapter = StreamingStateAdapter()
    modes = LogModeAdapter()
    cards = deck_ids or [f"CARD_{i // 2:02d}" for i in range(30)]
    modes.state.mode = "ranked"
    modes.state.decks.ranked_deck_id = "deck-42"
    modes.state.decks.card_ids = list(cards)
    modes.state.decks.expected_size = len(cards)
    modes.state.decks.complete = True

    adapter.reset(match_id="match-001")
    adapter.log_health = "live"
    adapter.deck_unavailable = False
    adapter._compact_snapshot_ready = True
    adapter._has_starting_size = True
    adapter._my_player_id = 1
    adapter._player_entities = {2: 1, 3: 2}
    adapter.state.turn = 4
    adapter.state.deck_size = len(cards)
    adapter.state.opponent_deck_size = 26
    for idx, cid in enumerate(cards, start=10):
        adapter.instances.move(idx, cid, "me", "DECK", 1, origin="deck")
    return adapter, modes


def test_debug_routes_reject_missing_header_and_null_origin(monkeypatch, tmp_path):
    data_dir = tmp_path / "user-data"
    logs_dir = tmp_path / "hs-logs"
    logs_dir.mkdir()
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(data_dir))
    monkeypatch.setenv("HS_LOGS_DIR", str(logs_dir))
    monkeypatch.delenv("HS_COPILOT_DEBUG_LOG", raising=False)

    with TestClient(main.app) as client:
        # Missing X-Local-Debug header -> 403
        assert client.get("/api/tracker/debug").status_code == 403
        assert client.post("/api/tracker/debug", json={"enabled": True}).status_code == 403
        assert client.post("/api/tracker/debug/mark", json={"category": "deck"}).status_code == 403

        # Sandboxed webpage Origin: null -> 403 even with header
        null_headers = {**LOCAL_HEADERS, "Origin": "null"}
        assert client.get("/api/tracker/debug", headers=null_headers).status_code == 403
        assert client.post("/api/tracker/debug", json={"enabled": True}, headers=null_headers).status_code == 403
        assert client.post("/api/tracker/debug/mark", json={"category": "deck"}, headers=null_headers).status_code == 403

        # External origin -> 403
        evil_headers = {**LOCAL_HEADERS, "Origin": "https://evil.example"}
        assert client.post("/api/tracker/debug", json={"enabled": True}, headers=evil_headers).status_code == 403

        # Allowed local dev origin with header -> 200 and no-store
        dev_headers = {**LOCAL_HEADERS, "Origin": "http://127.0.0.1:5173"}
        ok = client.get("/api/tracker/debug", headers=dev_headers)
        assert ok.status_code == 200
        assert ok.headers.get("cache-control") == "no-store"
        assert not (data_dir / "debug_logs").exists()


def test_debug_off_by_default_zero_io_and_rejects_manual_mark(monkeypatch, tmp_path):
    data_dir = tmp_path / "user-data"
    logs_dir = tmp_path / "hs-logs"
    logs_dir.mkdir()
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(data_dir))
    monkeypatch.setenv("HS_LOGS_DIR", str(logs_dir))
    monkeypatch.delenv("HS_COPILOT_DEBUG_LOG", raising=False)

    with TestClient(main.app) as client:
        status = client.get("/api/tracker/debug", headers=LOCAL_HEADERS)
        assert status.status_code == 200
        body = status.json()
        assert body["enabled"] is False
        assert body["auto_count"] == 0
        assert body["manual_count"] == 0
        assert body["log_file"] is None
        assert body["log_rel_path"] == "debug_logs/"
        assert str(tmp_path) not in json.dumps(body)

        diag = client.get("/api/diagnostics")
        assert diag.status_code == 200
        assert diag.json()["debug_logging"] is False

        mark = client.post("/api/tracker/debug/mark", json={"category": "deck", "note": "少了一张牌"}, headers=LOCAL_HEADERS)
        assert mark.status_code == 409
        assert not (data_dir / "debug_logs").exists()

    # Lifespan teardown must clear singleton _log_dir so tmp_path never leaks across tests
    assert main.debug_logger._log_dir is None
    assert main.debug_logger.enabled is False


def test_debug_toggle_validation_buffer_clear_and_ws_push(monkeypatch, tmp_path):
    data_dir = tmp_path / "user-data"
    logs_dir = tmp_path / "hs-logs"
    logs_dir.mkdir()
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(data_dir))
    monkeypatch.setenv("HS_LOGS_DIR", str(logs_dir))
    monkeypatch.delenv("HS_COPILOT_DEBUG_LOG", raising=False)

    with TestClient(main.app) as client:
        bad = client.post("/api/tracker/debug", json={"enabled": "true"}, headers=LOCAL_HEADERS)
        assert bad.status_code == 422

        with client.websocket_connect("/ws/events") as ws:
            first_frame = ws.receive_json()
            assert first_frame["debug_logging"] is False

            on = client.post("/api/tracker/debug", json={"enabled": True}, headers=LOCAL_HEADERS)
            assert on.status_code == 200
            assert on.json()["enabled"] is True
            assert client.get("/api/diagnostics").json()["debug_logging"] is True
            assert client.get("/api/state").json()["debug_logging"] is True

            pushed_on = ws.receive_json()
            assert pushed_on["debug_logging"] is True

            main.debug_logger.observe_line("Power.log", "D 12:00:01.0000000 GameState.DebugPrintPower() - TAG_CHANGE")
            assert client.get("/api/tracker/debug", headers=LOCAL_HEADERS).json()["recent_lines_buffered"] == 1

            off = client.post("/api/tracker/debug", json={"enabled": False}, headers=LOCAL_HEADERS)
            assert off.status_code == 200
            assert off.json()["enabled"] is False
            assert off.json()["recent_lines_buffered"] == 0
            pushed_off = ws.receive_json()
            assert pushed_off["debug_logging"] is False

        assert not (data_dir / "debug_logs").exists()


def test_manual_mark_sanitizes_all_identifiers_and_filters_noise(monkeypatch, tmp_path):
    data_dir = tmp_path / "user-data"
    logs_dir = tmp_path / "hs-logs"
    session = logs_dir / "Hearthstone_2027_01_01_10_00_00"
    session.mkdir(parents=True)
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(data_dir))
    monkeypatch.setenv("HS_LOGS_DIR", str(logs_dir))
    monkeypatch.delenv("HS_COPILOT_DEBUG_LOG", raising=False)

    with TestClient(main.app) as client:
        # Enable debug BEFORE writing log files so the background consumer never
        # consumes them while debug is still OFF.
        assert client.post("/api/tracker/debug", json={"enabled": True}, headers=LOCAL_HEADERS).status_code == 200
        (session / "Decks.log").write_text(
            "\n".join([
                "D 12:00:00.1000000 Finding Game With Deck:",
                "D 12:00:00.1000001 Finding Game With Deck:",
                "D 12:00:00.1000002 My Secret Legend Climber Deck",
                "D 12:00:00.1000003 Deck ID: 98765",
                "D 12:00:00.1000004 Editing Deck:",
                "D 12:00:00.1000005 Another Private Edited Deck",
                "D 12:00:00.1000006 ### Third Private Title",
            ]) + "\n",
            encoding="utf-8",
        )
        (session / "Power.log").write_text(
            "\n".join([
                "D 12:00:00.9000000 GameState.DebugPrintPower() - CREATE_GAME",
                "D 12:00:01.0000000 GameState.DebugPrintGame() - PlayerID=1, PlayerName=SecretRealName",
                "D 12:00:01.0000001 GameState.DebugPrintPower() -     Player EntityID=2 PlayerID=1 GameAccountId=[hi=144115 lo=99999]",
                "D 12:00:01.0000002 GameState.DebugPrintPower() -     TAG_CHANGE Entity=Alice#1234567890 tag=CURRENT_PLAYER value=1",
                "D 12:00:01.0000003 GameState.DebugPrintPower() -     TAG_CHANGE Entity=玩家甲#5678 tag=TURN value=2",
                "D 12:00:01.0000004 GameState.DebugPrintEntityChoices() - id=1 Player=ShortAlpha TaskList=1",
                "D 12:00:01.0000005 GameState.DebugPrintPower() -     TAG_CHANGE Entity=ShortBravo tag=MULLIGAN_STATE value=INPUT",
                "D 12:00:01.0000006 GameState.DebugPrintPower() -     TAG_CHANGE Entity=The Innkeeper tag=PLAYSTATE value=WON",
                r"D 12:00:01.0000007 GameState.DebugPrintPower() -     Error reading C:\Users\alice\AppData\Local\Blizzard",
                "D 12:00:01.0000008 PowerTaskList.DebugPrintPower() -     NOISY_DUPLICATE_TASKLIST_LINE",
                "D 12:00:01.0000009 GameState.DebugPrintOptions() -       target 0 entity=10 error=NONE",
            ]) + "\n",
            encoding="utf-8",
        )
        assert client.post("/api/logs/poll").status_code == 200

        # Reject invalid category, oversized note, whitespace-padded >400 note, and unknown fields
        assert client.post("/api/tracker/debug/mark", json={"category": "bad"}, headers=LOCAL_HEADERS).status_code == 422
        assert client.post("/api/tracker/debug/mark", json={"category": "deck", "note": "x" * 401}, headers=LOCAL_HEADERS).status_code == 422
        assert client.post("/api/tracker/debug/mark", json={"category": "deck", "note": " " * 401}, headers=LOCAL_HEADERS).status_code == 422
        assert client.post("/api/tracker/debug/mark", json={"category": "deck", "extra": 1}, headers=LOCAL_HEADERS).status_code == 422

        # Add a concealed opponent entity to verify snapshot never leaks its hidden identity
        main.adapter._entity_cards[999] = "HIDDEN_OPP_CARD"
        main.adapter._concealed_ids.add(999)

        mark = client.post("/api/tracker/debug/mark", json={"category": "deck", "note": "牌库少了1张火球术"}, headers=LOCAL_HEADERS)
        assert mark.status_code == 200
        payload = mark.json()
        assert payload["recorded"] is True
        assert payload["event"]["kind"] == "manual"
        assert payload["event"]["category"] == "deck"
        assert payload["status"]["manual_count"] == 1
        assert payload["status"]["log_rel_path"].startswith("debug_logs/tracker_debug_")
        assert str(tmp_path) not in json.dumps(payload)

    debug_dir = data_dir / "debug_logs"
    files = list(debug_dir.glob("tracker_debug_*.jsonl"))
    assert len(files) == 1
    raw_text = files[0].read_text(encoding="utf-8")
    for secret in (
        "Alice#1234567890",
        "玩家甲#5678",
        "hi=144115",
        "SecretRealName",
        "ShortAlpha",
        "ShortBravo",
        "The Innkeeper",
        r"C:\Users\alice",
        "My Secret Legend Climber Deck",
        "Another Private Edited Deck",
        "Third Private Title",
        "HIDDEN_OPP_CARD",
        "NOISY_DUPLICATE_TASKLIST_LINE",
        "target 0 entity=10",
    ):
        assert secret not in raw_text, f"Unexpectedly leaked: {secret}"
    assert "<PLAYER>" in raw_text
    assert "GameAccountId=[REDACTED]" in raw_text
    assert "<DECK_NAME>" in raw_text
    assert "<USER_DIR>" in raw_text

    records = _read_jsonl(debug_dir)
    manual_records = [row for row in records if row["kind"] == "manual"]
    assert len(manual_records) == 1
    assert manual_records[0]["note"] == "牌库少了1张火球术"
    assert "snapshot" in manual_records[0]
    assert "deck_diagnostics" in manual_records[0]


def test_auto_mismatch_detectors_dedup_mid_packet_defer_and_unnamed_hand(tmp_path):
    debug_dir = tmp_path / "debug_logs"
    logger = TrackerDebugLogger(log_dir=debug_dir, enabled=True)
    adapter, modes = _make_active_adapter()
    live_status = {"connected": True, "status": "live", "last_event_at": 100.0, "stale_after_seconds": 30}

    # 1. Clean exact state produces zero anomalies and zero files
    assert logger.inspect_poll(adapter, modes, log_status=live_status) == []
    assert not debug_dir.exists()

    # 2. Half-flushed FULL_ENTITY (_active_inline_entity != None) defers transient anomalies
    adapter._active_inline_entity = 88
    adapter._unassigned_zones[88] = Zone.DECK
    assert logger.inspect_poll(adapter, modes, log_status=live_status) == []
    assert logger.inspect_poll(adapter, modes, log_status=live_status) == []
    assert not debug_dir.exists()
    # Packet finishes cleanly on next poll -> still zero anomalies
    adapter._active_inline_entity = None
    adapter._unassigned_zones.pop(88, None)
    assert logger.inspect_poll(adapter, modes, log_status=live_status) == []
    assert not debug_dir.exists()

    # 3. Legitimate unnamed hand slot / pending draw produces ZERO own_hand_mismatch false positive
    adapter.instances.move(900, None, "me", "HAND", 4, origin="generated")
    assert logger.inspect_poll(adapter, modes, log_status=live_status) == []
    adapter.instances.move(11, "CARD_00", "me", "HAND", 4, origin="deck")
    adapter._pending_draws.add(11)
    adapter.state.deck_size = 29
    assert logger.inspect_poll(adapter, modes, log_status=live_status) == []
    # Restore clean state
    adapter, modes = _make_active_adapter()
    assert logger.inspect_poll(adapter, modes, log_status=live_status) == []

    # 4. Deck size mismatch: public deck size diverges from remaining instances
    adapter.state.deck_size = 28
    written = logger.inspect_poll(adapter, modes, log_status=live_status)
    reasons = [item["reason"] for item in written]
    assert "deck_size_mismatch" in reasons
    assert "deck_exact_lost" not in reasons
    assert logger.inspect_poll(adapter, modes, log_status=live_status) == []

    # 5. Restore exactness, then trigger unknown_transfer -> deck_exact_lost
    adapter.state.deck_size = 30
    assert logger.inspect_poll(adapter, modes, log_status=live_status) == []
    adapter.instances.move(99, None, "opponent", "DECK", 4, origin="deck")
    adapter.instances.move(99, None, "me", "DECK", 4, origin="deck")
    written = logger.inspect_poll(adapter, modes, log_status=live_status)
    assert [item["reason"] for item in written] == ["deck_exact_lost"]

    # 6. New game (reset bumps draw_epoch even with same match_id=None) starts fresh scope
    adapter, modes = _make_active_adapter()
    adapter.state.match_id = None
    adapter.instances.move(200, "CARD_00", "me", "HAND", 5, origin="deck")
    adapter.state.hand.append(Card(card_id="CARD_00", name="Card 0"))
    written = logger.inspect_poll(adapter, modes, log_status=live_status)
    assert "deck_overdrawn_copies" in [item["reason"] for item in written]

    # 7. Genuine named own_hand mismatch + played history mismatch + unassigned zone
    adapter2, modes2 = _make_active_adapter()
    adapter2.instances.move(10, "CARD_00", "me", "HAND", 5, origin="deck")
    # Named instance in HAND (not in _pending_draws), missing from state.hand -> real mismatch
    adapter2.state.own_played_cards.append("CARD_01")
    adapter2._unassigned_zones[500] = Zone.PLAY
    written = logger.inspect_poll(adapter2, modes2, log_status=live_status)
    found = {item["reason"] for item in written}
    assert {"own_hand_mismatch", "played_history_mismatch", "unassigned_zone"} <= found

    # 8. Parse error & poll error
    adapter2.parse_error = True
    written = logger.inspect_poll(adapter2, modes2, log_status={"connected": True, "status": "error"}, poll_error=True)
    assert {"parse_error", "poll_error"} <= {item["reason"] for item in written}

    rows = _read_jsonl(debug_dir)
    assert logger.status()["auto_count"] == len(rows)
    assert all(row["kind"] == "auto" for row in rows)


def test_live_logs_spectator_replay_exclusion_and_exception_isolation(monkeypatch, tmp_path):
    logs_dir = tmp_path / "hs-logs"
    session = logs_dir / "Hearthstone_2027_01_01_11_00_00"
    session.mkdir(parents=True)
    debug_dir = tmp_path / "debug_logs"
    monkeypatch.setenv("HS_LOGS_DIR", str(logs_dir))

    # First poll: spectated game + consecutive exit markers
    power = session / "Power.log"
    power.write_text(
        "\n".join([
            "D 12:00:00.0000000 ================== Begin Spectating 1st player",
            "D 12:00:00.0000001 GameState.DebugPrintPower() -     FULL_ENTITY - Creating ID=50 CardID=SPECTATED_SECRET_1",
            "D 12:00:00.0000002 ================== End Spectator Game",
            "D 12:00:00.0000003 ================== End Spectator Mode",
        ]) + "\n",
        encoding="utf-8",
    )
    adapter = StreamingStateAdapter()
    modes = LogModeAdapter()
    logger = TrackerDebugLogger(log_dir=debug_dir, enabled=True)
    live = LiveLogs(HearthstoneLogWatcher(), adapter, modes, debug_logger=logger)
    asyncio.run(live.poll())

    # Simulate Power.log rotation/truncation replaying the old spectated game WITHOUT opening marker,
    # followed by a genuinely newer player game that triggers a parse_error.
    power.write_text(
        "\n".join([
            "D 12:00:00.0000000 GameState.DebugPrintPower() - CREATE_GAME",
            "D 12:00:00.0000001 GameState.DebugPrintPower() -     FULL_ENTITY - Creating ID=51 CardID=REPLAYED_SPECTATOR_CARD",
            "D 12:00:05.0000000 GameState.DebugPrintPower() - CREATE_GAME",
            "D 12:00:05.0000001 GameState.DebugPrintPower() -     TAG_CHANGE Entity=1 tag=ZONE value=PLAY extra_broken=[",
        ]) + "\n",
        encoding="utf-8",
    )
    asyncio.run(live.poll())
    rows = _read_jsonl(debug_dir)
    assert any(row["reason"] in {"parse_error", "poll_error"} for row in rows)
    raw = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
    assert "SPECTATED_SECRET_1" not in raw
    assert "REPLAYED_SPECTATOR_CARD" not in raw
    assert "End Spectator" not in raw

    # Unexpected poll exception recording is deduplicated per scope & exception type
    exc_entry = logger.record_poll_exception("OSError", adapter, modes, log_status=live.status())
    assert exc_entry is not None
    assert exc_entry["reason"] == "poll_exception"
    assert logger.record_poll_exception("OSError", adapter, modes, log_status=live.status()) is None

    # A failing debug_logger must NEVER break LiveLogs.poll() or kill LiveLogs.run()
    class BrokenDebugLogger:
        enabled = True

        def observe_line(self, *args, **kwargs):
            raise RuntimeError("boom observe")

        def inspect_poll(self, *args, **kwargs):
            raise RuntimeError("boom inspect")

        def record_poll_exception(self, *args, **kwargs):
            raise RuntimeError("boom exc")

    logs_dir2 = tmp_path / "hs-logs-broken"
    session2 = logs_dir2 / "Hearthstone_2027_01_01_12_00_00"
    session2.mkdir(parents=True)
    (session2 / "Power.log").write_text("D 12:00:05.0000000 GameState.DebugPrintPower() - CREATE_GAME\n", encoding="utf-8")
    (session2 / "Decks.log").write_text("D 12:00:04.0000000 selectedDeckId=777 DeckSize=30\n", encoding="utf-8")
    monkeypatch.setenv("HS_LOGS_DIR", str(logs_dir2))
    adapter2 = StreamingStateAdapter()
    modes2 = LogModeAdapter()
    watcher2 = HearthstoneLogWatcher()
    watcher2.interval = 0.01
    live2 = LiveLogs(watcher2, adapter2, modes2, debug_logger=BrokenDebugLogger())
    assert asyncio.run(live2.poll()) > 0
    assert modes2.state.decks.ranked_deck_id == "777"

    # Also verify LiveLogs.run() survives when BOTH poll() AND record_poll_exception() fail
    ticks = 0

    async def failing_poll():
        nonlocal ticks
        ticks += 1
        if ticks == 1:
            raise OSError("transient disk error")
        return 0

    live2.poll = failing_poll  # type: ignore[method-assign]

    async def run_two_ticks():
        task = asyncio.create_task(live2.run())
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run_two_ticks())
    assert ticks >= 2


def test_chronological_file_rollover_daily_cap_and_http_429_503(monkeypatch, tmp_path):
    debug_dir = tmp_path / "debug_logs"
    adapter, modes = _make_active_adapter(["CARD_00"] * 4)
    live_status = {"connected": True, "status": "live"}

    # First record with a 300-char note goes into primary shard
    logger = TrackerDebugLogger(log_dir=debug_dir, enabled=True, max_file_bytes=20000, max_daily_bytes=80000)
    first = logger.record_manual(adapter, modes, category="deck", note="a" * 300, log_status=live_status)
    first_size = (debug_dir / first["log_file"]).stat().st_size

    # Set max_file_bytes so primary still has ~250 bytes left, meaning a big second record
    # rolls over to _001, AND then a smaller third record (empty note) MUST stay in _001
    # rather than jumping backwards into primary!
    logger._max_file_bytes = first_size + 250
    logger._max_daily_bytes = first_size * 3 + 500

    second = logger.record_manual(adapter, modes, category="deck", note="b" * 300, log_status=live_status)
    assert second["log_file"].endswith("_001.jsonl")
    assert second["log_file"] != first["log_file"]

    # Smaller record: primary could fit it if rollover weren't chronological, but must stay on _001 (or _002)
    third = logger.record_manual(adapter, modes, category="deck", note="", log_status=live_status)
    assert third["log_file"] != first["log_file"]

    # Exceeding daily cap -> raises OverflowError
    logger._max_daily_bytes = sum(p.stat().st_size for p in debug_dir.glob("*.jsonl")) + 10
    try:
        logger.record_manual(adapter, modes, category="deck", note="overflow", log_status=live_status)
        raised = False
    except OverflowError:
        raised = True
    assert raised is True
    assert logger.status()["dropped_count"] == 1

    # Verify HTTP 429 (daily limit) and HTTP 503 (OSError) via FastAPI route
    data_dir = tmp_path / "api-data"
    logs_dir = tmp_path / "api-logs"
    logs_dir.mkdir()
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(data_dir))
    monkeypatch.setenv("HS_LOGS_DIR", str(logs_dir))
    with TestClient(main.app) as client:
        assert client.post("/api/tracker/debug", json={"enabled": True}, headers=LOCAL_HEADERS).status_code == 200
        orig_daily = main.debug_logger._max_daily_bytes
        try:
            main.debug_logger._max_daily_bytes = 1
            r429 = client.post("/api/tracker/debug/mark", json={"category": "deck", "note": "cap"}, headers=LOCAL_HEADERS)
            assert r429.status_code == 429
        finally:
            main.debug_logger._max_daily_bytes = orig_daily

        monkeypatch.setattr(main.debug_logger, "record_manual", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
        r503 = client.post("/api/tracker/debug/mark", json={"category": "deck", "note": "io"}, headers=LOCAL_HEADERS)
        assert r503.status_code == 503


def test_env_var_enables_debug_in_isolated_data_dir(monkeypatch, tmp_path):
    data_dir = tmp_path / "isolated-data"
    logs_dir = tmp_path / "hs-logs"
    logs_dir.mkdir()
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(data_dir))
    monkeypatch.setenv("HS_LOGS_DIR", str(logs_dir))
    monkeypatch.setenv("HS_COPILOT_DEBUG_LOG", "1")

    with TestClient(main.app) as client:
        assert client.get("/api/tracker/debug", headers=LOCAL_HEADERS).json()["enabled"] is True
        mark = client.post("/api/tracker/debug/mark", json={"category": "other", "note": "env start"}, headers=LOCAL_HEADERS)
        assert mark.status_code == 200
        assert len(list((data_dir / "debug_logs").glob("tracker_debug_*.jsonl"))) == 1


def test_sanitize_log_line_handles_json_paths_and_tag_change_entities():
    raw_json = 'D 12:00:00.000 {"deckId":"1","deckName":"秘密卡组","cards":["CS2_029"]}\x07\r\n'
    cleaned_json = sanitize_log_line(raw_json, source="Decks.log")
    assert "秘密卡组" not in cleaned_json
    assert "<DECK_NAME>" in cleaned_json
    assert "\x07" not in cleaned_json

    # Numeric entity, GameEntity, and bracketed card entities stay intact while player names are redacted
    assert sanitize_log_line("TAG_CHANGE Entity=10 tag=ZONE value=HAND") == "TAG_CHANGE Entity=10 tag=ZONE value=HAND"
    assert sanitize_log_line("TAG_CHANGE Entity=GameEntity tag=TURN value=3") == "TAG_CHANGE Entity=GameEntity tag=TURN value=3"
    card_line = "TAG_CHANGE Entity=[entityName=Fireball id=10 zone=HAND] tag=COST value=4"
    assert sanitize_log_line(card_line) == card_line
    assert sanitize_log_line("TAG_CHANGE Entity=123Player tag=PLAYSTATE value=WON") == "TAG_CHANGE Entity=<PLAYER> tag=PLAYSTATE value=WON"

    # POSIX user paths are redacted
    assert "/Users/bob" not in sanitize_log_line("Loaded /Users/bob/Library/Logs/Power.log")
    assert "/home/carol" not in sanitize_log_line("Loaded /home/carol/.local/share/log.txt")


def test_real_power_log_mid_packet_distinguishes_root_packet_tree_from_open_block(tmp_path):
    """Ensure hslog PacketTree root after CREATE_GAME/BLOCK_END is NOT treated as mid-packet."""
    debug_dir = tmp_path / "debug_logs"
    logger = TrackerDebugLogger(log_dir=debug_dir, enabled=True)
    adapter = StreamingStateAdapter()
    modes = LogModeAdapter()
    live_status = {"connected": True, "status": "live", "last_event_at": 100.0, "stale_after_seconds": 30}

    # Start real hslog game -> root PacketTree must NOT count as mid-packet
    adapter.consume_power_line("D 12:00:00.0000000 GameState.DebugPrintPower() - CREATE_GAME")
    adapter.consume_power_line("D 12:00:00.0000001 GameState.DebugPrintPower() -     GameEntity EntityID=1")
    adapter.consume_power_line("D 12:00:00.0000002 GameState.DebugPrintPower() -     Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=1]")
    adapter.consume_power_line("D 12:00:00.0000003 GameState.DebugPrintPower() -     Player EntityID=3 PlayerID=2 GameAccountId=[hi=2 lo=0]")
    adapter.consume_power_line("D 12:00:00.0000004 GameState.DebugPrintPower() -     TAG_CHANGE Entity=1 tag=STEP value=MAIN_READY")
    assert _is_mid_packet(adapter) is False

    # Open BLOCK_START -> IS mid-packet
    adapter.consume_power_line("D 12:00:01.0000000 GameState.DebugPrintPower() - BLOCK_START BlockType=PLAY Entity=10 EffectCardId= EffectIndex=0 Target=0 SubOption=-1")
    assert _is_mid_packet(adapter) is True

    # Close BLOCK_END -> returns to PacketTree root -> NOT mid-packet, streak resets cleanly
    adapter.consume_power_line("D 12:00:01.0000001 GameState.DebugPrintPower() - BLOCK_END")
    assert _is_mid_packet(adapter) is False
    logger.inspect_poll(adapter, modes, log_status=live_status)
    assert logger._mid_packet_streak == 0

    # Half-flushed FULL_ENTITY (ZONE=DECK before CONTROLLER) -> IS mid-packet, defers unassigned_zone
    adapter.log_health = "live"
    adapter.deck_unavailable = False
    adapter._zone_snapshot_ready = True
    adapter.consume_power_line("D 12:00:02.0000000 GameState.DebugPrintPower() - FULL_ENTITY - Creating ID=60 CardID=")
    adapter.consume_power_line("D 12:00:02.0000001 GameState.DebugPrintPower() -     tag=ZONE value=DECK")
    assert _is_mid_packet(adapter) is True
    assert logger.inspect_poll(adapter, modes, log_status=live_status) == []
    assert not debug_dir.exists()

    # Complete CONTROLLER tag & close inline entity with next non-tag record -> still clean
    adapter.consume_power_line("D 12:00:02.0000002 GameState.DebugPrintPower() -     tag=CONTROLLER value=1")
    adapter.consume_power_line("D 12:00:02.0000003 GameState.DebugPrintPower() - TAG_CHANGE Entity=1 tag=TURN value=2")
    assert _is_mid_packet(adapter) is False
    assert logger.inspect_poll(adapter, modes, log_status=live_status) == []
    assert logger._mid_packet_streak == 0
    assert not debug_dir.exists()


def test_concealed_opponent_identities_scrubbed_from_recent_lines(monkeypatch, tmp_path):
    """Ensure opponent concealed CardIDs (including post-return & disputed SHOW_ENTITY) never leak into recent_lines."""
    logs_dir = tmp_path / "hs-logs"
    session = logs_dir / "Hearthstone_2027_01_01_13_00_00"
    session.mkdir(parents=True)
    debug_dir = tmp_path / "debug_logs"
    monkeypatch.setenv("HS_LOGS_DIR", str(logs_dir))

    power = session / "Power.log"
    power.write_text(
        "\n".join([
            "D 12:00:00.0000000 GameState.DebugPrintPower() - CREATE_GAME",
            "D 12:00:00.0000001 GameState.DebugPrintPower() -     GameEntity EntityID=1",
            "D 12:00:00.0000002 GameState.DebugPrintPower() -     Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=1]",
            "D 12:00:00.0000003 GameState.DebugPrintPower() -     Player EntityID=3 PlayerID=2 GameAccountId=[hi=2 lo=0]",
            # Own visible card in HAND -> stays readable
            "D 12:00:00.0000004 GameState.DebugPrintPower() -     FULL_ENTITY - Creating ID=10 CardID=OWN_PUBLIC_CARD",
            "D 12:00:00.0000005 GameState.DebugPrintPower() -         tag=CONTROLLER value=1",
            "D 12:00:00.0000006 GameState.DebugPrintPower() -         tag=ZONE value=HAND",
            # Opponent card created with CardID in hidden HAND -> retroactively scrubbed when packet finishes
            "D 12:00:00.0000007 GameState.DebugPrintPower() -     FULL_ENTITY - Creating ID=40 CardID=OPP_HIDDEN_HAND_SECRET",
            "D 12:00:00.0000008 GameState.DebugPrintPower() -         tag=CONTROLLER value=2",
            "D 12:00:00.0000009 GameState.DebugPrintPower() -         tag=ZONE value=HAND",
            # Opponent card played onto board (PUBLIC), then bounced to HAND, then SHOW_ENTITY with PRIVATE_AFTER_RETURN
            "D 12:00:00.0000010 GameState.DebugPrintPower() -     FULL_ENTITY - Creating ID=41 CardID=",
            "D 12:00:00.0000011 GameState.DebugPrintPower() -         tag=CONTROLLER value=2",
            "D 12:00:00.0000012 GameState.DebugPrintPower() -         tag=ZONE value=HAND",
            "D 12:00:00.0000013 GameState.DebugPrintPower() - BLOCK_START BlockType=PLAY Entity=41 EffectCardId= EffectIndex=0 Target=0 SubOption=-1",
            "D 12:00:00.0000014 GameState.DebugPrintPower() -     SHOW_ENTITY - Updating Entity=41 CardID=PUBLIC_BOARD_CARD",
            "D 12:00:00.0000015 GameState.DebugPrintPower() -         tag=ZONE value=PLAY",
            "D 12:00:00.0000016 GameState.DebugPrintPower() -     TAG_CHANGE Entity=41 tag=ZONE value=PLAY",
            "D 12:00:00.0000017 GameState.DebugPrintPower() - BLOCK_END",
            "D 12:00:00.0000018 GameState.DebugPrintPower() -     HIDE_ENTITY - Entity=41 tag=ZONE value=HAND",
            "D 12:00:00.0000019 GameState.DebugPrintPower() -     TAG_CHANGE Entity=41 tag=ZONE value=HAND",
            "D 12:00:00.0000020 GameState.DebugPrintPower() -     SHOW_ENTITY - Updating Entity=41 CardID=PRIVATE_AFTER_RETURN",
            "D 12:00:00.0000021 GameState.DebugPrintPower() -         tag=ZONE_POSITION value=1",
            # Disputed SHOW_ENTITY whose visibility is withdrawn by a conflicting trailing CONTROLLER tag
            "D 12:00:00.0000022 GameState.DebugPrintPower() -     SHOW_ENTITY - Updating Entity=10 CardID=DISPUTED_SECRET_REVEAL",
            "D 12:00:00.0000023 GameState.DebugPrintPower() -         tag=CONTROLLER value=2",
            "D 12:00:00.0000024 GameState.DebugPrintPower() - TAG_CHANGE Entity=1 tag=TURN value=2",
        ]) + "\n",
        encoding="utf-8",
    )

    adapter = StreamingStateAdapter()
    modes = LogModeAdapter()
    logger = TrackerDebugLogger(log_dir=debug_dir, enabled=True)
    live = LiveLogs(HearthstoneLogWatcher(), adapter, modes, debug_logger=logger)
    asyncio.run(live.poll())

    logger.record_manual(adapter, modes, category="hand", note="check concealment", log_status=live.status())
    raw = "\n".join(p.read_text(encoding="utf-8") for p in debug_dir.glob("tracker_debug_*.jsonl"))
    for concealed in ("OPP_HIDDEN_HAND_SECRET", "PRIVATE_AFTER_RETURN", "DISPUTED_SECRET_REVEAL"):
        assert concealed not in raw, f"Concealed identity leaked: {concealed}"
    assert "CardID=<CONCEALED>" in raw
    assert "OWN_PUBLIC_CARD" in raw
    assert "PUBLIC_BOARD_CARD" in raw


def test_transient_write_failure_retries_and_deduplicates_only_after_success(monkeypatch, tmp_path):
    """A transient filesystem error must NOT permanently suppress an anomaly or poll exception."""
    debug_dir = tmp_path / "debug_logs"
    logger = TrackerDebugLogger(log_dir=debug_dir, enabled=True, retry_backoff_seconds=0.01)
    adapter, modes = _make_active_adapter()
    live_status = {"connected": True, "status": "live", "last_event_at": 100.0, "stale_after_seconds": 30}

    # Establish exactness first, then introduce deck_size_mismatch
    assert logger.inspect_poll(adapter, modes, log_status=live_status) == []
    adapter.state.deck_size = 28

    orig_open = Path.open
    fail_writes = {"fail": True}

    def flaky_open(self, mode="r", *args, **kwargs):
        if "a" in str(mode) and fail_writes["fail"]:
            raise OSError("temporary disk busy")
        return orig_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", flaky_open)

    # First attempt fails to write -> NOT marked seen, dropped_count increments
    assert logger.inspect_poll(adapter, modes, log_status=live_status) == []
    assert logger.status()["dropped_count"] == 1
    assert logger.status()["auto_count"] == 0

    # Poll exception also fails to write -> NOT permanently suppressed
    assert logger.record_poll_exception("OSError", adapter, modes, log_status=live_status) is None
    assert logger.status()["dropped_count"] == 2

    # Recover filesystem and wait past tiny backoff -> both now succeed and then deduplicate!
    fail_writes["fail"] = False
    import time as _time
    _time.sleep(0.02)

    retried = logger.inspect_poll(adapter, modes, log_status=live_status)
    assert [item["reason"] for item in retried] == ["deck_size_mismatch"]
    assert logger.inspect_poll(adapter, modes, log_status=live_status) == []

    retried_exc = logger.record_poll_exception("OSError", adapter, modes, log_status=live_status)
    assert retried_exc is not None and retried_exc["reason"] == "poll_exception"
    assert logger.record_poll_exception("OSError", adapter, modes, log_status=live_status) is None
