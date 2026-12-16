"""Real classic fixtures, engine search and frame-by-frame SFT acceptance."""
import hashlib
import json
import re
from collections import Counter
from dataclasses import replace

import pytest

from app.game.engine import Card, GameState, apply_action, legal_actions, solve_lethal, state_signature
from app.training import sft_generator as sft
from hs_benchmark.engine_adapter import game_state
from hs_benchmark.runner import load_cards, load_scenarios
from scripts import generate_sft_dataset as cli


@pytest.fixture(scope="module")
def small():
    return sft.build_dataset(50, 20261216)


def test_split_and_coverage(small):
    splits, gate = small
    assert [len(splits[k]) for k in ("train", "val")] == [45, 5]
    rows = splits["train"] + splits["val"]
    assert {row.family for row in rows} == set(sft.FAMILIES)
    assert {row.family for row in rows if row.trap} == set(sft.FAMILIES)
    # Stratification is independent per split. The five-row validation set has just one trap.
    for part in splits.values():
        for trap in (True, False):
            counts = Counter(row.family for row in part if row.trap == trap)
            sizes = [counts[family] for family in sft.FAMILIES]
            assert max(sizes) - min(sizes) <= 1
    assert sum(x.trap for x in splits["train"]) == 9 and sum(x.trap for x in splits["val"]) == 1
    assert len({r.prompt for r in rows}) == 50
    assert len(set(gate.held_out.values())) == 17
    assert gate.splits["train"].isdisjoint(gate.splits["val"])
    assert (gate.splits["train"] | gate.splits["val"]).isdisjoint(gate.held_out.values())
    assert not any(gate.audit().values())


def test_every_serialized_action_is_legal_and_traps_miss_by_one(small):
    splits, _ = small
    for row in splits["train"] + splits["val"]:
        messages = row.chatml()["messages"]
        assert [m["role"] for m in messages] == ["user", "assistant"]
        assert "仅输出 JSON" in messages[0]["content"]
        answer = json.loads(messages[1]["content"])
        assert set(answer) == {"actions"}
        state = row.state
        solved = solve_lethal(state)
        assert solved.feasible == (not row.trap)
        if row.trap:
            assert answer["actions"] == [] and solved.explored_nodes < 4000
            witness = solve_lethal(replace(state, opponent_health=state.opponent_health - 1))
            assert witness.feasible
            for action in witness.actions:
                assert action in legal_actions(state)
                state = apply_action(state, action)
            assert state.opponent_health == 1
            continue
        assert len(answer["actions"]) >= 2
        for item in answer["actions"]:
            assert set(item) <= {"kind", "card_id", "target"}
            assert item["kind"] in messages[0]["content"]
            action, = [a for a in legal_actions(state)
                       if (a.kind, a.card_id, a.target) == (item["kind"], item.get("card_id"), item.get("target"))]
            state = apply_action(state, action)
        assert state.opponent_health == 0 and state.hero_health > 0
        if row.family == "armor_weapon":
            assert "护甲" in row.prompt and "耐久" in row.prompt
            assert "hero_attack" in row.answer and state.opponent_armor == 0


def test_held_out_injection_fails_even_with_renamed_prompt_and_permuted_cards():
    cards = load_cards(fixture_cards=True)
    gate = sft.FingerprintGate(cards)
    for scenario in load_scenarios():
        original = game_state(scenario, cards)
        disguised = game_state(replace(scenario, prompt="换一种说法", scenario_id="new",
                                       board=scenario.board[::-1], hand=scenario.hand[::-1]), cards)
        assert sft.state_fingerprint(disguised) == sft.state_fingerprint(original)
        with pytest.raises(sft.LeakageError):
            gate.register(disguised, "train")
        with pytest.raises(sft.LeakageError):
            gate.register(replace(disguised, opponent_health=disguised.opponent_health + 1), "val")
    assert not gate.splits["train"] and not gate.splits["val"]


def test_cross_split_injection_and_bypassed_gate_fail(small):
    splits, _ = small
    state = splits["train"][0].state
    gate = sft.FingerprintGate(load_cards(fixture_cards=True))
    digest = gate.register(state, "train")
    with pytest.raises(sft.LeakageError):
        gate.register(state.copy(), "val")
    gate.splits["val"].add(digest)
    with pytest.raises(sft.LeakageError):
        gate.audit()


