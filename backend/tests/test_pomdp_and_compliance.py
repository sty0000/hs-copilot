"""Real file trees and real game transitions. Gate 3 ends at a local request recorder."""
from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import pytest

from app.game.engine import Action, Card, GameState, apply_action, legal_actions
from app.llm.router import LLMRequest
from app.sandbox.arena import CVaRAgent, GatedLLMAgent, StrategyAgent
from app.sandbox.match import run_match
from scripts import audit_client_compliance as audit


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    for folder in audit.SOURCES:
        (tmp_path / folder).mkdir(parents=True)
    for path in audit.REQUIREMENTS:
        (tmp_path / path).write_text("httpx>=0.27\n", encoding="utf-8")
    return tmp_path


def write(root: Path, path: str, source: str) -> None:
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(source, encoding="utf-8")


@pytest.mark.parametrize(("path", "source", "reason"), [
    ("backend/app/bad.py", "import pymem", "pymem"),
    ("backend/hs_benchmark/bad.py", "from pynput.mouse import Controller", "pynput"),
    ("backend/scripts/bad.py", "eval('x')", "eval"),
    ("backend/scripts/bad.py", "import builtins as b\nb.exec('x')", "exec"),
    ("backend/app/bad.py", "f = compile\nf('1', '', 'eval')", "compile"),
    ("backend/app/bad.py", "__import__('os')", "__import__"),
    ("backend/app/bad.py", "import builtins\nbuiltins.__dict__['eval']('1')", "builtins"),
    ("backend/app/bad.py", "from socket import SOCK_RAW as kind", "SOCK_RAW"),
    ("backend/app/bad.py", "import os as o\no.system('x')", "os.system"),
    ("backend/app/bad.py", "import importlib as lib\nlib.import_module('frida')", "frida"),
    ("backend/app/bad.py", "name = 'ReadProcessMemory'", "ReadProcessMemory"),
    ("backend/app/bad.py", "# SendInput", "SendInput"),
    ("backend/scripts/a/llama_manager.py", "import subprocess as sp", "subprocess"),
    ("backend/app/other/pipeline.py", "from subprocess import run", "subprocess"),
    ("backend/scripts/audit/fake.py", "import ctypes", "ctypes"),
    ("backend/app/other/secrets.py", 'ctypes.WinDLL("crypt32")', "WinDLL"),
    (audit.DPAPI, 'ctypes.WinDLL("user32")', "WinDLL"),
    (audit.DPAPI, 'import ctypes as c\nc.WinDLL("ntdll")', "WinDLL"),
    (audit.DPAPI, "from ctypes import WinDLL as load\nload(var)", "WinDLL"),
    (audit.DPAPI, 'var = "crypt32"\nctypes.WinDLL(var)', "WinDLL"),
    (audit.DPAPI, 'ctypes.CDLL("kernel32")', "CDLL"),
    (audit.DPAPI, 'ctypes.OleDLL("crypt32")', "OleDLL"),
    (audit.DPAPI, 'lib = ctypes.WinDLL("kernel32")\nlib.Beep(1, 2)', "Beep"),
    (audit.DPAPI, 'self.lib = ctypes.WinDLL("kernel32")\nself.lib.Sleep(0)', "DLL handle"),
    (audit.DPAPI, 'lib = ctypes.WinDLL("crypt32")\nexports = [lib]', "DLL handle"),
    (audit.DPAPI, 'lib = ctypes.WinDLL("kernel32")\nlib["Beep"](1, 2)', "DLL handle"),
    (audit.DPAPI, 'ctypes.wintypes.ctypes.CDLL("x")', "ctypes"),
    (audit.DPAPI, 'ctypes.WinDLL("crypt32").LocalFree(p)', "LocalFree"),
    (audit.DPAPI, 'lib = ctypes.WinDLL("crypt32")\ngetattr(lib, symbol)(p)', "DLL export"),
    (audit.WATCHER, 'open(p, "w")', "read-only"),
    (audit.WATCHER, 'Path(p).open("ab")', "read-only"),
    (audit.WATCHER, 'p.open(mode="x")', "read-only"),
    (audit.WATCHER, 'from pathlib import Path\nPath.open(p, "r+")', "read-only"),
    (audit.WATCHER, 'open(p, mode=mode)', "read-only"),
    ("backend/app/bad.py", "def broken(", "syntax error"),
    ("backend/requirements.txt", "PyAutoGUI[all]>=1", "pyautogui"),
    ("backend/requirements-dev.txt", "git+https://example.invalid/repo#egg=fireplace", "fireplace"),
    ("backend/requirements-dev.txt", "pyrosetta==1", "pyrosetta"),
])
def test_audit_rejects_real_files(repo, path, source, reason, capsys):
    write(repo, path, source)
    assert audit.main(["--root", str(repo)]) == 1
    output = capsys.readouterr().out
    assert f"{path}:" in output and reason in output


