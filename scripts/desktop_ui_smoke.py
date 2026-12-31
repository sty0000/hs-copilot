"""Live Electron UI smoke verification — MUST be launched exclusively via scripts/isolated_desktop.py."""
from __future__ import annotations

import base64
import ctypes as c
from ctypes import wintypes as w
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time

import httpx
from hearthstone import deckstrings
from hearthstone.enums import FormatType
from websockets.sync.client import connect

_KERNEL32 = c.WinDLL("kernel32", use_last_error=True)
_QUERY_JOB = _KERNEL32.QueryInformationJobObject
_QUERY_JOB.restype = w.BOOL
_QUERY_JOB.argtypes = (w.HANDLE, c.c_int, w.LPVOID, w.DWORD, c.POINTER(w.DWORD))

_IPHLPAPI = c.WinDLL("iphlpapi", use_last_error=True)
_GET_TCP_TABLE = _IPHLPAPI.GetExtendedTcpTable
_GET_TCP_TABLE.restype = w.DWORD
_GET_TCP_TABLE.argtypes = (w.LPVOID, c.POINTER(w.DWORD), w.BOOL, w.ULONG, c.c_int, w.ULONG)

_LOOPBACK_ADDR = 0x0100007F  # 127.0.0.1 in network byte order (little-endian DWORD)
_ERROR_INSUFFICIENT_BUFFER = 122
_ERROR_MORE_DATA = 234


def _record(body: str, method: str = "DebugPrintPower") -> str:
    return f"D 01:02:03.0000000 GameState.{method}() - {body}\n"


def _entity(eid: int, cid: str, **tags) -> list[str]:
    return [
        _record(f"FULL_ENTITY - Creating ID={eid} CardID={cid}"),
        *(_record(f"    tag={k} value={v}") for k, v in tags.items()),
    ]


def _change(eid: int, key: str, val) -> str:
    return _record(f"TAG_CHANGE Entity={eid} tag={key} value={val}")


def _port_free(port: int = 8765) -> bool:
    with socket.socket() as s:
        s.settimeout(0.25)
        return s.connect_ex(("127.0.0.1", port)) != 0


def _job_pids(proc) -> set[int]:
    """Return all PIDs currently belonging to the isolated JobObject (grows buffer on ERROR_MORE_DATA)."""
    if not proc.job:
        return {proc.pid}
    size = 4096
    for _ in range(4):
        buf = (c.c_ubyte * size)()
        ret = w.DWORD()
        if _QUERY_JOB(proc.job, 3, c.byref(buf), size, c.byref(ret)):  # JobObjectBasicProcessIdList
            count = c.c_uint32.from_buffer(buf, 4).value
            ptr_size = c.sizeof(c.c_void_p)
            pids = set()
            for i in range(count):
                val = (c.c_uint64 if ptr_size == 8 else c.c_uint32).from_buffer(buf, 8 + i * ptr_size).value
                pids.add(int(val))
            return pids or {proc.pid}
        if c.get_last_error() == _ERROR_MORE_DATA:
            size *= 2
            continue
        break
    return {proc.pid}


def _owns_listener(proc, port: int) -> bool:
    """Confirm 127.0.0.1:<port> is actively listening and owned by a process inside our JobObject."""
    size = w.DWORD(4096)
    buf = None
    for _ in range(6):
        buf = (c.c_ubyte * max(size.value, 64))()
        rc = _GET_TCP_TABLE(c.byref(buf), c.byref(size), False, 2, 3, 0)  # AF_INET, TCP_TABLE_OWNER_PID_LISTENER
        if rc == 0:
            break
        if rc == _ERROR_INSUFFICIENT_BUFFER:
            size.value = max(size.value + 4096, size.value * 2)
            continue
        return False
    else:
        return False
    num = c.c_uint32.from_buffer(buf, 0).value
    job_pids = _job_pids(proc)
    target_port = socket.htons(port)
    for i in range(num):
        off = 4 + i * 24  # MIB_TCPROW_OWNER_PID: state, localAddr, localPort, remoteAddr, remotePort, owningPid
        state = c.c_uint32.from_buffer(buf, off).value
        local_addr = c.c_uint32.from_buffer(buf, off + 4).value
        local_port = c.c_uint32.from_buffer(buf, off + 8).value & 0xFFFF
        pid = c.c_uint32.from_buffer(buf, off + 20).value
        if state == 2 and local_addr == _LOOPBACK_ADDR and local_port == target_port and pid in job_pids:
            return True
    return False