def test_ordered_draws_armor_and_weapons_affect_fingerprint():
    state = GameState(deck=[Card("A", "甲"), Card("B", "乙")], deck_size=2)
    variants = [state, replace(state, deck=state.deck[::-1]), replace(state, opponent_armor=1),
                replace(state, hero_weapon_durability=1), replace(state, hero_weapon_attack=1)]
    assert len({sft.state_fingerprint(s) for s in variants}) == len(variants)


def test_reject_mislabeled_or_invalid_actions():
    state = GameState(board=[Card("A", "甲", attack=2, health=2)], opponent_health=2)
    with pytest.raises(ValueError, match="uncertified"):
        sft.verify_label(state, True)
    with pytest.raises(ValueError, match="one-HP"):
        sft.verify_label(replace(state, opponent_health=4), True)
    with pytest.raises(ValueError, match="illegal"):
        sft.replay(state, [{"kind": "attack", "card_id": "missing", "target": "enemy_hero"}])
    with pytest.raises(ValueError, match="terminal"):
        sft.replay(state, [{"kind": "attack", "card_id": "A", "target": "enemy_hero"}] * 2)


def test_cli_reproducible_manifest_and_exclusive_output(tmp_path):
    for folder in ("a", "b"):
        cli.main(["--count", "10", "--seed", "42", "--output-dir", str(tmp_path / folder)])
    a, b = tmp_path / "a", tmp_path / "b"
    for name in ("train.jsonl", "val.jsonl", "manifest.json"):
        assert (a / name).read_bytes() == (b / name).read_bytes()
    manifest = json.loads((a / "manifest.json").read_bytes())
    assert manifest["verification"]["one_hp_proofs"] == 2
    for split, size in (("train", 9), ("val", 1)):
        data = (a / f"{split}.jsonl").read_bytes()
        assert manifest["splits"][split]["sha256"] == hashlib.sha256(data).hexdigest()
        assert len(data.splitlines()) == size
        assert all(set(json.loads(line)) == {"messages"} for line in data.splitlines())
    with pytest.raises(FileExistsError):
        sft.generate_dataset(10, 123, a)
    with pytest.raises(ValueError):
        sft.build_dataset(0, 42)


@pytest.fixture(scope="module")
def paired():
    direct, _ = sft.build_dataset(40, 20261216, format="direct", rag_ratio=0.25)
    traced, gate = sft.build_dataset(40, 20261216, format="scratchpad", rag_ratio=0.25, ood_count=8)
    return direct, traced, gate


def test_ablation_changes_only_assistant_prefix_and_stratifies_hints(paired):
    direct, traced, _ = paired
    for split, rows in traced.items():
        assert sum(bool(row.hints) for row in rows) == len(rows) // 4
        for index, row in enumerate(rows):
            prompt, answer = row.chatml()["messages"]
            if split != "ood":
                other = direct[split][index]
                assert state_signature(other.state) == state_signature(row.state)
                user, plain = other.chatml()["messages"]
                assert user == prompt
                assert answer["content"].splitlines()[-1] == plain["content"]
                assert not other.draft
            if not row.hints:
                assert "[Knowledge Hints]" not in prompt["content"]
                continue
            assert prompt["content"].endswith(row.hints)
            assert row.hints.startswith("\n[Knowledge Hints]\n")
            assert len(row.hints.encode()) <= 300
            tips = row.hints.split("\n- ")[1:]
            assert 2 <= len(tips) <= 3
            assert len(set(tips) & set(sft._HINTS[row.family])) == len(tips) - 1
            assert len(set(tips) & set(sft._DISTRACTORS)) == 1


def _reachable(state):
    """Independent layer-by-layer oracle for the shortest witness and damage cap."""
    layer, seen, depth = [state], set(), 0
    while layer:
        following = []
        for current in layer:
            signature = state_signature(current)
            if signature in seen:
                continue
            seen.add(signature)
            yield depth, current.opponent_health
            if current.opponent_health:
                following.extend(apply_action(current, a) for a in legal_actions(current) if a.kind != "pass")
        depth += 1
        layer = following


