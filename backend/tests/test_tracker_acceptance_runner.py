"""Unit tests for the automated constructed-ladder tracker acceptance runner."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = ROOT / "scripts" / "run_tracker_acceptance.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location("run_tracker_acceptance", SCRIPT_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_db_fingerprint_tracks_main_and_wal_sidecar_mutations(tmp_path):
    runner = _load_runner()
    target = tmp_path / "sample.db"
    fp0 = runner._db_fingerprint(target)
    assert fp0["exists"] is False and fp0["wal"]["exists"] is False and fp0["shm"]["exists"] is False
    target.write_bytes(b"abc")
    fp1 = runner._db_fingerprint(target)
    assert fp1["exists"] is True and fp1["size"] == 3 and len(fp1["sha256"]) == 64
    # Creating a SQLite -wal sidecar MUST change the fingerprint
    target.with_name("sample.db-wal").write_bytes(b"wal")
    fp2 = runner._db_fingerprint(target)
    assert fp2 != fp1 and fp2["wal"]["exists"] is True


def test_safe_cleanup_rejects_paths_outside_agent_tmp(tmp_path):
    runner = _load_runner()
    outside = tmp_path / "do-not-delete"
    outside.mkdir()
    with pytest.raises(ValueError, match="outside .agent_tmp"):
        runner._safe_cleanup(outside)
    assert outside.exists()


def test_acceptance_runner_exits_nonzero_on_gate_failure_and_writes_reports(tmp_path, monkeypatch):
    runner = _load_runner()
    fake_db = tmp_path / "isolated.db"
    fake_db.write_bytes(b"db")
    monkeypatch.setattr(runner, "PROD_DB", fake_db)
    monkeypatch.setattr(runner, "_run_cmd", lambda args, **_kw: SimpleNamespace(returncode=0, stdout="test-ref\n", stderr=""))
    out_dir = tmp_path / "out"
    monkeypatch.setattr(
        runner,
        "gate_compliance_and_compile",
        lambda _py: runner.GateResult("compliance_and_compile", "PASS", 1.0, "0 violations"),
    )
    monkeypatch.setattr(
        runner,
        "gate_core_parity",
        lambda _py: runner.GateResult("core_parity", "FAIL", 2.0, "injected failure"),
    )
    monkeypatch.setattr(
        runner,
        "gate_live_service",
        lambda _py: runner.GateResult("live_http_ws_service", "PASS", 3.0, "ok"),
    )
    monkeypatch.setattr(
        runner,
        "gate_real_local_assets",
        lambda _py, _log, **_kw: runner.GateResult("real_local_assets", "SKIP", 0.0, "skipped"),
    )
    rc = runner.main(["--out-dir", str(out_dir)])
    assert rc == 1
    report = json.loads((out_dir / "acceptance_report.json").read_text(encoding="utf-8"))
    assert report["passed"] is False
    assert report["db_integrity"]["unchanged"] is True
    md = (out_dir / "acceptance_report.md").read_text(encoding="utf-8")
    assert "❌ FAIL" in md and "⏭️ SKIP" in md and "core_parity" in md


def test_explicit_missing_power_log_fails_instead_of_skipping(tmp_path):
    runner = _load_runner()
    res = runner.gate_real_local_assets(runner._python_exe(), tmp_path / "missing.log", explicit_power_log=True)
    assert res.status == "FAIL"


def test_batch_power_logs_gate_replays_multi_game_directory_and_rejects_missing(tmp_path):
    runner = _load_runner()
    py = runner._python_exe()
    missing = runner.gate_batch_power_logs(py, [tmp_path / "no-such-dir"], auto_discover=False)
    assert missing.status == "FAIL"

    # Synthetic 2-game Power.log verifying multi-game splitting, continuous reset & zero parse errors
    log_dir = tmp_path / "session_1"
    log_dir.mkdir()
    game_lines = (
        "D 01:02:03.0000000 GameState.DebugPrintPower() - CREATE_GAME\n"
        "D 01:02:03.0000001 GameState.DebugPrintGame() - FormatType=FT_STANDARD\n"
        "D 01:02:03.0000002 GameState.DebugPrintGame() - GameType=GT_RANKED\n"
        "D 01:02:03.0000003 GameState.DebugPrintPower() - GameEntity EntityID=1\n"
        "D 01:02:03.0000004 GameState.DebugPrintPower() -     tag=TURN value=3\n"
        "D 01:02:03.0000005 GameState.DebugPrintPower() - Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=1]\n"
        "D 01:02:03.0000006 GameState.DebugPrintPower() - Player EntityID=3 PlayerID=2 GameAccountId=[hi=1 lo=2]\n"
        "D 01:02:03.0000007 GameState.DebugPrintGame() - PlayerID=1, PlayerName=Hero#1111\n"
        "D 01:02:03.0000008 GameState.DebugPrintGame() - PlayerID=2, PlayerName=Rival#2222\n"
        "D 01:02:03.0000009 GameState.DebugPrintPower() - FULL_ENTITY - Creating ID=6 CardID=CS2_029\n"
        "D 01:02:03.0000010 GameState.DebugPrintPower() -     tag=CONTROLLER value=1\n"
        "D 01:02:03.0000011 GameState.DebugPrintPower() -     tag=ZONE value=HAND\n"
        "D 01:02:03.0000012 GameState.DebugPrintOptions() - id=1\n"
        "D 01:02:03.0000013 GameState.DebugPrintOptions() - option 1 type=POWER mainEntity=6\n"
        "D 01:02:03.0000014 GameState.DebugPrintPower() - TAG_CHANGE Entity=Hero#1111 tag=PLAYSTATE value=WON\n"
        "D 01:02:03.0000015 GameState.DebugPrintPower() - TAG_CHANGE Entity=Rival#2222 tag=PLAYSTATE value=LOST\n"
        "D 01:02:03.0000016 GameState.DebugPrintPower() - TAG_CHANGE Entity=GameEntity tag=STATE value=COMPLETE\n"
    )
    (log_dir / "Power.log").write_text(game_lines + game_lines, encoding="utf-8")
    # Companion checkpoint file must actually execute asynchronously and pass!
    cp = {
        "lines": 34,
        "checkpoints": [{"line": 14, "phase": "live", "has_snapshot": True, "turn": 3}],
        "outcomes": ["win", "win"],
    }
    (log_dir / "demo.checkpoints.json").write_text(json.dumps(cp), encoding="utf-8")
    res = runner.gate_batch_power_logs(py, [tmp_path], auto_discover=False)
    assert res.status == "PASS", res
    m = res.details["metrics"]
    assert m["files_scanned"] == 1
    assert m["total_segments"] == 2
    assert m["parse_errors"] == 0
    assert m["continuous_reset_ok"] is True
    assert m["completed_games"] == 2 and m["resolved_outcomes"] == 2
    assert m["checkpoint_runs"] == 1 and m["checkpoint_passed"] == 1
    # Must never expose raw filesystem paths in anonymized segment IDs
    assert str(tmp_path) not in json.dumps(m)
    # Failing checkpoint must fail the batch gate (not false-green)
    cp_bad = {**cp, "outcomes": ["loss", "win"]}
    (log_dir / "demo.checkpoints.json").write_text(json.dumps(cp_bad), encoding="utf-8")
    res_bad = runner.gate_batch_power_logs(py, [tmp_path], auto_discover=False)
    assert res_bad.status == "FAIL" and res_bad.details["metrics"]["checkpoint_passed"] == 0


def test_acceptance_runner_core_and_live_gates_pass_cleanly():
    runner = _load_runner()
    py = runner._python_exe()
    core = runner.gate_core_parity(py)
    assert core.status == "PASS", core
    live = runner.gate_live_service(py)
    assert live.status == "PASS", live
    assert live.details["metrics"]["tracker_only"] is True
    assert live.details["metrics"]["analysis_request_id"] is None
    assert live.details["metrics"]["analyze_blocked_status"] in (403, 409)
    assert live.details["metrics"]["zero_private_leaks"] is True