def _wait(label: str, check, seconds: float = 25):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            result = check()
            if result:
                return result
        except (httpx.HTTPError, OSError, ValueError, IndexError):
            pass
        time.sleep(0.05)
    raise TimeoutError(label)


class _CDPPage:
    def __init__(self, url: str, workspace: Path):
        self.ws = connect(url, proxy=None, open_timeout=5, close_timeout=1, max_size=8 * 1024 * 1024)
        self.workspace = workspace
        self.seq = 0

    def call(self, method: str, **kwargs):
        self.seq += 1
        self.ws.send(json.dumps({"method": method, "params": kwargs, "id": self.seq}))
        while True:
            data = json.loads(self.ws.recv(10))
            if data.get("id") == self.seq:
                assert "result" in data, (method, data)
                return data["result"]

    def js(self, expr: str):
        body = self.call("Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True)
        assert "exceptionDetails" not in body, (expr, body.get("exceptionDetails"))
        return body["result"].get("value")

    def capture(self, name: str) -> None:
        assert not self.js("document.body.innerText.includes('PRIVATE')")
        image = self.call("Page.captureScreenshot", format="png", fromSurface=True)
        (self.workspace / f"{name}.png").write_bytes(base64.b64decode(image["data"]))


def _seed_synthetic_catalog(db_path: Path) -> None:
    """Seed a complete synthetic catalog covering every dbfId in _deck_code() when production DB is absent."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
    from app.knowledge.engine import KnowledgeStore

    store = KnowledgeStore(db_path)
    try:
        store.import_cards([
            {"id": "CORE_CS2_029", "dbfId": 69502, "name": "火球术", "text": "造成6点伤害。", "cardClass": "MAGE", "cost": 4, "set": "CORE", "type": "SPELL", "collectible": True},
            {"id": "CS2_029", "dbfId": 315, "name": "火球术", "text": "造成6点伤害。", "cardClass": "MAGE", "cost": 4, "set": "LEGACY", "type": "SPELL", "collectible": True},
            {"id": "BG_CS2_029", "dbfId": 990001, "name": "火球术", "text": "酒馆战棋法术", "cardClass": "MAGE", "cost": 4, "set": "BATTLEGROUNDS", "type": "SPELL", "collectible": False},
            {"id": "CORE_CS2_023", "dbfId": 69500, "name": "奥术智慧", "text": "抽两张牌。", "cardClass": "MAGE", "cost": 3, "set": "CORE", "type": "SPELL", "collectible": True},
            {"id": "CORE_CS2_024", "dbfId": 69508, "name": "寒冰箭", "text": "造成3点伤害并冻结。", "cardClass": "MAGE", "cost": 2, "set": "CORE", "type": "SPELL", "collectible": True},
            {"id": "CORE_CS2_032", "dbfId": 69554, "name": "烈焰风暴", "text": "对所有敌方随从造成5点伤害。", "cardClass": "MAGE", "cost": 7, "set": "CORE", "type": "SPELL", "collectible": True},
            {"id": "CORE_CS2_022", "dbfId": 69556, "name": "变形术", "text": "使一个随从变形成为1/1的绵羊。", "cardClass": "MAGE", "cost": 4, "set": "CORE", "type": "SPELL", "collectible": True},
            {"id": "CORE_EX1_287", "dbfId": 69607, "name": "法术反制", "text": "奥秘：当你的对手施放一个法术时，反制该法术。", "cardClass": "MAGE", "cost": 3, "set": "CORE", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
            {"id": "CORE_EX1_289", "dbfId": 69548, "name": "寒冰护体", "text": "奥秘：当你的英雄受到攻击时，获得8点护甲值。", "cardClass": "MAGE", "cost": 3, "set": "CORE", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
            {"id": "CORE_LOOT_101", "dbfId": 69644, "name": "爆炸符文", "text": "奥秘：在你的对手使用一张随从牌后，对该随从造成6点伤害。", "cardClass": "MAGE", "cost": 3, "set": "CORE", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
            {"id": "CORE_BAR_812", "dbfId": 102200, "name": "绿洲盟军", "text": "奥秘：当一个友方随从受到攻击时，召唤一个3/6的水元素。", "cardClass": "MAGE", "cost": 3, "set": "CORE", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
            {"id": "JAIL_315", "dbfId": 118001, "name": "秘法误导", "text": "奥秘：当一个敌方随从攻击时，改为随机攻击其他目标。", "cardClass": "MAGE", "cost": 3, "set": "ESCAPEFROM_VIOLET_HOLD", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
            {"id": "END_024", "dbfId": 117001, "name": "无穷烈焰", "text": "奥秘：在你的回合结束时触发。", "cardClass": "MAGE", "cost": 3, "set": "TIME_TRAVEL", "type": "SPELL", "collectible": True, "mechanics": ["SECRET"]},
            {"id": "ETC_080", "dbfId": 90749, "name": "乐队经理精英牛头人酋长", "text": "战吼：从你的乐队中发现一张牌。", "cardClass": "NEUTRAL", "cost": 4, "set": "ETC", "type": "MINION", "collectible": True},
            {"id": "CORE_CS2_182", "dbfId": 69535, "name": "冰风雪人", "text": "", "cardClass": "NEUTRAL", "cost": 4, "set": "CORE", "type": "MINION", "collectible": True},
            {"id": "CORE_CS2_106", "dbfId": 69545, "name": "炽炎战斧", "text": "", "cardClass": "WARRIOR", "cost": 3, "set": "CORE", "type": "WEAPON", "collectible": True},
            {"id": "CORE_EX1_012", "dbfId": 69553, "name": "血法师萨尔诺斯", "text": "法术伤害+1，亡语：抽一张牌。", "cardClass": "NEUTRAL", "cost": 2, "set": "CORE", "type": "MINION", "collectible": True},
        ])
    finally:
        store.connection.close()


def _deck_code() -> str:
    d = deckstrings.Deck()
    d.format = FormatType.FT_STANDARD
    d.heroes = [637]
    d.cards = [(69502, 2), (69607, 2), (69548, 2), (90749, 1), (69535, 2),
               (69545, 2), (69553, 2), (69644, 2), (102200, 2), (118001, 2),
               (117001, 2), (315, 2), (69500, 2), (69508, 2), (69554, 2), (69556, 1)]
    d.sideboards = [(69502, 1, 90749), (69607, 1, 90749)]
    return d.as_deckstring


def _power_scenario() -> str:
    return "".join([
        _record("CREATE_GAME"),
        _record("FormatType=FT_STANDARD", "DebugPrintGame"),
        _record("GameType=GT_RANKED", "DebugPrintGame"),
        _record("GameEntity EntityID=1"),
        _record("    tag=TURN value=1"),
        _record("Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=11]"),
        _record("    tag=FIRST_PLAYER value=1"),
        _record("    tag=MULLIGAN_STATE value=INPUT"),
        _record("    tag=TIMEOUT value=75"),
        _record("    tag=CORPSES value=5"),
        _record("Player EntityID=3 PlayerID=2 GameAccountId=[hi=2 lo=22]"),
        _record("    tag=MULLIGAN_STATE value=INPUT"),
        *_entity(70, "HERO_11", CONTROLLER=1, ZONE="PLAY", CARDTYPE="HERO", CLASS="DEATHKNIGHT", HEALTH=30),
        *_entity(71, "HERO_08", CONTROLLER=2, ZONE="PLAY", CARDTYPE="HERO", CLASS="MAGE", HEALTH=30),
        _change(2, "HERO_ENTITY", 70),
        _change(3, "HERO_ENTITY", 71),
        *[ln for eid in range(4, 34) for ln in _entity(eid, "", CONTROLLER=1, ZONE="DECK")],
        *[ln for eid in range(34, 64) for ln in _entity(eid, "", CONTROLLER=2, ZONE="DECK")],
        *[_change(eid, "ZONE", "HAND") for eid in (4, 5, 6)],
        _record("id=1 Player=2 TaskList=1 ChoiceType=MULLIGAN CountMin=0 CountMax=3", "DebugPrintEntityChoices"),
        _record("Entities[0]=[entityName=Card id=4 zone=HAND]", "DebugPrintEntityChoices"),
        _record("Entities[1]=[entityName=Card id=5 zone=HAND]", "DebugPrintEntityChoices"),
        _record("Entities[2]=[entityName=Card id=6 zone=HAND]", "DebugPrintEntityChoices"),
        _record("id=1 ChoiceType=MULLIGAN", "SendChoices"),
        *[_change(eid, "ZONE", "HAND") for eid in (34, 35, 36, 37)],
        *_entity(68, "", CONTROLLER=2, ZONE="HAND"),
        _change(2, "MULLIGAN_STATE", "DONE"),
        _change(3, "MULLIGAN_STATE", "DONE"),
        _change(1, "TURN", 5),
        _change(2, "CURRENT_PLAYER", 1),
        _record("SHOW_ENTITY - Updating Entity=4 CardID=CORE_CS2_029"),
        _record("    tag=ZONE value=HAND"),
        _record("    tag=CONTROLLER value=1"),
        _record("    tag=CARDTYPE value=SPELL"),
        _record("    tag=SPELL_SCHOOL value=2"),
        _record("id=1", "DebugPrintOptions"),
        _record("option 1 type=POWER mainEntity=4", "DebugPrintOptions"),
        *_entity(80, "CORE_CS2_182", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", ATK=4, HEALTH=5, EXHAUSTED=0),
        *_entity(81, "CORE_CS2_106", CONTROLLER=1, ZONE="PLAY", CARDTYPE="WEAPON", ATK=3, DURABILITY=2),
        *_entity(82, "CORE_EX1_012", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", ATK=1, HEALTH=1),
        _record("BLOCK_START BlockType=DEATHS Entity=1 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        _change(82, "ZONE", "GRAVEYARD"),
        _record("BLOCK_END"),
        _record("SHOW_ENTITY - Updating Entity=5 CardID=CORE_EX1_012"),
        _record("    tag=ZONE value=HAND"),
        _record("    tag=CONTROLLER value=1"),
        _change(5, "ZONE", "DECK"),
        *_entity(90, "PRIVATE_SECRET_ONE", CONTROLLER=2, ZONE="SECRET", SECRET=1),
        *_entity(91, "PRIVATE_SECRET_TWO", CONTROLLER=2, ZONE="SECRET", SECRET=1),
        _record("BLOCK_START BlockType=PLAY Entity=4 EffectCardId= EffectIndex=-1 Target=0 SubOption=-1"),
        _change(4, "ZONE", "GRAVEYARD"),
        _record("BLOCK_END"),
        _record("BLOCK_START BlockType=ATTACK Entity=80 EffectCardId= EffectIndex=-1 Target=71 SubOption=-1"),
        _record("BLOCK_END"),
    ])


def main() -> None:
    if not __debug__ or not getattr(subprocess.Popen, "__qualname__", "").endswith(".IsolatedLaunch"):
        raise SystemExit("desktop_ui_smoke.py must be executed via scripts/isolated_desktop.py only")
    exe = Path(sys.argv[1]).resolve(strict=True)
    workspace = Path(sys.argv[2]).resolve()
    workspace.mkdir(parents=True, exist_ok=False)
    profile = workspace / "profile"
    data_dir = profile / "data"
    data_dir.mkdir(parents=True)

    repo_db = Path(__file__).resolve().parents[1] / "backend" / "data" / "hs-copilot.db"
    if repo_db.is_file():
        shutil.copy2(repo_db, data_dir / "hs-copilot.db")
    else:
        _seed_synthetic_catalog(data_dir / "hs-copilot.db")

    logs = workspace / "Logs"
    session = logs / "Hearthstone_2026_12_31_22_00_00"
    session.mkdir(parents=True)

    assert _port_free(8765), "Port 8765 must be free before isolated desktop smoke"
    env = {
        **os.environ,
        "APPDATA": str(workspace / "roaming"),
        "LOCALAPPDATA": str(workspace / "local"),
        "HS_LOGS_DIR": str(logs),
        "HS_COPILOT_DATA_DIR": str(data_dir),
        "HS_COPILOT_LOG_DIR": str(profile / "logs"),
        "PYTHONNOUSERSITE": "1",
        "NO_PROXY": "127.0.0.1,localhost",
        "HTTP_PROXY": "http://127.0.0.1:1",
        "HTTPS_PROXY": "http://127.0.0.1:1",
    }
    for key in ("PYTHONHOME", "PYTHONPATH", "HS_DEV", "ELECTRON_RUN_AS_NODE", "HS_COPILOT_TRACKER_SESSION", "PYTHONOPTIMIZE"):
        env.pop(key, None)

    proc = subprocess.Popen(
        [
            str(exe), "--tracker-only", "--disable-gpu", "--disable-background-networking",
            "--disable-sync", "--proxy-server=127.0.0.1:1",
            "--proxy-bypass-list=localhost;127.0.0.1", "--remote-debugging-address=127.0.0.1",
            "--remote-debugging-port=0", f"--user-data-dir={profile}",
            "--force-device-scale-factor=1",
        ],
        env=env,
        cwd=exe.parent,
    )

    dashboard = overlay = None
    graceful_close_requested = False
    try:
        with httpx.Client(trust_env=False, timeout=5) as http:
            _wait("job owns port 8765", lambda: _owns_listener(proc, 8765), 35)
            backend = "http://127.0.0.1:8765"

            def req(path: str, body=None):
                assert _owns_listener(proc, 8765)
                return http.get(backend + path) if body is None else http.post(backend + path, json=body)

            mode = req("/api/tracker/mode").raise_for_status().json()
            assert mode["tracker_only"] is True and mode["mode_epoch"] == 0
            diag = req("/api/diagnostics").raise_for_status().json()
            assert diag["log_config"]["status"] == "override"
            assert req("/api/analyze", {"mode": 0}).status_code in (403, 409)

            def find_page(route: str):
                lines = (profile / "DevToolsActivePort").read_text(encoding="utf-8").splitlines()
                if not lines:
                    return None
                port = int(lines[0])
                if not _owns_listener(proc, port):
                    return None
                expected = (exe.parent / "resources/app/dist/index.html").as_uri() + "#/" + route
                for target in http.get(f"http://127.0.0.1:{port}/json/list").json():
                    if target["type"] == "page" and target["url"] == expected:
                        return _CDPPage(target["webSocketDebuggerUrl"], workspace)
                return None

            dashboard = _wait("dashboard page", lambda: find_page("dashboard"), 25)
            _wait("dashboard pure switch", lambda: dashboard.js("document.querySelector('.dashboard .tracker-switch input')?.checked===true"), 20)
            dashboard.js("window.hsCopilot.toggleOverlay()")
            overlay = _wait("overlay page", lambda: find_page("overlay"), 25)
            _wait("overlay pure switch", lambda: overlay.js("document.querySelector('.overlay .tracker-switch input')?.checked===true"), 20)

            code = _deck_code()
            (session / "Decks.log").write_text(
                f"D 01:01:00.0000000 Finding Game With Deck:\n"
                f"D 01:01:00.0000001 ### Automated Acceptance\n"
                f"D 01:01:00.0000002 # Deck ID: 2026\n"
                f"D 01:01:00.0000003 {code}\n",
                encoding="utf-8",
            )
            (session / "Power.log").write_text(_power_scenario(), encoding="utf-8")
            req("/api/logs/poll", {}).raise_for_status()

            # Warm up 1 request before timing p50/p95
            warm = req("/api/state").raise_for_status()
            assert "PRIVATE" not in warm.text
            latencies_ms: list[float] = []
            state = None
            for _ in range(10):
                t0 = time.perf_counter()
                resp = req("/api/state").raise_for_status()
                latencies_ms.append((time.perf_counter() - t0) * 1000)
                assert "PRIVATE" not in resp.text
                state = resp.json()
            latencies_ms.sort()
            lt = state["live_tracker"]
            assert state["tracker_only"] is True and state["analysis_request_id"] is None
            assert lt["format_type"] == "standard" and lt["game_type"] == "ranked"
            assert lt["own_class"] == "DEATHKNIGHT" and lt["opponent_class"] == "MAGE"
            assert len(lt["secret_slots"]) == 2
            elim_count = len(lt["secret_slots"][0]["eliminated_cards"])
            assert elim_count >= 2
            assert any(c["card_id"] == "CORE_LOOT_101" for c in lt["secret_slots"][0]["named_candidates"])
            assert any(c["card_id"] == "CORE_EX1_287" for c in lt["secret_slots"][0]["eliminated_cards"])
            assert any(s.get("source") == "coin" for s in lt["held_cards"])
            assert len(lt.get("sideboard") or []) >= 2

            _wait(
                "overlay live render",
                lambda: overlay.js("""(() => {
                    const t = document.body.innerText;
                    return t.includes('爆炸符文') && t.includes('尸体 5') && t.includes('标准 · 法师') && t.includes('硬币');
                })()"""),
                15,
            )

            overlay.call("Emulation.setDeviceMetricsOverride", width=420, height=720, deviceScaleFactor=1, mobile=False)
            _wait("viewport 420", lambda: overlay.js("[innerWidth,innerHeight]") == [420, 720])
            time.sleep(0.2)
            single = overlay.js(f"""(() => {{
                const root = document.querySelector('main.overlay');
                const t = document.body.innerText;
                return {{
                    overflow: root.scrollWidth > root.clientWidth + 1,
                    hasNamedSecret: t.includes('爆炸符文') && t.includes('绿洲盟军'),
                    hasEliminatedSummary: t.includes('已排除 {elim_count} 种'),
                    multiSecretAligned: !t.includes('奥秘候选 1 · 施法必触发'),
                    hasMechanicBar: t.includes('尸体 5') && t.includes('法术 1'),
                    hasWeapon: t.includes('武器 3/2'),
                    hasCoin: t.includes('硬币'),
                    hasResurrect: t.includes('可复活随从池'),
                    hasShuffle: t.includes('洗入牌库'),
                    hasSideboard: t.includes('备牌'),
                    noPrivateLeak: !t.includes('PRIVATE'),
                }};
            }})()""")
            overlay.capture("overlay-single-420")
            assert not single["overflow"] and all(v for k, v in single.items() if k != "overflow"), single

            assert overlay.js("""(() => {
                const btn = document.querySelector('button[aria-label="切换双侧并排悬浮窗"]');
                if (!btn) return false;
                btn.click();
                return true;
            })()"""), "Dual-rail toggle missing"
            _wait("dual-rail-grid", lambda: overlay.js("!!document.querySelector('.dual-rail-grid')"), 10)
            overlay.call("Emulation.setDeviceMetricsOverride", width=680, height=720, deviceScaleFactor=1, mobile=False)
            _wait("viewport 680", lambda: overlay.js("[innerWidth,innerHeight]") == [680, 720])
            time.sleep(0.2)
            dual = overlay.js("""(() => {
                const root = document.querySelector('main.overlay');
                const grid = document.querySelector('.dual-rail-grid');
                const own = document.querySelector('.rail-own')?.getBoundingClientRect();
                const opp = document.querySelector('.rail-opponent')?.getBoundingClientRect();
                return {
                    overflow: root.scrollWidth > root.clientWidth + 1,
                    sideBySide: !!(own && opp && opp.left >= own.right - 2),
                    gridWidth: Math.round(grid?.getBoundingClientRect().width || 0),
                    noPrivateLeak: !document.body.innerText.includes('PRIVATE'),
                };
            })()""")
            overlay.capture("overlay-dual-680")
            assert not dual["overflow"] and dual["sideBySide"] and dual["gridWidth"] > 620 and dual["noPrivateLeak"], dual

            dashboard.call("Emulation.setDeviceMetricsOverride", width=1280, height=820, deviceScaleFactor=1, mobile=False)
            _wait("dashboard viewport", lambda: dashboard.js("[innerWidth,innerHeight]") == [1280, 820])
            assert dashboard.js("""(() => {
                const input = document.querySelector('input[role="searchbox"]');
                if (!input) return false;
                const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
                setter.call(input, '火球术');
                input.dispatchEvent(new Event('input', { bubbles: true }));
                return true;
            })()"""), "Dashboard searchbox missing"
            _wait("card search hits", lambda: dashboard.js("document.querySelectorAll('.card-search .list-row').length > 0"), 10)
            time.sleep(0.15)
            dash = dashboard.js("""(() => {
                const t = document.body.innerText;
                const listText = [...document.querySelectorAll('.card-search .list-row')].map(el => el.innerText).join(' ');
                return {
                    constructedFilterChecked: document.querySelector('.search-filters input[type="checkbox"]')?.checked === true,
                    fireballSearchRows: document.querySelectorAll('.card-search .list-row').length,
                    hasFireballText: listText.includes('火球术'),
                    noBgNoise: !listText.includes('酒馆战棋'),
                    noPrivateLeak: !t.includes('PRIVATE'),
                };
            })()""")
            dashboard.capture("dashboard-parity")
            assert (
                dash["constructedFilterChecked"] and dash["fireballSearchRows"] > 0
                and dash["hasFireballText"] and dash["noBgNoise"] and dash["noPrivateLeak"]
            ), dash

            metrics = {
                "catalog_total": diag["catalog"]["total"],
                "api_state_p50_ms": round(latencies_ms[len(latencies_ms) // 2], 2),
                "api_state_p95_ms": round(latencies_ms[int(len(latencies_ms) * 0.95)], 2),
                "single_rail_420": single,
                "dual_rail_680": dual,
                "dashboard": dash,
            }
            assert metrics["api_state_p95_ms"] < 250, metrics
            (workspace / "metrics.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps(metrics, ensure_ascii=False, indent=2), flush=True)
    finally:
        if dashboard:
            try:
                dashboard.js("setTimeout(()=>window.close(),25);true")
                graceful_close_requested = True
            except Exception:
                pass
        for tab in (overlay, dashboard):
            if tab:
                try:
                    tab.ws.close()
                except Exception:
                    pass
        if graceful_close_requested:
            try:
                proc.wait(8)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(5)
                finally:
                    proc.close()
        else:
            proc.terminate()
            try:
                proc.wait(5)
            finally:
                proc.close()
        _wait("port 8765 released", lambda: _port_free(8765), 10)


if __name__ == "__main__":
    main()