def test_audit_exact_exceptions_and_read_only_modes(repo):
    write(repo, audit.AUDITOR, "import pymem")  # Only this exact file is exempt.
    write(repo, audit.DPAPI, '''
import ctypes as c
crypto = c.WinDLL("crypt32", use_last_error=True)
protect = crypto.CryptProtectData
protect(blob)
crypto.CryptUnprotectData(blob)
c.WinDLL("kernel32").LocalFree(blob)
''')
    for path in audit.PROCESS_FILES:
        write(repo, path, "from subprocess import Popen")
    write(repo, audit.WATCHER, '''
import re
from pathlib import Path
re.compile("mode")
open(p)
Path(p).open("rb")
p.open(mode="rt")
''')
    assert audit.audit(repo) == (4, [])
    write(repo, "backend/app/audit_client_compliance.py", "import pymem")
    assert audit.main(["--root", str(repo)]) == 1


def test_current_repository_passes_audit():
    assert audit.main([]) == 0


TOP = "CANARY_TOPDECK_X91"
OPP = "CANARY_OPP_HAND_Y72"


def minion(name: str) -> Card:
    return Card(name, name, attack=2, health=3, cost=2, card_type="MINION")


def draw_spell() -> Card:
    return Card("draw", "公开抽牌", cost=1, effects={"draw"}, card_type="SPELL")


def world(reverse: bool) -> tuple[GameState, GameState]:
    # A strong zero-cost card would actually appear in planned lines if the deck leaked.
    hidden = [Card(TOP, TOP, attack=20, health=8, card_type="MINION"), minion("hidden-2")]
    if reverse:
        hidden.reverse()
    bolt = Card("bolt", "公开直伤", cost=1, damage=2, effects={"direct_damage"}, card_type="SPELL")
    actor = GameState(
        mana=3, hand=[draw_spell(), bolt], board=[minion("visible")],
        deck=[minion("opening"), *hidden],  # Identical mandatory draw before the decision.
    )
    opponent = GameState(
        mana=3, hand=[minion("alt-hand" if reverse else OPP)], board=[minion("wall")],
        deck=[minion(f"{reverse}-slot-{i}") for i in range(4)],
    )
    return actor, opponent