def test_three_line_engine_trace_and_exact_damage_bounds(paired):
    _, traced, _ = paired
    for rows in traced.values():
        for row in rows:
            answer = row.chatml()["messages"][-1]["content"]
            first, second, third, final = answer.splitlines()
            assert len(row.draft.encode()) <= 150
            assert not re.search(r"wait|hmm|let\s+me\s+recheck|等一下|再想想", row.draft, re.I)
            match = re.fullmatch(r"上界: 目标总血甲=(\d+); 必破嘲讽/圣盾消耗=(\d+); 我方全源最大理论伤害=(\d+)", first)
            assert match
            target, diverted, upper = map(int, match.groups())
            state = row.state
            assert target == state.opponent_health + state.opponent_armor
            assert 2 <= row.witness_steps <= 6
            assert next(d for d, hp in _reachable(state) if hp == int(row.trap)) == row.witness_steps
            probe = replace(state, opponent_health=60)
            assert upper - diverted == 60 + state.opponent_armor - min(hp for _, hp in _reachable(probe))
            assert solve_lethal(state).feasible == (not row.trap)
            actions = json.loads(final)["actions"]
            if row.trap:
                assert actions == [] and min(hp for _, hp in _reachable(state)) == 1
                assert f"{target - 1}<{target}" in second and third == "差1血无解"
            else:
                assert re.findall(r"S(\d)", second + third) == [str(i + 1) for i in range(len(actions))]
                assert len(actions) == row.witness_steps
                assert third.endswith("斩杀")
                assert sft.replay(state, actions).opponent_health == 0


def test_ood_requires_shield_wall_weapon_and_secondary_mechanic(paired):
    _, traced, gate = paired
    ood = traced["ood"]
    assert len(ood) == 8 and sum(r.trap for r in ood) == 2
    assert {row.family for row in ood} == set(sft.OOD_FAMILIES)
    assert len(gate.seen) == 17 + 40 + 8 and not any(gate.audit().values())
    for row in ood:
        assert row.witness_steps in (5, 6)
        state = row.state
        wall, = state.opponent_board
        assert wall.taunt and "Divine Shield" in wall.tags
        assert state.opponent_armor > 0 and state.hero_weapon_durability > 0
        assert any("Windfury" in c.tags or c.deathrattle_draw or c.deathrattle_enemy_hero_damage
                   for c in state.board)
        with pytest.raises(sft.LeakageError):
            gate.register(state, "train")
    for split in ("train", "val"):
        with pytest.raises(sft.LeakageError):
            gate.register(traced[split][0].state.copy(), "ood")
    with pytest.raises(sft.LeakageError):
        gate.register(game_state(load_scenarios()[0], load_cards(fixture_cards=True)), "ood")


@pytest.mark.parametrize("value", ["Wait", "Hmm", "LET ME RECHECK", "等一下", "再想想", "界" * 51])
def test_draft_limit_rejects_reflection_or_oversize(value):
    with pytest.raises(ValueError):
        sft._budget(value, 150)


@pytest.mark.parametrize("args", [
    {"rag_ratio": -0.01}, {"rag_ratio": 1.1}, {"rag_ratio": float("nan")},
    {"format": "other"}, {"ood_count": -1}, {"ood_count": 1.5},
])
def test_invalid_ablation_options_are_rejected(args):
    with pytest.raises(ValueError):
        sft.build_dataset(10, 7, **args)


def test_ood_cli_manifest_and_cross_directory_no_overwrite(tmp_path):
    train, ood = tmp_path / "train", tmp_path / "ood"
    cli.main(["--count", "10", "--seed", "20261216", "--format", "direct", "--rag-ratio", "1",
              "--ood-count", "4", "--output-dir", str(train), "--ood-output-dir", str(ood)])
    main = json.loads((train / "manifest.json").read_text(encoding="utf-8"))
    extra = json.loads((ood / "manifest.json").read_text(encoding="utf-8"))
    assert main["count"] == 10 and extra["count"] == 4
    assert main["state_sets"] == extra["state_sets"]
    assert set(extra["state_sets"]) == {"train", "val", "ood"}
    assert extra["overlap_counts"] == dict.fromkeys(
        ["train_val", "train_held_out", "val_held_out", "ood_train", "ood_val", "ood_held_out"], 0)
    assert extra["verification"]["one_hp_proofs"] == 1
    stats = extra["splits"]["ood"]
    data = (ood / "ood.jsonl").read_bytes()
    assert hashlib.sha256(data).hexdigest() == stats["sha256"]
    assert stats["rag_count"] == 4 and stats["max_hint_bytes"] <= 300
    assert set(stats["shortest_steps"]) <= {"5", "6"}
    with pytest.raises(FileExistsError):
        sft.generate_dataset(10, 1, tmp_path / "other", ood_count=4, ood_output_dir=ood)
    assert not (tmp_path / "other").exists()
