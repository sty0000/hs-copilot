"""Automated constructed-ladder deck tracker acceptance runner for hs-copilot.

Usage:
  python -B scripts/run_tracker_acceptance.py                 # Fast core + live HTTP/WS + real local assets (~5-10s)
  python -B scripts/run_tracker_acceptance.py --quick-tests   # + targeted pytest & frontend vitest
  python -B scripts/run_tracker_acceptance.py --full          # Full CI suites + build + Windows isolated-desktop UI
  python -B scripts/run_tracker_acceptance.py --desktop       # Fast gates + Windows isolated-desktop Electron UI
  python -B scripts/run_tracker_acceptance.py --compare-ref preview/tracker-1229

Hard guarantees:
  - 100% local, pure-tracker zero-model, read-only public information only.
  - Never modifies backend/data/hs-copilot.db or leaves SQLite WAL/SHM sidecars (verified before & after).
  - Never launches/controls Hearthstone and never pops windows on the user's interactive desktop.
  - Emits acceptance_report.json and acceptance_report.md; exits 0 iff all required gates pass.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PROD_DB = ROOT / "backend" / "data" / "hs-copilot.db"
DEFAULT_POWER_LOG = ROOT / ".local" / "power_logs" / "Hearthstone_2026_12_11_01_29_08" / "Power.log"
ISOLATION_UNAVAILABLE_RC = 75


@dataclass
class GateResult:
    name: str
    status: str  # PASS | FAIL | SKIP
    duration_ms: float
    summary: str
    details: dict[str, Any] = field(default_factory=dict)


def _trash_script() -> Path | None:
    profile = os.environ.get("USERPROFILE")
    if not profile:
        return None
    candidate = Path(profile) / ".agent-safety" / "to-trash.ps1"
    return candidate if candidate.is_file() else None


def _python_exe() -> Path:
    venv_win = ROOT / ".venv" / "Scripts" / "python.exe"
    if venv_win.is_file():
        return venv_win
    venv_unix = ROOT / ".venv" / "bin" / "python"
    if venv_unix.is_file():
        return venv_unix
    return Path(sys.executable)


def _file_fingerprint(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"exists": False, "size": None, "sha256": None}
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return {"exists": True, "size": path.stat().st_size, "sha256": digest.hexdigest().upper()}


def _db_fingerprint(path: Path) -> dict[str, Any]:
    """Fingerprint the SQLite database plus any -wal / -shm sidecar files."""
    main_fp = _file_fingerprint(path)
    wal_fp = _file_fingerprint(path.with_name(path.name + "-wal"))
    shm_fp = _file_fingerprint(path.with_name(path.name + "-shm"))
    return {**main_fp, "wal": wal_fp, "shm": shm_fp}


def _safe_cleanup(path: Path) -> None:
    """Clean temporary staging directories strictly inside .agent_tmp/ (Recycle Bin on Windows when available)."""
    if not path.exists():
        return
    resolved = path.resolve()
    allowed_root = (ROOT / ".agent_tmp").resolve()
    if not resolved.is_relative_to(allowed_root) or resolved == allowed_root:
        raise ValueError(f"Refusing to clean path outside .agent_tmp/: {resolved}")
    trash = _trash_script()
    if sys.platform == "win32" and trash is not None:
        for attempt in range(3):
            res = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(trash), "-Path", str(resolved)],
                capture_output=True, text=True, check=False,
            )
            if res.returncode == 0 or not resolved.exists():
                return
            if attempt < 2:
                time.sleep(0.5)
        return
    import shutil
    shutil.rmtree(resolved, ignore_errors=True)


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    merged = {**os.environ, "PYTHONUTF8": "1"}
    for noisy in ("HS_COPILOT_TRACKER_SESSION", "PYTHONOPTIMIZE"):
        merged.pop(noisy, None)
    if extra:
        merged.update(extra)
    return merged


def _run_cmd(args: list[str], *, cwd: Path = ROOT, env: dict[str, str] | None = None, timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(
        args, cwd=cwd, env=_clean_env(env),
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
    )


# ---------------------------------------------------------------------------
# Isolated worker executed against a target backend directory (supports --compare-ref)
# ---------------------------------------------------------------------------
CORE_WORKER = r'''
import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

backend_dir = Path(sys.argv[1])
mode = sys.argv[2]  # "core" | "real" | "live"
real_db_arg = sys.argv[3]
real_log_arg = sys.argv[4]
sys.path.insert(0, str(backend_dir))

from app.game.engine import StreamingStateAdapter
from app.knowledge.engine import KnowledgeStore
from app.logs.live import LiveLogs, STALE_AFTER_SECONDS
from app.logs.parsers import LogModeAdapter
from app.logs.watcher import HearthstoneLogWatcher
from app.match_history import MatchHistory
from app.routes_phase3a import state_snapshot

def record(body, method="DebugPrintPower"):
    return f"D 01:02:03.0000000 GameState.{method}() - {body}\n"

def entity(eid, cid, **tags):
    return [record(f"FULL_ENTITY - Creating ID={eid} CardID={cid}"),
            *(record(f"    tag={k} value={v}") for k, v in tags.items())]

def change(eid, key, val):
    return record(f"TAG_CHANGE Entity={eid} tag={key} value={val}")

def opening_base():
    return [
        record("CREATE_GAME"),
        record("GameEntity EntityID=1"),
        record("    tag=TURN value=3"),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=11]"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=2 lo=22]"),
        record("    tag=RESOURCES value=5"),
        record("    tag=RESOURCES_USED value=2"),
        *entity(4, "ENEMY_HIDDEN", CONTROLLER=1, ZONE="HAND", CARDTYPE="MINION"),
        *entity(5, "SECRET_DECK", ZONE="DECK", CONTROLLER=1),
        *entity(6, "OWN", ZONE="HAND", CARDTYPE="MINION", CONTROLLER=2, COST=0, ATK=0, HEALTH=4),
    ]

def local_action():
    return [record("id=1", "DebugPrintOptions"), record("option 1 type=POWER mainEntity=6", "DebugPrintOptions")]

def run_core():
    out = {}

    # A. Opening deck protection vs Mid-game reconnect generated card
    a_open = StreamingStateAdapter()
    a_open.tracker_only = True
    for ln in [
        record("CREATE_GAME"), record("GameEntity EntityID=1"), record("    tag=TURN value=1"),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=11]"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=2 lo=22]"),
        *entity(6, "OWN", ZONE="HAND", CARDTYPE="MINION", CONTROLLER=2, COST=0, ATK=0, HEALTH=4),
        *entity(16, "", CONTROLLER=2, ZONE="DECK"),
        *local_action(),
        record("SHOW_ENTITY - Updating Entity=16 CardID=BE_013"),
        record("    tag=ZONE value=HAND"), record("    tag=CONTROLLER value=2"), record("    tag=CREATOR value=99"),
    ]:
        a_open.consume_power_line(ln)
    a_recon = StreamingStateAdapter()
    a_recon.tracker_only = True
    for ln in [
        record("CREATE_GAME"), record("GameEntity EntityID=1"), record("    tag=TURN value=10"),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=11]"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=2 lo=22]"),
        *entity(6, "OWN", ZONE="HAND", CARDTYPE="MINION", CONTROLLER=2, COST=0, ATK=0, HEALTH=4),
        *entity(60, "", CONTROLLER=2, ZONE="DECK"),
        *local_action(),
        record("SHOW_ENTITY - Updating Entity=60 CardID=TTN_450t"),
        record("    tag=ZONE value=HAND"), record("    tag=CONTROLLER value=2"), record("    tag=CREATOR value=99"),
    ]:
        a_recon.consume_power_line(ln)
    out["deck_origin"] = {
        "turn1_late_creator_origin": a_open.instances.cards[16].origin,
        "midgame_reconnect_creator_origin": a_recon.instances.cards[60].origin,
    }

    # B. Opponent Coin after SendChoices + multi-underscore event Coin skins (+ negative non-coin checks)
    coin_fn = getattr(__import__("app.game.engine", fromlist=["is_coin_card_id"]), "is_coin_card_id", None)
    a_coin = StreamingStateAdapter()
    a_coin.tracker_only = True
    for ln in [
        record("CREATE_GAME"), record("GameEntity EntityID=1"), record("    tag=TURN value=1"),
        record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=1]"),
        record("    tag=FIRST_PLAYER value=1"), record("    tag=MULLIGAN_STATE value=INPUT"),
        record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=1 lo=2]"),
        record("    tag=MULLIGAN_STATE value=INPUT"),
        *[x for eid in range(4, 34) for x in entity(eid, "", CONTROLLER=1, ZONE="DECK")],
        *[x for eid in range(34, 64) for x in entity(eid, "", CONTROLLER=2, ZONE="DECK")],
        *[change(eid, "ZONE", "HAND") for eid in (4, 5, 6)],
        record("id=1 Player=2 TaskList=1 ChoiceType=MULLIGAN CountMin=0 CountMax=3", "DebugPrintEntityChoices"),
        record("Entities[0]=[entityName=Card id=4 zone=HAND]", "DebugPrintEntityChoices"),
        record("Entities[1]=[entityName=Card id=5 zone=HAND]", "DebugPrintEntityChoices"),
        record("Entities[2]=[entityName=Card id=6 zone=HAND]", "DebugPrintEntityChoices"),
        record("id=1 ChoiceType=MULLIGAN", "SendChoices"),
        *[change(eid, "ZONE", "HAND") for eid in (34, 35, 36, 37)],
        *entity(68, "", CONTROLLER=2, ZONE="HAND"),
    ]:
        a_coin.consume_power_line(ln)
    lt_coin = state_snapshot(a_coin, LogModeAdapter())["live_tracker"]
    out["opponent_coin"] = {
        "detected_after_send_choices": any(s.get("source") == "coin" for s in lt_coin.get("held_cards", [])),
        "event_coin_skins_matched": bool(
            coin_fn
            and all(coin_fn(c) for c in ("GAME_005", "TIME_EVENT_COIN", "JAIL_EVENT_COIN", "DFT_ALEX_COIN1"))
            and not any(coin_fn(c) for c in ("CS2_029", "CORE_CS2_029", "EX1_287", ""))
        ),
    }

    # C. Localized reconnect ("你" & "You") + post-death class retention + unknown perspective guard
    def run_reconnect_placeholder(placeholder):
        a = StreamingStateAdapter()
        a.tracker_only = True
        for ln in [
            record("CREATE_GAME"), record("GameEntity EntityID=1"), record("    tag=TURN value=15"),
            record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=1]"),
            record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=1 lo=2]"),
            record(f"PlayerID=1, PlayerName={placeholder}", "DebugPrintGame"),
            record("PlayerID=2, PlayerName=Rival#9999", "DebugPrintGame"),
            *entity(74, "HERO_06ag", CONTROLLER=1, ZONE="PLAY", CARDTYPE="HERO", CLASS="DRUID", HEALTH=30),
            *entity(76, "HERO_01bn", CONTROLLER=2, ZONE="PLAY", CARDTYPE="HERO", CLASS="WARRIOR", HEALTH=30),
            change(2, "HERO_ENTITY", 74), change(3, "HERO_ENTITY", 76),
        ]:
            a.consume_power_line(ln)
        before_persp = state_snapshot(a, LogModeAdapter())["live_tracker"]
        for ln in [
            *entity(10, "CS2_029", CONTROLLER=1, ZONE="HAND", CARDTYPE="SPELL"),
            record("id=1", "DebugPrintOptions"), record("option 1 type=POWER mainEntity=10", "DebugPrintOptions"),
            record("BLOCK_START BlockType=PLAY Entity=10 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
            record("TAG_CHANGE Entity=Hero#1234 tag=NUM_CARDS_PLAYED_THIS_TURN value=1"),
            record("BLOCK_END"),
            change(76, "ZONE", "GRAVEYARD"),
            record("TAG_CHANGE Entity=Hero#1234 tag=PLAYSTATE value=WON"),
            record("TAG_CHANGE Entity=Rival#9999 tag=PLAYSTATE value=LOST"),
            record("TAG_CHANGE Entity=GameEntity tag=STATE value=COMPLETE"),
        ]:
            a.consume_power_line(ln)
        after_end = state_snapshot(a, LogModeAdapter())["live_tracker"]
        return {
            "unknown_persp_classes": [before_persp.get("own_class"), before_persp.get("opponent_class")],
            "outcome": a.power_outcome(),
            "post_death_classes": [after_end.get("own_class"), after_end.get("opponent_class")],
        }
    out["reconnect_zh"] = run_reconnect_placeholder("你")
    out["reconnect_en"] = run_reconnect_placeholder("You")

    # D. Named secrets, multi-secret probes, hidden-identity invariance, edge guards, HIDE_ENTITY anonymity
    def run_secret_pair(id1, id2):
        a = StreamingStateAdapter()
        a.tracker_only = True
        for ln in [
            *opening_base(),
            record("FormatType=FT_STANDARD", "DebugPrintGame"),
            record("GameType=GT_RANKED", "DebugPrintGame"),
            *entity(20, "HERO_08", CONTROLLER=1, ZONE="PLAY", CARDTYPE="HERO", CLASS="MAGE", HEALTH=30),
            change(2, "HERO_ENTITY", 20),
            *entity(22, "CS2_189", CONTROLLER=2, ZONE="PLAY", CARDTYPE="MINION", ATK=2, HEALTH=2),
            *entity(25, "CS2_029", CONTROLLER=2, ZONE="HAND", CARDTYPE="SPELL"),
            *local_action(),
            change(1, "TURN", 5), change(3, "CURRENT_PLAYER", 1),
            *entity(30, id1, CONTROLLER=1, ZONE="SECRET", SECRET=1),
            *entity(31, id2, CONTROLLER=1, ZONE="SECRET", SECRET=1),
            record("BLOCK_START BlockType=PLAY Entity=25 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
            change(25, "ZONE", "GRAVEYARD"), record("BLOCK_END"),
            record("BLOCK_START BlockType=ATTACK Entity=22 EffectCardId= EffectIndex=-1 Target=20 SubOption=-1"),
            record("BLOCK_END"),
            *entity(75, "FP1_030", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", ATK=5, HEALTH=5),
            record("HIDE_ENTITY - Entity=75 tag=ZONE value=HAND"),
            *entity(70, "BT_188", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", ATK=1, HEALTH=4),
            *entity(32, "PRIVATE_OFFCLASS", CONTROLLER=1, ZONE="SECRET", SECRET=1, CREATOR=70),
            record("HIDE_ENTITY - Entity=70 tag=ZONE value=HAND"),
            record("CHANGE_ENTITY - Updating Entity=70 CardID=CS2_tk1"),
        ]:
            a.consume_power_line(ln)
        return a, state_snapshot(a, LogModeAdapter())["live_tracker"]

    _, s1 = run_secret_pair("PRIVATE_SECRET_ALPHA", "PRIVATE_SECRET_BETA")
    _, s2 = run_secret_pair("PRIVATE_SECRET_GAMMA", "PRIVATE_SECRET_DELTA")
    j1, j2 = json.dumps(s1, sort_keys=True), json.dumps(s2, sort_keys=True)

    sec_info = {"available": False}
    try:
        from app.game.secrets import load_secret_catalog, resolve_secret_slot
        store = KnowledgeStore()
        try:
            store.import_cards([
                {"id": "CORE_EX1_287", "name": "法术反制", "cardClass": "MAGE", "cost": 3, "set": "CORE", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
                {"id": "CORE_EX1_289", "name": "寒冰护体", "cardClass": "MAGE", "cost": 3, "set": "CORE", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
                {"id": "CORE_LOOT_101", "name": "爆炸符文", "cardClass": "MAGE", "cost": 3, "set": "CORE", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
                {"id": "CORE_BAR_812", "name": "绿洲盟军", "cardClass": "MAGE", "cost": 3, "set": "CORE", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
                {"id": "JAIL_315", "name": "秘法误导", "cardClass": "MAGE", "cost": 3, "set": "ESCAPEFROM_VIOLET_HOLD", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
                {"id": "END_024", "name": "无穷烈焰", "cardClass": "MAGE", "cost": 3, "set": "TIME_TRAVEL", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
                {"id": "EX1_294", "name": "镜像实体", "cardClass": "MAGE", "cost": 3, "set": "EXPERT1", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
                {"id": "CORE_ULD_152", "name": "压感陷阱", "cardClass": "HUNTER", "cost": 2, "set": "CORE", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
                {"id": "EX1_533", "name": "误导", "cardClass": "HUNTER", "cost": 2, "set": "EXPERT1", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
                {"id": "EX1_609", "name": "狙击", "cardClass": "HUNTER", "cost": 2, "set": "EXPERT1", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
                {"id": "WON_018", "name": "狙击", "cardClass": "HUNTER", "cost": 2, "set": "WONDERS", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
            ])
            cat = load_secret_catalog(store)
            res_std = resolve_secret_slot(cat, opponent_class="MAGE", format_type="standard", probes=s1["secret_slots"][0].get("probes") or [])
            res_off = resolve_secret_slot(cat, opponent_class="MAGE", format_type="standard", creator_card_id=s1["secret_slots"][2].get("creator_card_id"))
            res_wild_h = resolve_secret_slot(cat, opponent_class="HUNTER", format_type="wild", probes=[
                {"action": "spell", "turn": 4, "opp_board_space": True, "own_has_minion": False},
                {"action": "attack_hero_hero", "turn": 4, "opp_board_space": True, "any_minion_on_board": False},
            ])
            sec_info = {
                "available": True,
                "std_mage_candidates": sorted(c["card_id"] for c in res_std["named_candidates"]),
                "std_mage_eliminated": sorted(c["card_id"] for c in res_std["eliminated_cards"]),
                "off_class_scope_after_bounce_polymorph": res_off["pool_scope"],
                "wild_hunter_dormant_and_empty_preserved": sorted(c["card_id"] for c in res_wild_h["named_candidates"]),
            }
        finally:
            store.connection.close()
    except Exception as exc:
        sec_info["error"] = f"{type(exc).__name__}: {exc}"

    held_cards = s1.get("held_cards", [])
    out["secrets_and_privacy"] = {
        **sec_info,
        "hidden_identity_invariant": (j1 == j2) and ("PRIVATE" not in j1),
        "hide_entity_keeps_hand_slot_anonymous": bool(held_cards) and all("known_card_id" not in s for s in held_cards),
        "return_history_names_bounced": any(r.get("card_id") == "FP1_030" for r in s1.get("return_history", [])),
    }

    # E. Mechanics, Weapons (HEALTH fallback + WINDFURY=3), TIMEOUT=0 reset & 60s staleness
    with tempfile.TemporaryDirectory() as td:
        lp = Path(td) / "Hearthstone_2026_12_31_12_00_00"
        lp.mkdir()
        (lp / "Power.log").write_text("".join([
            *opening_base(), *local_action(), change(1, "TURN", 5), change(3, "CURRENT_PLAYER", 1),
            change(3, "TIMEOUT", 75), change(3, "CORPSES", 4),
            *entity(80, "WPN_MOD", CONTROLLER=2, ZONE="PLAY", CARDTYPE="WEAPON", ATK=4, DURABILITY=0, HEALTH=3, DAMAGE=1),
            *entity(81, "GVG_111t", CONTROLLER=2, ZONE="PLAY", CARDTYPE="MINION", ATK=4, HEALTH=8, WINDFURY=3, EXHAUSTED=0),
        ]), encoding="utf-8")
        prev_logs = os.environ.get("HS_LOGS_DIR")
        os.environ["HS_LOGS_DIR"] = td
        try:
            a_mech = StreamingStateAdapter()
            a_mech.tracker_only = True
            ll = LiveLogs(HearthstoneLogWatcher(), a_mech, LogModeAdapter())
            asyncio.run(ll.poll())
            lt_m1 = state_snapshot(a_mech, LogModeAdapter())["live_tracker"]
            ll.last_event_at = time.time() - 60
            st60 = ll.status()["status"]
            ll.last_event_at = time.time() - 120
            st120 = ll.status()["status"]
            a_mech.consume_power_line(change(3, "TIMEOUT", 0))
            lt_m2 = state_snapshot(a_mech, LogModeAdapter())["live_tracker"]
        finally:
            if prev_logs is None:
                os.environ.pop("HS_LOGS_DIR", None)
            else:
                os.environ["HS_LOGS_DIR"] = prev_logs
    out["mechanics_and_staleness"] = {
        "weapon": (lt_m1.get("weapons") or [None])[0],
        "effective_attack_me": (lt_m1.get("effective_attack") or [None])[0],
        "corpses_me": (lt_m1.get("mechanic_counters") or {}).get("me", {}).get("corpses"),
        "status_60s_on_75s_turn": st60,
        "status_120s_on_75s_turn": st120,
        "timeout_cleared_on_zero": lt_m2.get("turn_timeout") is None,
    }

    # F. Constructed card search, history mode separation & log.config check
    ks = KnowledgeStore()
    try:
        ks.import_cards([
            {"id": "CS2_029", "name": "火球术", "text": "造成6点伤害", "cardClass": "MAGE", "cost": 4, "set": "CORE", "type": "SPELL", "collectible": True},
            {"id": "BG_029", "name": "火球术", "text": "战棋", "cardClass": "MAGE", "cost": 4, "set": "BATTLEGROUNDS", "type": "SPELL", "collectible": False},
            {"id": "VAN_CS2_029", "name": "火球术", "text": "怀旧", "cardClass": "MAGE", "cost": 4, "set": "VANILLA", "type": "SPELL", "collectible": True},
        ])
        try:
            hits = [c["card_id"] for c in ks.search_cards("火球术", 10, collectible=True, constructed_only=True, card_class="MAGE", cost=4)]
        except TypeError:
            hits = None
    finally:
        ks.connection.close()

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        hist = MatchHistory(conn)
        hist.configure(enabled=True)
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(tracker_results)")]
        try:
            hist.record("1" * 64, "win", format_type="standard", game_type="ranked")
            hist.record("2" * 64, "loss", format_type="wild", game_type="casual")
            hist.record("3" * 64, "win", format_type="standard", game_type="vs_ai")
            ranked_std = hist.filtered({"format": "standard", "game_type": "ranked"})
            hist_res = {"supported": True, "ranked_std_wins": sum(g["win"] for g in ranked_std["groups"]),
                        "ranked_std_matched": len(ranked_std["recent"]), "tracker_results_cols": cols}
        except TypeError:
            hist_res = {"supported": False, "tracker_results_cols": cols}
    finally:
        conn.close()

    log_cfg_res = {"supported": False}
    try:
        from app.logs.watcher import inspect_log_config
        with tempfile.TemporaryDirectory() as td:
            prev_dir = os.environ.pop("HS_LOGS_DIR", None)
            prev_lad = os.environ.get("LOCALAPPDATA")
            os.environ["LOCALAPPDATA"] = td
            try:
                miss = inspect_log_config()["status"]
                cfg = Path(td) / "Blizzard" / "Hearthstone" / "log.config"
                cfg.parent.mkdir(parents=True)
                cfg.write_text("[Power]\nFilePrinting=True\n[Power]\nVerbose=True\nNote=100%ok\n[Decks]\nFilePrinting=True\n", encoding="utf-8")
                ok = inspect_log_config()["status"]
            finally:
                if prev_dir is not None:
                    os.environ["HS_LOGS_DIR"] = prev_dir
                if prev_lad is None:
                    os.environ.pop("LOCALAPPDATA", None)
                else:
                    os.environ["LOCALAPPDATA"] = prev_lad
        log_cfg_res = {"supported": True, "missing": miss, "dup_and_percent_ok": ok}
    except ImportError:
        pass

    out["search_history_onboarding"] = {
        "constructed_search_hits": hits,
        "history": hist_res,
        "log_config": log_cfg_res,
    }
    return out

def run_real():
    out = {}
    db_path = Path(real_db_arg) if real_db_arg else None
    log_path = Path(real_log_arg) if real_log_arg else None
    if db_path and db_path.is_file():
        # Use immutable=1 (or temp copy if -wal exists) so SQLite NEVER creates -wal/-shm sidecars in backend/data/.
        wal_path = db_path.with_name(db_path.name + "-wal")
        tmp_dir = None
        try:
            if wal_path.exists():
                tmp_dir = tempfile.TemporaryDirectory()
                copied = Path(tmp_dir.name) / db_path.name
                shutil.copy2(db_path, copied)
                shutil.copy2(wal_path, Path(tmp_dir.name) / wal_path.name)
                shm_path = db_path.with_name(db_path.name + "-shm")
                if shm_path.exists():
                    shutil.copy2(shm_path, Path(tmp_dir.name) / shm_path.name)
                uri = copied.resolve().as_uri() + "?mode=ro"
            else:
                uri = db_path.resolve().as_uri() + "?mode=ro&immutable=1"
            ro_store = KnowledgeStore.__new__(KnowledgeStore)
            ro_store.connection = sqlite3.connect(uri, uri=True)
            ro_store.connection.row_factory = sqlite3.Row
            try:
                total = ro_store.connection.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
                unfiltered = ro_store.search_cards("火球术", 20)
                try:
                    filtered = ro_store.search_cards("火球术", 20, collectible=True, constructed_only=True, card_class="MAGE", cost=4)
                    filter_ok = True
                except TypeError:
                    filtered = unfiltered
                    filter_ok = False
                std_mage_cnt = None
                sec_err = None
                try:
                    from app.game.secrets import load_secret_catalog, resolve_secret_slot
                    cat = load_secret_catalog(ro_store)
                    std_mage_cnt = len(resolve_secret_slot(cat, opponent_class="MAGE", format_type="standard")["named_candidates"])
                except Exception as exc:
                    sec_err = f"{type(exc).__name__}: {exc}"
            finally:
                ro_store.connection.close()
        finally:
            if tmp_dir is not None:
                tmp_dir.cleanup()
        out["real_db"] = {
            "total_cards": total,
            "constructed_filter_supported": filter_ok,
            "fireball_unfiltered": len(unfiltered),
            "fireball_unfiltered_non_collectible": sum(1 for c in unfiltered if not c.get("collectible")),
            "fireball_filtered": len(filtered),
            "fireball_filtered_non_collectible": sum(1 for c in filtered if not c.get("collectible")),
            "std_mage_secret_pool_count": std_mage_cnt,
            **({"secret_error": sec_err} if sec_err else {}),
        }
    if log_path and log_path.is_file():
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        starts = [i for i, ln in enumerate(lines) if "GameState.DebugPrintPower() - CREATE_GAME" in ln]
        seg1 = lines[starts[0]:starts[1]] if len(starts) >= 2 else lines
        seg2 = lines[starts[1]:] if len(starts) >= 2 else []
        t0 = time.perf_counter()
        a1 = StreamingStateAdapter(); a1.tracker_only = True
        coin_seen = False
        for i, ln in enumerate(seg1):
            a1.consume_power_line(ln)
            if i == 1500:
                mid = state_snapshot(a1, LogModeAdapter())["live_tracker"]
                coin_seen = any(s.get("source") == "coin" for s in mid.get("held_cards", []))
        ms1 = round((time.perf_counter() - t0) * 1000, 1)
        lt1 = state_snapshot(a1, LogModeAdapter())["live_tracker"]
        ll = LiveLogs(HearthstoneLogWatcher(), a1, LogModeAdapter())
        stale_fn = getattr(ll, "_stale_threshold", None)
        out["real_log_seg1"] = {
            "lines": len(seg1),
            "replay_ms": ms1,
            "parse_error": a1.parse_error,
            "orig_deck_me": sum(1 for c in a1.instances.cards.values() if c.original_owner == "me" and c.origin == "deck"),
            "opponent_coin_detected": coin_seen,
            "format_type": lt1.get("format_type"),
            "game_type": lt1.get("game_type"),
            "own_class": lt1.get("own_class"),
            "opponent_class": lt1.get("opponent_class"),
            "turn_timeout": lt1.get("turn_timeout"),
            "stale_threshold": stale_fn() if callable(stale_fn) else STALE_AFTER_SECONDS,
            "corpses_me": (lt1.get("mechanic_counters") or {}).get("me", {}).get("corpses"),
            "spells_me": (lt1.get("mechanic_counters") or {}).get("me", {}).get("spells_played"),
            "resurrect_me": (lt1.get("resurrect_pool") or {}).get("me", {}).get("total"),
            "resurrect_opp": (lt1.get("resurrect_pool") or {}).get("opponent", {}).get("total"),
            "analysis_request_id": lt1.get("analysis_request_id"),
        }
        if seg2:
            t1 = time.perf_counter()
            a2 = StreamingStateAdapter(); a2.tracker_only = True
            for ln in seg2:
                a2.consume_power_line(ln)
            ms2 = round((time.perf_counter() - t1) * 1000, 1)
            lt2 = state_snapshot(a2, LogModeAdapter())["live_tracker"]
            out["real_log_seg2"] = {
                "lines": len(seg2),
                "replay_ms": ms2,
                "parse_error": a2.parse_error,
                "outcome": a2.power_outcome(),
                "own_class": lt2.get("own_class"),
                "opponent_class": lt2.get("opponent_class"),
                "has_creator": any("creator_dbf_id" in s or "creator_card_id" in s for s in lt2.get("held_cards", [])),
                "has_weapon": any(bool(w) for w in (lt2.get("weapons") or [])),
            }
    return out

def run_live():
    from fastapi.testclient import TestClient
    from hearthstone import deckstrings
    from hearthstone.enums import FormatType
    from app import main as app_main

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        data_dir = td_path / "data"
        logs_dir = td_path / "logs"
        session = logs_dir / "Hearthstone_2026_12_31_22_00_00"
        data_dir.mkdir()
        session.mkdir(parents=True)
        os.environ["HS_COPILOT_DATA_DIR"] = str(data_dir)
        os.environ["HS_LOGS_DIR"] = str(logs_dir)

        deck = deckstrings.Deck()
        deck.format = FormatType.FT_STANDARD
        deck.heroes = [637]
        deck.cards = [(315, 30)]
        deck.sideboards = [(69607, 1, 90749)]
        code = deck.as_deckstring

        (session / "Decks.log").write_text(
            f"D 01:01:00.0000000 Finding Game With Deck:\n"
            f"D 01:01:00.0000001 ### Live E2E\n"
            f"D 01:01:00.0000002 # Deck ID: 777\n"
            f"D 01:01:00.0000003 {code}\n",
            encoding="utf-8",
        )
        power_lines = [
            *opening_base(),
            record("GameType=GT_RANKED", "DebugPrintGame"),
            change(3, "TIMEOUT", 75),
            change(3, "CORPSES", 3),
            *entity(20, "HERO_08", CONTROLLER=1, ZONE="PLAY", CARDTYPE="HERO", CLASS="MAGE", HEALTH=30),
            change(2, "HERO_ENTITY", 20),
            *entity(23, "CS2_189", CONTROLLER=2, ZONE="PLAY", CARDTYPE="MINION", ATK=2, HEALTH=2),
            *local_action(),
            change(1, "TURN", 4),
            change(3, "CURRENT_PLAYER", 1),
            *entity(30, "PRIVATE_WS_SECRET", CONTROLLER=1, ZONE="SECRET", SECRET=1),
            record("BLOCK_START BlockType=ATTACK Entity=23 EffectCardId= EffectIndex=-1 Target=20 SubOption=-1"),
            record("BLOCK_END"),
        ]
        raw = "".join(power_lines)
        chunks = [raw[:140], raw[140:500], raw[500:]]

        with TestClient(app_main.app) as client:
            client.post("/api/tracker/mode", json={"enabled": True}).raise_for_status()
            analyze_resp = client.post("/api/analyze", json={"mode": 0})
            store = app_main._require_store()
            store.import_cards([
                {"id": "CORE_EX1_287", "dbfId": 69607, "name": "法术反制", "cardClass": "MAGE", "cost": 3, "set": "CORE", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
                {"id": "CORE_EX1_289", "dbfId": 69548, "name": "寒冰护体", "cardClass": "MAGE", "cost": 3, "set": "CORE", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
                {"id": "CORE_LOOT_101", "dbfId": 69644, "name": "爆炸符文", "cardClass": "MAGE", "cost": 3, "set": "CORE", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
                {"id": "ETC_080", "dbfId": 90749, "name": "乐队经理精英牛头人酋长", "cardClass": "NEUTRAL", "cost": 4, "set": "ETC", "type": "MINION", "collectible": True},
                {"id": "CS2_029", "dbfId": 315, "name": "火球术", "cardClass": "MAGE", "cost": 4, "set": "CORE", "type": "SPELL", "collectible": True},
                {"id": "BG_029", "dbfId": 999001, "name": "火球术", "cardClass": "MAGE", "cost": 4, "set": "BATTLEGROUNDS", "type": "SPELL", "collectible": False},
            ])
            pf = session / "Power.log"
            for chunk in chunks:
                with pf.open("ab") as handle:
                    handle.write(chunk.encode("utf-8"))
                client.post("/api/logs/poll").raise_for_status()

            # Warm up 1 request before timing p50/p95 so cold cache creation never flakes CI
            warm = client.get("/api/state")
            warm.raise_for_status()
            assert "PRIVATE" not in warm.text
            latencies = []
            state = None
            for _ in range(10):
                t0 = time.perf_counter()
                resp = client.get("/api/state")
                resp.raise_for_status()
                latencies.append((time.perf_counter() - t0) * 1000)
                assert "PRIVATE" not in resp.text
                state = resp.json()
            latencies.sort()

            diag = client.get("/api/diagnostics").json()
            search = client.get("/api/knowledge/cards?q=%E7%81%AB%E7%90%83%E6%9C%AF&collectible=true&constructed_only=true&card_class=MAGE&cost=4").json()

            with client.websocket_connect("/ws/events") as ws:
                ws_raw = ws.receive_text()
            assert "PRIVATE" not in ws_raw
            ws_data = json.loads(ws_raw)

            lt = state["live_tracker"]
            slot = lt["secret_slots"][0]
            return {
                "tracker_only": state["tracker_only"],
                "analysis_request_id": state["analysis_request_id"],
                "analyze_blocked_status": analyze_resp.status_code,
                "log_status": state.get("log_status", {}).get("status"),
                "decks_format_fallback": lt["format_type"],
                "sideboard_resolved": [s["card_id"] for s in lt.get("sideboard", [])],
                "secret_pool_scope": slot["pool_scope"],
                "secret_eliminated": [c["card_id"] for c in slot["eliminated_cards"]],
                "secret_candidates": sorted(c["card_id"] for c in slot["named_candidates"]),
                "search_card_ids": [c["card_id"] for c in search["cards"]],
                "log_config_status": diag["log_config"]["status"],
                "ws_tracker_only": ws_data.get("tracker_only"),
                "ws_has_snapshot": ws_data.get("live_tracker", {}).get("has_snapshot"),
                "api_state_p50_ms": round(latencies[len(latencies) // 2], 2),
                "api_state_p95_ms": round(latencies[int(len(latencies) * 0.95)], 2),
                "zero_private_leaks": ("PRIVATE" not in json.dumps(state)) and ("PRIVATE" not in ws_raw),
            }

if mode == "core":
    print(json.dumps(run_core(), ensure_ascii=False))
elif mode == "real":
    print(json.dumps(run_real(), ensure_ascii=False))
elif mode == "live":
    print(json.dumps(run_live(), ensure_ascii=False))
elif mode == "batch":
    import tracemalloc
    from app.logs.watcher import discover_logs_roots

    raw_dirs = json.loads(real_log_arg) if real_log_arg else []
    include_auto = (real_db_arg == "auto")
    roots = []
    seen_roots = set()
    for d in raw_dirs:
        p = Path(d).resolve()
        if p not in seen_roots:
            seen_roots.add(p)
            roots.append(p)
    if include_auto:
        for r in [backend_dir.parent / ".local" / "power_logs", *discover_logs_roots()]:
            try:
                rp = r.resolve()
            except OSError:
                continue
            if rp.is_dir() and rp not in seen_roots:
                seen_roots.add(rp)
                roots.append(rp)

    log_files = []
    seen_files = set()
    for r in roots:
        if r.is_file() and r.name.lower() == "power.log":
            candidates = [r]
        elif r.is_dir():
            candidates = sorted(r.rglob("Power.log"))
        else:
            candidates = []
        for lf in candidates:
            rlf = lf.resolve()
            if rlf not in seen_files:
                seen_files.add(rlf)
                log_files.append(rlf)

    tracemalloc.start()
    t_all = time.perf_counter()
    segments = []
    total_lines = 0
    parse_errors = 0
    zero_model_all = True
    continuous_ok = True
    completed_games = 0
    resolved_outcomes = 0
    opening_30_or_40 = 0
    checkpoint_runs = 0
    checkpoint_passed = 0
    checkpoint_errors = []
    scripts_dir = str(backend_dir / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)

    for f_idx, lf in enumerate(log_files, 1):
        lines = lf.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        total_lines += len(lines)
        starts = [i for i, ln in enumerate(lines) if "GameState.DebugPrintPower() - CREATE_GAME" in ln]
        if not starts:
            continue
        # Continuous cross-match stream on ONE adapter to catch state-bleeding regressions
        a_cont = StreamingStateAdapter()
        a_cont.tracker_only = True
        for ln in lines:
            a_cont.consume_power_line(ln)
            if a_cont.parse_error:
                continuous_ok = False
                break
        if state_snapshot(a_cont, LogModeAdapter())["live_tracker"].get("analysis_request_id") is not None:
            zero_model_all = False

        # Individual per-match segment replay
        for s_idx, st in enumerate(starts, 1):
            end = starts[s_idx] if s_idx < len(starts) else len(lines)
            seg_lines = lines[st:end]
            t_seg = time.perf_counter()
            a = StreamingStateAdapter()
            a.tracker_only = True
            for ln in seg_lines:
                a.consume_power_line(ln)
            seg_ms = round((time.perf_counter() - t_seg) * 1000, 1)
            lt = state_snapshot(a, LogModeAdapter())["live_tracker"]
            orig_me = sum(1 for c in a.instances.cards.values() if c.original_owner == "me" and c.origin == "deck")
            if a.parse_error:
                parse_errors += 1
            if lt.get("analysis_request_id") is not None:
                zero_model_all = False
            outcome = a.power_outcome()
            is_trackable_finished = (
                a.state.game_over
                and not a._spectating
                and a._my_player_id is not None
                and len(a._player_entities) == 2
            )
            if is_trackable_finished:
                completed_games += 1
                if outcome in ("win", "loss", "tie"):
                    resolved_outcomes += 1
            if orig_me in (30, 40):
                opening_30_or_40 += 1
            segments.append({
                "id": f"log_{f_idx:02d}/seg_{s_idx:02d}",
                "lines": len(seg_lines),
                "replay_ms": seg_ms,
                "parse_error": a.parse_error,
                "format_type": lt.get("format_type"),
                "game_type": lt.get("game_type"),
                "turn_number": lt.get("turn_number"),
                "own_class": lt.get("own_class"),
                "opponent_class": lt.get("opponent_class"),
                "game_over": a.state.game_over,
                "outcome": outcome,
                "orig_deck_me": orig_me,
                "deaths": len(lt.get("death_history") or []),
            })

        # Run companion checkpoint file if present beside Power.log
        for cp in sorted(lf.parent.glob("*.checkpoints.json")):
            checkpoint_runs += 1
            try:
                import verify_tracker_checkpoints as vtc
                exp = vtc.labels(cp.read_text(encoding="utf-8-sig"))
                with lf.open("rb") as fh:
                    res = asyncio.run(vtc.verify(fh, exp))
                if isinstance(res, dict) and res.get("status") == "pass":
                    checkpoint_passed += 1
                else:
                    checkpoint_errors.append(f"log_{f_idx:02d}/{cp.name}: {res}")
            except Exception as exc:
                checkpoint_errors.append(f"log_{f_idx:02d}/{cp.name}: {type(exc).__name__}: {exc}")

    elapsed_s = max(1e-6, time.perf_counter() - t_all)
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    print(json.dumps({
        "files_scanned": len(log_files),
        "total_segments": len(segments),
        "total_lines": total_lines,
        "parse_errors": parse_errors,
        "continuous_reset_ok": continuous_ok,
        "zero_model_all": zero_model_all,
        "completed_games": completed_games,
        "resolved_outcomes": resolved_outcomes,
        "opening_30_or_40_games": opening_30_or_40,
        "checkpoint_runs": checkpoint_runs,
        "checkpoint_passed": checkpoint_passed,
        "checkpoint_errors": checkpoint_errors,
        "throughput_lines_per_sec": round(total_lines / elapsed_s, 1),
        "peak_memory_mib": round(peak_bytes / (1024 * 1024), 2),
        "segments": segments,
    }, ensure_ascii=False))
'''


def _run_worker(python: Path, backend_dir: Path, mode: str, real_db: Path | None, real_log: Path | None) -> dict[str, Any]:
    proc = subprocess.run(
        [str(python), "-B", "-", str(backend_dir), mode, str(real_db or ""), str(real_log or "")],
        input=CORE_WORKER,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        env=_clean_env(),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Acceptance worker ({mode}) failed:\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


def gate_compliance_and_compile(python: Path) -> GateResult:
    t0 = time.perf_counter()
    audit = _run_cmd([str(python), "-B", "backend/scripts/audit_client_compliance.py"])
    comp = _run_cmd([str(python), "-m", "compileall", "-q", "backend/app", "scripts"])
    ms = round((time.perf_counter() - t0) * 1000, 1)
    ok = audit.returncode == 0 and comp.returncode == 0 and bool(re.search(r"\b0 violations\b", audit.stdout))
    return GateResult(
        name="compliance_and_compile",
        status="PASS" if ok else "FAIL",
        duration_ms=ms,
        summary=audit.stdout.strip() if ok else f"audit={audit.returncode} compile={comp.returncode}",
        details={"audit_stdout": audit.stdout.strip(), "audit_stderr": audit.stderr.strip(), "compile_stderr": comp.stderr.strip()},
    )


def _evaluate_core_checks(data: dict[str, Any]) -> dict[str, bool]:
    return {
        "turn1_opening_protected": data["deck_origin"]["turn1_late_creator_origin"] == "deck",
        "midgame_reconnect_generated": data["deck_origin"]["midgame_reconnect_creator_origin"] == "generated",
        "opponent_coin_detected": data["opponent_coin"]["detected_after_send_choices"] is True,
        "event_coin_skins_matched": data["opponent_coin"]["event_coin_skins_matched"] is True,
        "zh_reconnect_win_and_classes": (
            data["reconnect_zh"]["unknown_persp_classes"] == [None, None]
            and data["reconnect_zh"]["outcome"] == "win"
            and data["reconnect_zh"]["post_death_classes"] == ["DRUID", "WARRIOR"]
        ),
        "en_reconnect_win_and_classes": (
            data["reconnect_en"]["unknown_persp_classes"] == [None, None]
            and data["reconnect_en"]["outcome"] == "win"
            and data["reconnect_en"]["post_death_classes"] == ["DRUID", "WARRIOR"]
        ),
        "named_secrets_std_mage": (
            data["secrets_and_privacy"].get("available") is True
            and data["secrets_and_privacy"].get("std_mage_candidates") == ["CORE_BAR_812", "CORE_LOOT_101", "END_024"]
            and data["secrets_and_privacy"].get("std_mage_eliminated") == ["CORE_EX1_287", "CORE_EX1_289", "JAIL_315"]
        ),
        "off_class_survives_bounce_polymorph": data["secrets_and_privacy"].get("off_class_scope_after_bounce_polymorph") == "unknown_pool",
        "dormant_and_empty_board_preserved": data["secrets_and_privacy"].get("wild_hunter_dormant_and_empty_preserved") == ["CORE_ULD_152", "EX1_533", "EX1_609"],
        "hidden_identity_invariant": data["secrets_and_privacy"]["hidden_identity_invariant"] is True,
        "hide_entity_anonymous_contract": (
            data["secrets_and_privacy"]["hide_entity_keeps_hand_slot_anonymous"] is True
            and data["secrets_and_privacy"]["return_history_names_bounced"] is True
        ),
        "weapon_windfury_corpses_timeout": (
            data["mechanics_and_staleness"]["weapon"] == {"card_id": "WPN_MOD", "attack": 4, "durability": 2}
            and data["mechanics_and_staleness"]["effective_attack_me"] == 16
            and data["mechanics_and_staleness"]["corpses_me"] == 4
            and data["mechanics_and_staleness"]["status_60s_on_75s_turn"] == "live"
            and data["mechanics_and_staleness"]["status_120s_on_75s_turn"] == "stale"
            and data["mechanics_and_staleness"]["timeout_cleared_on_zero"] is True
        ),
        "constructed_search_excludes_bg_vanilla": data["search_history_onboarding"]["constructed_search_hits"] == ["CS2_029"],
        "history_mode_separation": (
            data["search_history_onboarding"]["history"].get("supported") is True
            and data["search_history_onboarding"]["history"].get("ranked_std_wins") == 1
            and data["search_history_onboarding"]["history"].get("ranked_std_matched") == 1
            and data["search_history_onboarding"]["history"].get("tracker_results_cols") == ["game_key", "outcome"]
        ),
        "log_config_readonly_check": (
            data["search_history_onboarding"]["log_config"].get("supported") is True
            and data["search_history_onboarding"]["log_config"].get("missing") == "missing"
            and data["search_history_onboarding"]["log_config"].get("dup_and_percent_ok") == "ok"
        ),
    }


def gate_core_parity(python: Path, backend_dir: Path = ROOT / "backend") -> GateResult:
    t0 = time.perf_counter()
    data = _run_worker(python, backend_dir, "core", None, None)
    ms = round((time.perf_counter() - t0) * 1000, 1)
    checks = _evaluate_core_checks(data)
    failed = [k for k, v in checks.items() if not v]
    return GateResult(
        name="core_parity",
        status="PASS" if not failed else "FAIL",
        duration_ms=ms,
        summary=f"{len(checks) - len(failed)}/{len(checks)} invariants passed" + ("" if not failed else f" (failed: {', '.join(failed)})"),
        details={"checks": checks, "raw": data},
    )


def gate_live_service(python: Path) -> GateResult:
    t0 = time.perf_counter()
    data = _run_worker(python, ROOT / "backend", "live", None, None)
    ms = round((time.perf_counter() - t0) * 1000, 1)
    checks = {
        "tracker_only_zero_model": (
            data["tracker_only"] is True
            and data["analysis_request_id"] is None
            and data["analyze_blocked_status"] in (403, 409)
        ),
        "log_status_live": data["log_status"] == "live",
        "log_config_override": data["log_config_status"] == "override",
        "decks_format_fallback": data["decks_format_fallback"] == "standard",
        "sideboard_resolved": data["sideboard_resolved"] == ["CORE_EX1_287"],
        "secret_resolved_std": (
            data["secret_pool_scope"] == "class_format"
            and data["secret_eliminated"] == ["CORE_EX1_289"]
            and data["secret_candidates"] == ["CORE_EX1_287", "CORE_LOOT_101"]
        ),
        "constructed_search_clean": data["search_card_ids"] == ["CS2_029"],
        "ws_live_snapshot": data["ws_tracker_only"] is True and data["ws_has_snapshot"] is True,
        "zero_private_leaks": data["zero_private_leaks"] is True,
        "latency_p95_under_150ms": data["api_state_p95_ms"] < 150.0,
    }
    failed = [k for k, v in checks.items() if not v]
    return GateResult(
        name="live_http_ws_service",
        status="PASS" if not failed else "FAIL",
        duration_ms=ms,
        summary=f"{len(checks) - len(failed)}/{len(checks)} live E2E checks passed (p50={data['api_state_p50_ms']}ms, p95={data['api_state_p95_ms']}ms)",
        details={"checks": checks, "metrics": data},
    )


def gate_real_local_assets(python: Path, power_log: Path | None, *, explicit_power_log: bool = False) -> GateResult:
    t0 = time.perf_counter()
    if explicit_power_log and (power_log is None or not power_log.is_file()):
        return GateResult(
            name="real_local_assets",
            status="FAIL",
            duration_ms=0.0,
            summary=f"Explicit --power-log file does not exist: {power_log}",
        )
    db_present = PROD_DB.is_file()
    log_present = bool(power_log and power_log.is_file())
    if not db_present and not log_present:
        return GateResult(
            name="real_local_assets",
            status="SKIP",
            duration_ms=0.0,
            summary="No local production DB or real Power.log present (clean checkout)",
        )
    data = _run_worker(python, ROOT / "backend", "real", PROD_DB if db_present else None, power_log if log_present else None)
    ms = round((time.perf_counter() - t0) * 1000, 1)
    is_default_fixture = bool(log_present and DEFAULT_POWER_LOG.is_file() and power_log.resolve() == DEFAULT_POWER_LOG.resolve())
    checks: dict[str, bool] = {}
    if "real_db" in data:
        d = data["real_db"]
        checks["real_db_30k_cards"] = d["total_cards"] > 30000
        checks["real_db_fireball_zero_noise"] = d["constructed_filter_supported"] and d["fireball_filtered"] > 0 and d["fireball_filtered_non_collectible"] == 0
        checks["real_db_std_mage_secrets"] = (d["std_mage_secret_pool_count"] or 0) >= 4
    if "real_log_seg1" in data:
        s1 = data["real_log_seg1"]
        checks["real_log_seg1_no_parse_error"] = s1["parse_error"] is False
        checks["real_log_seg1_zero_model"] = s1["analysis_request_id"] is None and s1["lines"] > 0
        if is_default_fixture:
            checks["real_log_seg1_orig_deck_30"] = s1["orig_deck_me"] == 30
            checks["real_log_seg1_opponent_coin"] = s1["opponent_coin_detected"] is True
            checks["real_log_seg1_metadata_and_classes"] = (
                s1["format_type"] == "standard" and s1["game_type"] == "ranked"
                and s1["own_class"] == "DRUID" and s1["opponent_class"] == "WARRIOR"
            )
            checks["real_log_seg1_timeout_and_stale"] = s1["turn_timeout"] == 75 and s1["stale_threshold"] == 105
            checks["real_log_seg1_mechanics"] = (
                s1["corpses_me"] == 7 and s1["spells_me"] == 8
                and s1["resurrect_me"] == 7 and s1["resurrect_opp"] == 8
            )
    if "real_log_seg2" in data:
        s2 = data["real_log_seg2"]
        checks["real_log_seg2_no_parse_error"] = s2["parse_error"] is False
        if is_default_fixture:
            checks["real_log_seg2_reconnect_win"] = (
                s2["outcome"] == "win"
                and s2["own_class"] == "DRUID" and s2["opponent_class"] == "WARRIOR"
                and s2["has_creator"] is True and s2["has_weapon"] is True
            )
    failed = [k for k, v in checks.items() if not v]
    return GateResult(
        name="real_local_assets",
        status="PASS" if not failed else "FAIL",
        duration_ms=ms,
        summary=f"{len(checks) - len(failed)}/{len(checks)} real-asset checks passed" + ("" if not failed else f" (failed: {', '.join(failed)})"),
        details={"checks": checks, "is_default_fixture": is_default_fixture, "metrics": data},
    )


def gate_batch_power_logs(python: Path, log_dirs: list[Path], *, auto_discover: bool = False) -> GateResult:
    t0 = time.perf_counter()
    for d in log_dirs:
        if not d.exists():
            return GateResult(
                name="batch_power_logs",
                status="FAIL",
                duration_ms=0.0,
                summary=f"Explicit --power-logs-dir does not exist: {d}",
            )
    proc = subprocess.run(
        [
            str(python), "-B", "-", str(ROOT / "backend"), "batch",
            "auto" if auto_discover else "explicit",
            json.dumps([str(d.resolve()) for d in log_dirs]),
        ],
        cwd=ROOT,
        input=CORE_WORKER,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
        env=_clean_env(),
    )
    ms = round((time.perf_counter() - t0) * 1000, 1)
    if proc.returncode != 0:
        return GateResult("batch_power_logs", "FAIL", ms, f"Batch replay worker failed: {proc.stderr[-800:]}")
    data = json.loads(proc.stdout)
    if data["files_scanned"] == 0 or data["total_segments"] == 0:
        if log_dirs:
            return GateResult("batch_power_logs", "FAIL", ms, "No Power.log match segments found in explicit --power-logs-dir")
        return GateResult("batch_power_logs", "SKIP", ms, "No local Power.log files discovered (clean checkout)")

    checks = {
        "zero_parse_errors": data["parse_errors"] == 0,
        "continuous_cross_match_reset_ok": data["continuous_reset_ok"] is True,
        "zero_model_all_segments": data["zero_model_all"] is True,
        "completed_outcomes_resolved": data["completed_games"] == data["resolved_outcomes"],
        "checkpoints_all_passed": data["checkpoint_runs"] == data["checkpoint_passed"],
        "peak_memory_under_256mib": data["peak_memory_mib"] < 256.0,
    }
    failed = [k for k, v in checks.items() if not v]
    return GateResult(
        name="batch_power_logs",
        status="PASS" if not failed else "FAIL",
        duration_ms=ms,
        summary=(
            f"{data['files_scanned']} files / {data['total_segments']} games / {data['total_lines']} lines: "
            f"{data['parse_errors']} parse errors, {data['resolved_outcomes']}/{data['completed_games']} finished outcomes resolved, "
            f"{data['throughput_lines_per_sec']:.0f} lines/s, peak {data['peak_memory_mib']} MiB"
            + ("" if not failed else f" (failed: {', '.join(failed)})")
        ),
        details={"checks": checks, "metrics": data},
    )


def gate_test_suites(python: Path, full: bool) -> GateResult:
    t0 = time.perf_counter()
    env = {"PYTHONPATH": "backend"}
    rt = _run_cmd([str(python), "-m", "pytest", "backend/tests/test_runtime_paths.py", "-q"], env=env, timeout=60)
    if full:
        be = _run_cmd([str(python), "-m", "pytest", "backend/tests", "backend/hs_benchmark/tests", "-q"], env=env, timeout=300)
    else:
        be = _run_cmd([
            str(python), "-m", "pytest",
            "backend/tests/test_tracker_parity_v2.py",
            "backend/tests/test_tracker_acceptance_runner.py",
            "backend/tests/test_board_returns.py",
            "backend/tests/test_early_deck_plays.py",
            "backend/tests/test_match_history.py",
            "backend/tests/test_knowledge.py",
            "-q",
        ], env=env, timeout=120)
    npm = "npm.cmd" if sys.platform == "win32" else "npm"
    fe_test = _run_cmd([npm, "run", "test"], cwd=ROOT / "frontend", timeout=120)
    fe_build = _run_cmd([npm, "run", "build"], cwd=ROOT / "frontend", timeout=120) if full else None
    ms = round((time.perf_counter() - t0) * 1000, 1)
    ok = (
        rt.returncode == 0 and be.returncode == 0 and fe_test.returncode == 0
        and (fe_build is None or fe_build.returncode == 0)
    )
    be_tail = (be.stdout.strip().splitlines() or [""])[-1]
    fe_tail = next((ln.strip() for ln in reversed(fe_test.stdout.splitlines()) if "Tests" in ln), "")
    details: dict[str, Any] = {
        "mode": "full" if full else "quick",
        "runtime_paths_rc": rt.returncode,
        "backend_rc": be.returncode,
        "frontend_test_rc": fe_test.returncode,
        "frontend_build_rc": fe_build.returncode if fe_build else None,
    }
    if not ok:
        details["tails"] = {
            "runtime_paths": (rt.stdout + "\n" + rt.stderr)[-1200:],
            "backend": (be.stdout + "\n" + be.stderr)[-1500:],
            "frontend_test": (fe_test.stdout + "\n" + fe_test.stderr)[-1500:],
            "frontend_build": ((fe_build.stdout + "\n" + fe_build.stderr)[-1200:] if fe_build else ""),
        }
    return GateResult(
        name="unit_and_build",
        status="PASS" if ok else "FAIL",
        duration_ms=ms,
        summary=f"backend: {be_tail} | frontend: {fe_tail}" + (" | build: ok" if (fe_build and fe_build.returncode == 0) else ""),
        details=details,
    )


def gate_compare_ref(python: Path, compare_ref: str, power_log: Path | None) -> GateResult:
    t0 = time.perf_counter()
    wt_dir = ROOT / ".agent_tmp" / f"accept-compare-{uuid.uuid4().hex[:8]}"
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    add = _run_cmd(["git", "worktree", "add", "--detach", str(wt_dir), compare_ref])
    if add.returncode != 0:
        return GateResult("compare_ref", "FAIL", round((time.perf_counter() - t0) * 1000, 1), f"git worktree add failed for {compare_ref}: {add.stderr.strip()}")
    try:
        before_core = _run_worker(python, wt_dir / "backend", "core", None, None)
        after_core = _run_worker(python, ROOT / "backend", "core", None, None)
        before_real = _run_worker(python, wt_dir / "backend", "real", PROD_DB if PROD_DB.is_file() else None, power_log if (power_log and power_log.is_file()) else None)
        after_real = _run_worker(python, ROOT / "backend", "real", PROD_DB if PROD_DB.is_file() else None, power_log if (power_log and power_log.is_file()) else None)
    finally:
        _run_cmd(["git", "worktree", "remove", "--force", str(wt_dir)])
        _safe_cleanup(wt_dir)

    b_checks = _evaluate_core_checks(before_core)
    a_checks = _evaluate_core_checks(after_core)
    regressions = [k for k in b_checks if b_checks[k] and not a_checks[k]]
    improvements = [k for k in b_checks if not b_checks[k] and a_checks[k]]

    if "real_db" in before_real and "real_db" in after_real:
        if after_real["real_db"]["fireball_filtered_non_collectible"] > before_real["real_db"]["fireball_filtered_non_collectible"]:
            regressions.append("real_db_fireball_noise_increased")
    if "real_log_seg1" in before_real and "real_log_seg1" in after_real:
        b1, a1 = before_real["real_log_seg1"], after_real["real_log_seg1"]
        if not b1["parse_error"] and a1["parse_error"]:
            regressions.append("real_log_seg1_parse_error")
        if a1["orig_deck_me"] < b1["orig_deck_me"]:
            regressions.append("real_log_seg1_orig_deck_me_dropped")
        if b1["replay_ms"] > 0 and a1["replay_ms"] > max(b1["replay_ms"] * 3.0, b1["replay_ms"] + 500.0):
            regressions.append(f"real_log_seg1_slowdown ({b1['replay_ms']}ms -> {a1['replay_ms']}ms)")
    if "real_log_seg2" in before_real and "real_log_seg2" in after_real:
        b2, a2 = before_real["real_log_seg2"], after_real["real_log_seg2"]
        if not b2["parse_error"] and a2["parse_error"]:
            regressions.append("real_log_seg2_parse_error")
        if b2["outcome"] == "win" and a2["outcome"] != "win":
            regressions.append("real_log_seg2_outcome_regressed")

    ms = round((time.perf_counter() - t0) * 1000, 1)
    return GateResult(
        name="compare_ref",
        status="PASS" if not regressions else "FAIL",
        duration_ms=ms,
        summary=(
            f"vs {compare_ref}: +{len(improvements)} improved, 0 regressions"
            if not regressions else f"vs {compare_ref}: REGRESSIONS: {', '.join(regressions)}"
        ),
        details={
            "baseline_ref": compare_ref,
            "improvements": improvements,
            "regressions": regressions,
            "before": {"core": before_core, "real": before_real, "checks": b_checks},
            "after": {"core": after_core, "real": after_real, "checks": a_checks},
        },
    )


def _find_cached_electron_zip() -> tuple[Path | None, str | None]:
    pkg_json = ROOT / "frontend" / "node_modules" / "electron" / "package.json"
    if not pkg_json.is_file():
        return None, "frontend/node_modules/electron/package.json not found"
    version = json.loads(pkg_json.read_text(encoding="utf-8"))["version"]
    expected_name = f"electron-v{version}-win32-x64.zip"
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        return None, "LOCALAPPDATA is unset"
    cache_root = Path(local_app_data) / "electron" / "Cache"
    if not cache_root.is_dir():
        return None, f"Electron cache directory not found: {cache_root}"
    matches = sorted(cache_root.rglob(expected_name))
    if not matches:
        return None, f"{expected_name} not found in {cache_root}"
    return matches[0], None


def gate_isolated_desktop(
    python: Path,
    out_dir: Path,
    exe_arg: Path | None,
    *,
    strict_prereqs: bool = False,
    dist_freshly_built: bool = False,
    reuse_dist: bool = False,
) -> GateResult:
    t0 = time.perf_counter()
    if sys.platform != "win32":
        return GateResult("isolated_desktop_ui", "SKIP", 0.0, "Windows-only isolated desktop verification")

    iso_script = ROOT / "scripts" / "isolated_desktop.py"
    smoke_script = ROOT / "scripts" / "desktop_ui_smoke.py"
    probe = _run_cmd([str(python), "-B", str(iso_script), "--probe"], timeout=30)
    if probe.returncode == ISOLATION_UNAVAILABLE_RC:
        return GateResult(
            "isolated_desktop_ui", "SKIP", round((time.perf_counter() - t0) * 1000, 1),
            f"OS private desktop isolation unavailable (never falling back to user desktop): {probe.stderr.strip()}",
        )
    if probe.returncode != 0:
        return GateResult(
            "isolated_desktop_ui", "FAIL", round((time.perf_counter() - t0) * 1000, 1),
            f"isolated_desktop.py --probe crashed (rc={probe.returncode}): {probe.stderr.strip()}",
        )

    staging = ROOT / ".agent_tmp" / f"accept-desktop-{uuid.uuid4().hex[:8]}"
    staging.mkdir(parents=True, exist_ok=False)
    try:
        if exe_arg is not None:
            exe = exe_arg.resolve(strict=True)
        else:
            electron_zip, err = _find_cached_electron_zip()
            if electron_zip is None:
                return GateResult(
                    "isolated_desktop_ui",
                    "FAIL" if strict_prereqs else "SKIP",
                    round((time.perf_counter() - t0) * 1000, 1),
                    f"Cannot package portable Electron candidate: {err}",
                )
            dist_dir = ROOT / "frontend" / "dist"
            if not dist_freshly_built and not (reuse_dist and (dist_dir / "index.html").is_file()):
                build = _run_cmd(["npm.cmd", "run", "build"], cwd=ROOT / "frontend", timeout=120)
                if build.returncode != 0:
                    return GateResult(
                        "isolated_desktop_ui", "FAIL", round((time.perf_counter() - t0) * 1000, 1),
                        f"Frontend build failed: {(build.stdout + build.stderr)[-1200:]}",
                    )
            pkg_dir = staging / "pkg"
            pack = _run_cmd([
                str(python), "-B", "scripts/offline_zip.py",
                "--electron", str(electron_zip), "--dist", str(dist_dir), "--target", str(pkg_dir),
            ], timeout=180)
            if pack.returncode != 0:
                return GateResult("isolated_desktop_ui", "FAIL", round((time.perf_counter() - t0) * 1000, 1), f"offline_zip.py failed: {pack.stderr.strip()}")
            zip_files = list(pkg_dir.glob("HS-Copilot-*-win-x64.zip"))
            if not zip_files:
                return GateResult("isolated_desktop_ui", "FAIL", round((time.perf_counter() - t0) * 1000, 1), "Portable zip output not found")
            unpack_dir = staging / "unpack"
            with zipfile.ZipFile(zip_files[0]) as zf:
                zf.extractall(unpack_dir)
            exe = unpack_dir / "HS Copilot.exe"

        trial_dir = staging / "trial"
        run = _run_cmd(
            [str(python), "-B", str(iso_script), "--run", str(smoke_script), str(exe), str(trial_dir)],
            timeout=150,
        )
        ms = round((time.perf_counter() - t0) * 1000, 1)
        if run.returncode != 0:
            return GateResult(
                "isolated_desktop_ui", "FAIL", ms,
                f"Isolated desktop smoke failed (rc={run.returncode})",
                details={"stdout": run.stdout[-2000:], "stderr": run.stderr[-2000:]},
            )
        ui_out = out_dir / "desktop-ui"
        ui_out.mkdir(parents=True, exist_ok=True)
        metrics = json.loads((trial_dir / "metrics.json").read_text(encoding="utf-8"))
        for png in trial_dir.glob("*.png"):
            (ui_out / png.name).write_bytes(png.read_bytes())
        (ui_out / "metrics.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return GateResult(
            name="isolated_desktop_ui",
            status="PASS",
            duration_ms=ms,
            summary=(
                f"4-DPI (100%-175%) 420px & 680px (gridWidth={metrics['dual_rail_680']['gridWidth']}) + "
                f"borderless topmost & passthrough lock passed, "
                f"p50={metrics['api_state_p50_ms']}ms, p95={metrics['api_state_p95_ms']}ms, 0 leaks"
            ),
            details=metrics,
        )
    finally:
        _safe_cleanup(staging)


def _render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# hs-copilot 自动化验收报告",
        "",
        f"- **时间**：{report['timestamp']}",
        f"- **分支 / 提交**：`{report['git_branch']}` (`{report['git_head']}`)",
        f"- **总体结论**：{'✅ PASS' if report['passed'] else '❌ FAIL'}",
        f"- **生产卡库完好**：`{report['db_integrity']['unchanged']}` (size={report['db_integrity']['after']['size']}, sha256=`{report['db_integrity']['after']['sha256']}`)",
        "",
        "## 门禁汇总",
        "",
        "| Gate | Status | Time (ms) | Summary |",
        "|---|---|---:|---|",
    ]
    icon = {"PASS": "✅ PASS", "FAIL": "❌ FAIL", "SKIP": "⏭️ SKIP"}
    for gate in report["gates"]:
        lines.append(f"| `{gate['name']}` | {icon.get(gate['status'], gate['status'])} | {gate['duration_ms']:.1f} | {gate['summary']} |")
    cmp_gate = next((g for g in report["gates"] if g["name"] == "compare_ref" and "before" in g.get("details", {})), None)
    if cmp_gate:
        det = cmp_gate["details"]
        b_core, a_core = det["before"]["core"], det["after"]["core"]
        b_real, a_real = det["before"]["real"], det["after"]["real"]
        lines.extend([
            "",
            f"## 同场景 Before (`{det['baseline_ref']}`) vs After (`{report['git_head']}`)",
            "",
            f"- 提升项：`{len(det.get('improvements', []))}`，回退项：`{len(det.get('regressions', []))}`",
            "",
            "| 对比指标 | Before | After |",
            "|---|---|---|",
            f"| Turn-1 开局牌库保护 (`deck` vs `generated`) | `{b_core['deck_origin']['turn1_late_creator_origin']}` | `{a_core['deck_origin']['turn1_late_creator_origin']}` |",
            f"| 对手开局硬币识别 (post-SendChoices) | `{b_core['opponent_coin']['detected_after_send_choices']}` | `{a_core['opponent_coin']['detected_after_send_choices']}` |",
            f"| 中文/英文重连胜负恢复 | `{b_core['reconnect_zh']['outcome']}` / `{b_core['reconnect_en']['outcome']}` | `{a_core['reconnect_zh']['outcome']}` / `{a_core['reconnect_en']['outcome']}` |",
            f"| 具名奥秘引擎 | `{b_core['secrets_and_privacy'].get('available')}` | `{a_core['secrets_and_privacy'].get('available')}` |",
            f"| 75s 回合长考 60s 停滞状态 | `{b_core['mechanics_and_staleness']['status_60s_on_75s_turn']}` | `{a_core['mechanics_and_staleness']['status_60s_on_75s_turn']}` |",
            f"| 本地战绩模式/赛制筛选 | `{b_core['search_history_onboarding']['history'].get('supported')}` | `{a_core['search_history_onboarding']['history'].get('supported')}` |",
            f"| `log.config` 只读引导 | `{b_core['search_history_onboarding']['log_config'].get('supported')}` | `{a_core['search_history_onboarding']['log_config'].get('supported')}` |",
        ])
        if "real_log_seg1" in a_real:
            lines.append(f"| 真实日志段 1 `orig_deck_me` / 硬币 | `{b_real.get('real_log_seg1', {}).get('orig_deck_me')}` / `{b_real.get('real_log_seg1', {}).get('opponent_coin_detected')}` | `{a_real['real_log_seg1']['orig_deck_me']}` / `{a_real['real_log_seg1']['opponent_coin_detected']}` |")
        if "real_log_seg2" in a_real:
            lines.append(f"| 真实日志段 2 重连胜负 | `{b_real.get('real_log_seg2', {}).get('outcome')}` | `{a_real['real_log_seg2']['outcome']}` |")
        if "real_db" in a_real:
            lines.append(f"| 真实卡库查 `火球术` 非可收藏干扰 | `{b_real.get('real_db', {}).get('fireball_filtered_non_collectible')}` | `{a_real['real_db']['fireball_filtered_non_collectible']}` |")
    batch_gate = next((g for g in report["gates"] if g["name"] == "batch_power_logs" and "metrics" in g.get("details", {})), None)
    if batch_gate:
        bm = batch_gate["details"]["metrics"]
        lines.extend([
            "",
            f"## 批量真实 `Power.log` 回放汇总（{bm['files_scanned']} 文件 / {bm['total_segments']} 局 / {bm['total_lines']} 行）",
            "",
            "| 匿名段 | 行数 | 耗时 (ms) | 赛制 / 模式 | 职业对阵 | 回合 | 完局 / 胜负 | 原始套牌 | 错误 |",
            "|---|---:|---:|---|---|---:|---|---:|---|",
        ])
        for seg in bm.get("segments", []):
            matchup = f"{seg['own_class'] or '?'} vs {seg['opponent_class'] or '?'}"
            mode_str = f"{seg['format_type'] or '?'} / {seg['game_type'] or '?'}"
            fin_str = f"{'完局' if seg['game_over'] else '未完'} / `{seg['outcome']}`"
            lines.append(f"| `{seg['id']}` | {seg['lines']} | {seg['replay_ms']} | {mode_str} | {matchup} | {seg['turn_number'] or '—'} | {fin_str} | {seg['orig_deck_me']} | `{seg['parse_error']}` |")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Automated acceptance suite for hs-copilot constructed ladder deck tracker.")
    parser.add_argument("--quick-tests", action="store_true", help="Run fast parity pytest subset + frontend vitest.")
    parser.add_argument("--full", action="store_true", help="Run full pytest, frontend vitest + build, and Windows isolated desktop UI.")
    parser.add_argument("--desktop", action="store_true", help="Run Windows isolated-desktop live Electron UI verification.")
    parser.add_argument("--reuse-dist", action="store_true", help="Reuse existing frontend/dist when packaging --desktop without --full.")
    parser.add_argument("--exe", type=Path, default=None, help="Optional pre-unpacked HS Copilot.exe for --desktop.")
    parser.add_argument("--compare-ref", type=str, default=None, help="Optional git ref (e.g. preview/tracker-1229) for Before vs After comparison.")
    parser.add_argument("--power-log", type=Path, default=None, help="Optional read-only local Power.log (defaults to repo local recording if present).")
    parser.add_argument("--power-logs-dir", type=Path, action="append", default=[], help="Directory (repeatable) containing Power.log files for batch regression replay.")
    parser.add_argument("--batch-logs", action="store_true", help="Auto-discover local Power.log sessions (read-only) and run batch multi-game regression.")
    parser.add_argument("--out-dir", type=Path, default=None, help="Output directory for JSON/Markdown reports and screenshots.")
    args = parser.parse_args(argv)

    explicit_power_log = args.power_log is not None
    power_log = args.power_log if explicit_power_log else (DEFAULT_POWER_LOG if DEFAULT_POWER_LOG.is_file() else None)

    out_dir = (args.out_dir or (ROOT / ".local" / "artifacts" / f"acceptance-{datetime.now().strftime('%Y%m%d-%H%M%S')}")).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    python = _python_exe()

    db_before = _db_fingerprint(PROD_DB)
    branch = _run_cmd(["git", "branch", "--show-current"]).stdout.strip()
    head = _run_cmd(["git", "rev-parse", "--short", "HEAD"]).stdout.strip()

    gates: list[GateResult] = []

    def run_gate(name: str, fn) -> GateResult:
        t0 = time.perf_counter()
        try:
            res = fn()
        except Exception as exc:
            res = GateResult(name, "FAIL", round((time.perf_counter() - t0) * 1000, 1), f"Exception: {exc}")
        gates.append(res)
        return res

    run_gate("compliance_and_compile", lambda: gate_compliance_and_compile(python))
    run_gate("core_parity", lambda: gate_core_parity(python))
    run_gate("live_http_ws_service", lambda: gate_live_service(python))
    run_gate("real_local_assets", lambda: gate_real_local_assets(python, power_log, explicit_power_log=explicit_power_log))
    if args.power_logs_dir or args.batch_logs or args.full:
        run_gate(
            "batch_power_logs",
            lambda: gate_batch_power_logs(python, args.power_logs_dir, auto_discover=bool(args.batch_logs or args.full or not args.power_logs_dir)),
        )
    dist_fresh = False
    if args.full or args.quick_tests:
        res_tests = run_gate("unit_and_build", lambda: gate_test_suites(python, full=args.full))
        dist_fresh = bool(args.full and res_tests.status == "PASS")
    if args.compare_ref:
        run_gate("compare_ref", lambda: gate_compare_ref(python, args.compare_ref, power_log))
    if args.desktop or args.full:
        run_gate(
            "isolated_desktop_ui",
            lambda: gate_isolated_desktop(
                python, out_dir, args.exe,
                strict_prereqs=args.desktop,
                dist_freshly_built=dist_fresh,
                reuse_dist=args.reuse_dist,
            ),
        )

    db_after = _db_fingerprint(PROD_DB)
    db_unchanged = db_before == db_after
    gates.append(GateResult(
        name="production_db_integrity",
        status="PASS" if db_unchanged else "FAIL",
        duration_ms=0.0,
        summary="Production DB unchanged (main + WAL/SHM)" if db_unchanged else "CRITICAL: Production DB or WAL/SHM sidecar was modified!",
        details={"before": db_before, "after": db_after},
    ))

    passed = all(g.status in ("PASS", "SKIP") for g in gates)
    report = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "git_branch": branch,
        "git_head": head,
        "passed": passed,
        "db_integrity": {"unchanged": db_unchanged, "before": db_before, "after": db_after},
        "gates": [asdict(g) for g in gates],
    }

    json_path = out_dir / "acceptance_report.json"
    md_path = out_dir / "acceptance_report.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_text = _render_markdown(report)
    md_path.write_text(md_text, encoding="utf-8")

    print(md_text)
    print(f"JSON report: {json_path}")
    print(f"MD report:   {md_path}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