def canonical(value) -> bytes:
    return json.dumps(value, default=sorted, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def observe(reverse: bool, seat: int = 0) -> tuple[GameState, list[Action], list[Action]]:
    observations = []

    def choose(state: GameState, legal: list[Action]) -> int:
        agents = [StrategyAgent(name) for name in ("节奏", "快攻", "控场")] + [CVaRAgent()]
        indices = [agent.select_action(state, legal).action_index for agent in agents]
        observations.append((state, legal, [legal[i] for i in indices]))
        return indices[-1]

    def end_turn(state, legal):
        return next(i for i, action in enumerate(legal) if action.kind == "pass")

    actor, opponent = world(reverse)
    players = [(actor, choose), (opponent, end_turn)]
    (a, pa), (b, pb) = players[seat], players[1 - seat]
    run_match(a, b, max_turns=1, policy_a=pa, policy_b=pb, mini_hs=True, max_actions_per_turn=1)
    (observation,) = observations
    return observation


@pytest.mark.parametrize("seat", [0, 1])
def test_twin_worlds_have_identical_policy_inputs_and_decisions(seat):
    a, legal_a, chosen_a = observe(False, seat)
    b, legal_b, chosen_b = observe(True, seat)
    assert a.deck == b.deck == []
    assert (a.deck_size, a.opponent_deck_size) == (2, 4 - seat)
    assert [c.card_id for c in a.hand] == ["draw", "bolt", "opening"]
    assert canonical(asdict(a)) == canonical(asdict(b))
    assert canonical([asdict(x) for x in legal_a]) == canonical([asdict(x) for x in legal_b])
    assert len(chosen_a) == 4 and chosen_a == chosen_b


class PromptRecorder:
    def __init__(self):
        self.prompts: list[str] = []

    async def complete(self, request: LLMRequest, endpoint: str) -> dict[str, str]:
        assert endpoint == "offline" and isinstance(request, LLMRequest)
        self.prompts.append(request.prompt)
        return {"text": '{"chosen_line_id":0,"reason":"offline"}'}


def gate3_prompt(state: GameState) -> str:
    recorder = PromptRecorder()
    agent = GatedLLMAgent(recorder, "offline", max_api_calls=1)
    decision = agent.select_action(state, legal_actions(state))
    assert decision.gate == "gate3"
    (prompt,) = recorder.prompts
    assert "solver_anchors" in prompt
    return prompt


def test_canaries_absent_from_policy_and_real_gate3_rendering():
    observed, legal, _ = observe(False)
    prompt = gate3_prompt(observed)
    assert "公开直伤" in prompt
    assert prompt == gate3_prompt(observe(True)[0])
    payload = canonical([asdict(observed), [asdict(a) for a in legal]])
    for marker in (TOP, OPP):
        assert marker.encode() not in payload and marker not in prompt

    # Positive control, offline only. An unredacted planner really would play the canary.
    exposed = observed.copy()
    exposed.deck = world(False)[0].deck[1:]
    assert TOP in gate3_prompt(exposed)


def test_draw_is_private_until_resolved_and_policy_cannot_mutate_the_engine():
    views = []

    def choose(state, legal):
        views.append(state)
        assert state.deck == []
        if len(views) == 1:
            index = next(i for i, a in enumerate(legal) if a.card_id == "draw")
            preview = apply_action(state, legal[index])
            assert preview.deck_size == 1 and TOP.encode() not in canonical(asdict(preview))
            state.hand.clear()
            legal[index].card_id = "tampered"
            return index
        return next(i for i, a in enumerate(legal) if a.kind == "pass")

    actor, opponent = world(False)
    match = run_match(actor, opponent, max_turns=1, policy_a=choose, mini_hs=True)
    first, second = views
    assert first.deck == second.deck == []
    assert (first.deck_size, second.deck_size) == (2, 1)
    assert [c.card_id for c in second.hand] == ["bolt", "opening", TOP]
    assert match.trajectory[0]["action"]["card_id"] == "draw"
    assert len(actor.deck) == 3 and len(actor.hand) == 2


def test_legacy_match_keeps_each_ordered_deck_private():
    seen = []

    def choose(state, legal):
        assert state.deck == []
        seen.append((state.deck_size, state.opponent_deck_size, [c.name for c in state.hand]))
        return next((i for i, a in enumerate(legal) if a.card_id == "draw"), 0)

    a, b = [GameState(hand=[draw_spell()], deck=[minion(name)]) for name in ("A", "B")]
    run_match(a, b, max_turns=2, policy_a=choose, policy_b=choose)
    assert seen == [(1, 1, ["公开抽牌"]), (1, 0, ["公开抽牌"]), (0, 0, ["A"]), (0, 0, ["B"])]
