"""Seeded, one-turn Chinese ChatML generation with engine and held-out checks."""
from __future__ import annotations

import hashlib
import json
import random
import re
from collections import Counter, deque
from dataclasses import dataclass, replace
from pathlib import Path

from app.game.engine import Action, GameState, apply_action, legal_actions, solve_lethal, state_signature
from hs_benchmark.cards import CardLibrary
from hs_benchmark.engine_adapter import game_state
from hs_benchmark.renderer import render_prompt
from hs_benchmark.runner import load_cards, load_scenarios
from hs_benchmark.schema import BenchmarkScenario, CardRef


FAMILIES = ("divine_shield_order", "multi_minion_trade", "deathrattle_sequence",
            "windfury_buff", "armor_weapon")
TRAP = "lethal_trap"
NODE_LIMIT = 20_000
SHIELD = ("EX1_032", "NEW1_010")
WALLS = ("CS2_125", "CS2_179", *SHIELD)
ALLIES = ("CS2_101t", "CS2_118", "CS2_125", "CS2_179", "CS2_182", "CS2_200",
          "EX1_008", "CS2_171", "CS2_142")
REMOVAL = ("CS1_130", "CS2_057")
BURN = ("CS2_024", "CS2_029")
BUFF = "CS2_087"
DEATHS = ("EX1_012", "EX1_096", "EX1_029")
OOD_FAMILIES = ("deathrattle_sequence", "windfury_buff")
REFLECTION = re.compile(r"wait|hmm|let\s+me\s+recheck|等一下|再想想", re.IGNORECASE)


def _json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def state_fingerprint(state: GameState) -> str:
    """Use the engine's canonical unordered zones, ordered deck and actor permissions."""
    return hashlib.sha256(_json(state_signature(state)).encode()).hexdigest()


def _layout(state: GameState) -> str:
    # Also exclude variants differing only by the damage threshold or mana budget.
    return state_fingerprint(replace(state, mana=0, opponent_health=0, max_mana=None))


class LeakageError(ValueError):
    pass


class FingerprintGate:
    def __init__(self, cards: CardLibrary):
        held = load_scenarios("all")
        states = {s.scenario_id: game_state(s, cards) for s in held}
        self.held_out = {name: state_fingerprint(state) for name, state in states.items()}
        if len(set(self.held_out.values())) != 17:
            raise LeakageError("expected 17 unique held-out states")
        self.seen = set(self.held_out.values())
        self.layouts = {_layout(s) for s in states.values()}
        self.splits = {"train": set(), "val": set()}

    def register(self, state: GameState, split: str) -> str:
        if split not in {"train", "val", "ood"}:
            raise ValueError("unknown split")
        digest, layout = state_fingerprint(state), _layout(state)
        if digest in self.seen or layout in self.layouts:
            raise LeakageError("duplicate or held-out state/layout")
        self.splits.setdefault(split, set()).add(digest)
        self.seen.add(digest)
        self.layouts.add(layout)
        return digest

    def audit(self) -> dict:
        train, val = self.splits["train"], self.splits["val"]
        held = set(self.held_out.values())
        overlaps = {"train_val": len(train & val), "train_held_out": len(train & held),
                    "val_held_out": len(val & held)}
        if "ood" in self.splits:
            ood = self.splits["ood"]
            overlaps.update(ood_train=len(ood & train), ood_val=len(ood & val),
                            ood_held_out=len(ood & held))
        if any(overlaps.values()):
            raise LeakageError("fingerprint intersection")
        return overlaps


def _refs(ids, ready=True):
    return tuple(CardRef(key, can_attack=ready) for key in ids)


def _candidate(rng: random.Random, family: str, cards: CardLibrary, *, ood: bool = False):
    """Draw from the pinned classic cards. Never expose a label or a future solution."""
    hand, board, enemy, deck = [], [], [], []
    power = rng.choice((True, False))
    mana = rng.randint(1, 5)
    if ood:
        # Hold out combinations absent from the single-mechanic training sampler.
        power = False
        enemy.append(rng.choice(SHIELD))
        board.append(rng.choice(("CS2_118", "CS2_200")))
        if family == "deathrattle_sequence":
            source = rng.choice(DEATHS)
            board.append(source)
            (hand if source == "EX1_029" else deck).append(rng.choice(BURN))
            mana = rng.randint(4, 7)
            extra = rng.randint(1, 2)
        else:
            board.append(rng.choice([key for key in ("EX1_021", "NEW1_010") if key not in enemy]))
            hand.append(BUFF)
            extra = rng.randint(0, 1)
    elif family == "divine_shield_order":
        enemy.append(rng.choice(SHIELD))
        hand.append(rng.choice((*REMOVAL, BUFF, *BURN)))
        extra = rng.randint(2, 3)
    elif family == "multi_minion_trade":
        enemy.extend(rng.sample(WALLS, 2))
        hand.append(rng.choice((*REMOVAL, BUFF)))
        extra = rng.randint(3, 4)
    elif family == "deathrattle_sequence":
        source = rng.choice(DEATHS)
        board.append(source)
        enemy.append(rng.choice(WALLS))
        if source != "EX1_029":
            deck.append(rng.choice(BURN))
        hand.append(rng.choice([key for key in (*REMOVAL, *BURN, BUFF) if key not in deck]))
        mana = rng.randint(4, 8)
        extra = rng.randint(1, 2)
    elif family == "windfury_buff":
        board.append(rng.choice(("EX1_021", "NEW1_010")))
        hand.append(BUFF)
        if rng.random() < 0.7:
            hand.append(rng.choice((*REMOVAL, *BURN)))
        if rng.random() < 0.65:
            enemy.append(rng.choice(WALLS[:2]))
        extra = rng.randint(1, 2)
    elif family == "armor_weapon":
        power = False
        hand.append(rng.choice((*BURN, *REMOVAL, BUFF)))
        if rng.random() < 0.6:
            enemy.append(rng.choice(WALLS[:2]))
        extra = rng.randint(1, 2)
    else:
        raise ValueError("unknown family")
    board.extend(rng.sample([k for k in ALLIES if k not in enemy and k not in board], extra))
    rng.shuffle(board)
    rng.shuffle(hand)
    question = BenchmarkScenario(
        scenario_id="generated", category=family, mana=mana, opponent_health=30,
        prompt="己方场上随从均可攻击。请判断本回合能否斩杀，若能，给出一条完整合法路线。",
        hand=_refs(hand), board=_refs(board), opponent_board=_refs(enemy, False), deck=_refs(deck),
        hero_power_available=power, hero_power_name="火焰冲击", hero_power_damage=int(power),
    )
    state = game_state(question, cards)
    if ood or family == "armor_weapon":
        state.hero_weapon_attack = rng.randint(2, 5)
        state.hero_weapon_durability = rng.randint(1, 3)
        state.opponent_armor = rng.randint(1, 7)
    return question, state


def _prompt(question: BenchmarkScenario, state: GameState, cards: CardLibrary) -> str:
    text = render_prompt(replace(question, opponent_health=state.opponent_health), cards)
    if state.hero_weapon_durability:
        # The benchmark predates weapon actions. Extend only that enum on armed turns.
        text = text.replace('"hero_power",', '"hero_power"|"hero_attack",').replace(
            "hero_power 时省略", "hero_power 或 hero_attack 时省略")
        text = (f"敌方英雄护甲为{state.opponent_armor}。己方英雄生命为{state.hero_health}，"
                f"武器攻击力为{state.hero_weapon_attack}，耐久为{state.hero_weapon_durability}，"
                "本回合可用 hero_attack 攻击一次。\n" + text)
    return text


def _damage_frontier(state: GameState) -> dict[int, tuple[Action, ...]]:
    """BFS records the first (shortest) path to each strictly better HP bound."""
    queue = deque([(state, ())])
    seen = {state_signature(state)}
    minimum = state.opponent_health
    frontier = {minimum: ()}
    while queue:
        current, path = queue.popleft()
        if current.opponent_health < minimum:
            minimum = current.opponent_health
            frontier[minimum] = path
            if minimum == 0:
                break
        for action in legal_actions(current):
            if action.kind == "pass":
                continue
            updated = apply_action(current, action)
            key = state_signature(updated)
            if key in seen:
                continue
            seen.add(key)
            if len(seen) >= NODE_LIMIT:
                raise RuntimeError("exhaustive proof exceeded node budget")
            queue.append((updated, path + (action,)))
    return frontier


def _minimum_health(state: GameState) -> int:
    return min(_damage_frontier(state))


def _encode(action: Action) -> dict:
    return {k: v for k, v in (("kind", action.kind), ("card_id", action.card_id),
                               ("target", action.target)) if v is not None}


def replay(state: GameState, actions: list[dict]) -> GameState:
    """Replay JSON fields, never trust an Action's internal attack or description."""
    for step in actions:
        if state.opponent_health <= 0 or state.hero_health <= 0:
            raise ValueError("action after terminal state")
        legal = [a for a in legal_actions(state) if a.kind != "pass" and _encode(a) == step]
        if len(legal) != 1:
            raise ValueError("illegal or ambiguous action")
        updated = apply_action(state, legal[0])
        if updated == state:
            raise ValueError("no-op action")
        state = updated
    return state


def verify_label(state: GameState, trap: bool) -> list[dict]:
    """For a trap, prove the miss and replay a winning witness at exactly one HP less."""
    solved = solve_lethal(state, max_nodes=NODE_LIMIT)
    if solved.feasible == trap or solved.explored_nodes >= NODE_LIMIT:
        raise ValueError("uncertified label")
    if trap:
        if state.opponent_health <= 1 or _minimum_health(state) != 1:
            raise ValueError("trap is not an exact one-HP miss")
        solved = solve_lethal(replace(state, opponent_health=state.opponent_health - 1),
                              max_nodes=NODE_LIMIT)
    if not solved.feasible or not solved.actions:
        raise ValueError("missing lethal witness")
    witness = [_encode(a) for a in solved.actions]
    final = replay(state, witness)
    if final.opponent_health != int(trap) or final.hero_health <= 0:
        raise ValueError("replay disagrees with solver")
    return witness


def _exercises(family: str, state: GameState, witness: list[dict]) -> bool:
    if len(witness) < 2:
        return False
    if family == "armor_weapon":
        return any(a["kind"] == "hero_attack" for a in witness)
    if family == "windfury_buff":
        wind = next(c.card_id for c in state.board if "Windfury" in c.tags)
        swings = [i for i, a in enumerate(witness) if a["kind"] == "attack" and a["card_id"] == wind]
        return len(swings) == 2 and any(a.get("card_id") == BUFF and a.get("target") == wind
                                        for a in witness[:swings[0]])
    if family == "deathrattle_sequence":
        if state.deck:
            return any(a.get("card_id") == state.deck[0].card_id for a in witness)
        return not any(c.card_id == "EX1_029" for c in replay(state, witness).board)
    targets = Counter(a.get("target") for a in witness)
    return (all(targets[c.card_id] >= (2 if "Divine Shield" in c.tags else 1)
                for c in state.opponent_board)
            and any(a["kind"] == "attack" and a["target"] == "enemy_hero" for a in witness))


def _budget(text: str, limit: int) -> str:
    # Conservative even without a local tokenizer: byte-level BPE starts with
    # at most one token per UTF-8 byte. Count separators as well.
    if len(text.encode("utf-8")) > limit or REFLECTION.search(text):
        raise ValueError("auxiliary text violates token or vocabulary budget")
    return text


def _life(state: GameState) -> int:
    return state.opponent_health + state.opponent_armor


def _delta(before: GameState, after: GameState) -> str:
    """Summarize actual replay changes, including simultaneous deathrattles."""
    def shields(s):
        return sum("Divine Shield" in c.tags for c in s.opponent_board)

    def wall(s):
        return sum(c.health for c in s.opponent_board)

    changes = []
    if shields(after) < shields(before):
        changes.append("盾")
    if wall(after) < wall(before):
        changes.append(f"墙{wall(before) - wall(after)}")
    if len(after.deck) < len(before.deck):
        changes.append("抽")
    if _life(after) < _life(before):
        changes.append(f"-{_life(before) - _life(after)}")
    if not changes:
        attack = sum(c.attack for c in after.board) - sum(c.attack for c in before.board)
        if attack <= 0:
            raise ValueError("unexplained step")
        changes.append(f"+{attack}")
    return "".join(changes)


def _scratchpad(state: GameState, actions: list[dict], ceiling: int) -> str:
    # Keep enemy bodies as legal deathrattle targets. Only relax the attack
    # restriction. The gap measures damage diverted by the shielded taunts.
    relaxed = state.copy()
    relaxed.opponent_health = 60
    for card in relaxed.opponent_board:
        card.tags.discard("Taunt")
    minimum = _minimum_health(relaxed)
    upper = _life(relaxed) - minimum
    if not minimum or upper < ceiling:
        raise ValueError("uncertified damage bound")
    total = _life(state)
    first = (f"上界: 目标总血甲={total}; 必破嘲讽/圣盾消耗={upper - ceiling}; "
             f"我方全源最大理论伤害={upper}")
    if not actions:
        if total != ceiling + 1:
            raise ValueError("invalid trap bound")
        lines = [first, f"瓶颈: 最大可达伤害={ceiling}<{total}", "差1血无解"]
    else:
        if not 2 <= len(actions) <= 6:
            raise ValueError("expected two to six actions")
        steps = []
        for index, action in enumerate(actions, 1):
            updated = replay(state, [action])
            steps.append(f"S{index}{_delta(state, updated)}")
            state = updated
        if _life(state) or state.hero_health <= 0:
            raise ValueError("incomplete lethal trace")
        mid = (len(steps) + 1) // 2
        lines = [first, "步骤: " + ">".join(steps[:mid]), ">".join(steps[mid:]) + ">斩杀"]
        if len(("\n".join(lines) + "\n").encode()) > 150:
            lines[1] = "".join(steps[:mid])
            lines[2] = "".join(steps[mid:]) + "斩杀"
    return _budget("\n".join(lines) + "\n", 150)


_HINTS = {
    "divine_shield_order": ("圣盾抵消首次正伤害。", "小伤害也能破盾。"),
    "multi_minion_trade": ("攻击须先清掉全部嘲讽。", "单解法术要核对目标限制。"),
    "deathrattle_sequence": ("亡语在随从死亡后结算。", "留意交换后新抽到的牌或伤害。"),
    "windfury_buff": ("风怒允许两次攻击。", "先加攻击可影响剩余攻击次数。"),
    "armor_weapon": ("英雄受伤先扣护甲。", "英雄主动攻击会消耗武器耐久。"),
}
_DISTRACTORS = ("满手十张时新抽的牌会烧掉。", "场上最多容纳七个己方随从。", "疲劳伤害会逐次递增。")


def _hints(family: str, rng: random.Random) -> str:
    relevant = _HINTS[family]
    lines = rng.sample(relevant, rng.randint(1, 2)) + [rng.choice(_DISTRACTORS)]
    rng.shuffle(lines)
    return _budget("\n[Knowledge Hints]\n- " + "\n- ".join(lines), 300)


@dataclass(frozen=True)
class Sample:
    state: GameState
    family: str
    trap: bool
    prompt: str
    answer: str
    witness_steps: int
    draft: str = ""
    hints: str = ""

    def chatml(self):
        return {"messages": [{"role": "user", "content": self.prompt + self.hints},
                             {"role": "assistant", "content": self.draft + self.answer}]}


def _sample(rng, family, trap, cards, gate, *, mode, ood=False):
    for _ in range(1000):
        question, state = _candidate(rng, family, cards, ood=ood)
        if _layout(state) in gate.layouts:
            continue
        # The pinned cards have no enemy-HP conditional effects. Search at
        # 30 HP so a killing blow does not hide overkill, rejecting capped runs.
        frontier = _damage_frontier(state)
        maximum = 30 - min(frontier)
        if not 1 <= maximum < 30:
            continue
        state.opponent_health = maximum + 1 if trap else max(1, maximum - rng.choice((0, 0, 1)))
        witness = verify_label(state, trap)
        if mode is not None:
            # solve_lethal prioritizes mana. BFS certifies the fewest actions
            # (for negatives, the shortest witness against one less HP).
            threshold = 30 - state.opponent_health + int(trap)
            shortest = next(path for hp, path in frontier.items() if hp <= threshold)
            if not (5 if ood else 2) <= len(shortest) <= 6:
                continue
            if len(shortest) != len(witness):
                witness = [_encode(a) for a in shortest]
            final = replay(state, witness)
            if final.opponent_health != int(trap) or final.hero_health <= 0:
                raise ValueError("shortest route failed replay")
            if ood and (final.opponent_board or final.hero_weapon_durability != state.hero_weapon_durability - 1):
                continue
        if not _exercises(family, state, witness):
            continue
        actions = [] if trap else witness
        answer = _json({"actions": actions})
        final = replay(state, json.loads(answer)["actions"])
        if (final.opponent_health > 0) != trap:
            raise ValueError("serialized label failed replay")
        prompt = _prompt(question, state, cards)
        if mode is not None:
            prompt = prompt.replace("仅输出 JSON", "末行仅输出 JSON")
        draft = _scratchpad(state, actions, maximum + state.opponent_armor) if mode == "scratchpad" else ""
        return Sample(state, family, trap, prompt, answer, len(witness), draft)
    raise RuntimeError(f"could not find another unique {family} layout")


def build_dataset(count: int, seed: int, *, format: str | None = None,
                  rag_ratio: float = 0.0, ood_count: int = 0):
    if count < 10:
        raise ValueError("count must be at least 10 for a 90/10 split")
    if format not in (None, "direct", "scratchpad"):
        raise ValueError("unknown answer format")
    if not 0 <= rag_ratio <= 1:
        raise ValueError("rag_ratio must be in [0, 1]")
    if type(ood_count) is not int or ood_count < 0:
        raise ValueError("ood_count must be a nonnegative integer")
    # The no-options CLI reproduces the v1 direct corpus byte for byte.
    # Explicit direct and scratchpad share the same v2 sampler and prompts.
    mode = format or ("direct" if rag_ratio or ood_count else None)
    rng = random.Random(seed)
    cards = load_cards(fixture_cards=True)
    gate = FingerprintGate(cards)
    val_count = round(count / 10)
    sizes = {"train": count - val_count, "val": val_count}
    if ood_count:
        sizes["ood"] = ood_count
    splits = {}
    for split, size in sizes.items():
        ood = split == "ood"
        families = OOD_FAMILIES if ood else FAMILIES
        rows = []
        traps = round(size / (4 if ood else 5))
        for n, trap in ((size - traps, False), (traps, True)):
            for i in range(n):
                row = _sample(rng, families[i % len(families)], trap, cards, gate, mode=mode, ood=ood)
                gate.register(row.state, split)
                rows.append(row)
        rng.shuffle(rows)
        # Never consume puzzle randomness when selecting or shuffling hints.
        hint_rng = random.Random(f"{seed}:{split}:hints")
        for i in hint_rng.sample(range(size), round(size * rag_ratio)):
            rows[i] = replace(rows[i], hints=_hints(rows[i].family, hint_rng))
        splits[split] = rows
    gate.audit()
    return splits, gate


def _digest(values) -> str:
    digest = hashlib.sha256()
    for value in values:
        digest.update(value.encode("utf-8"))
    return digest.hexdigest()


def _write_dataset(output_dir, splits, gate, seed, mode, rag_ratio):
    rows_all = [row for rows in splits.values() for row in rows]
    state_sets = {key: _digest(sorted(values)) for key, values in gate.splits.items()}
    manifest = {
        "version": 2 if mode else 1, "seed": seed, "count": len(rows_all), "format": "ChatML",
        "held_out_17": gate.held_out, "overlap_counts": gate.audit(),
        "fingerprint": "SHA-256 of canonical engine state_signature JSON, ordered deck",
        "unique_layouts": len(rows_all), "exclude_hp_mana_variants": True,
        "verification": {"solver_checks": len(rows_all), "label_replays": len(rows_all),
                         "witness_steps": sum(row.witness_steps for row in rows_all),
                         "one_hp_proofs": sum(row.trap for row in rows_all)},
        "splits": {},
    }
    if mode:
        manifest.update(answer_format=mode, rag_ratio=rag_ratio, state_sets=state_sets,
                        token_bound="UTF-8 bytes including separators, excluding final JSON")
    output_dir.mkdir(parents=True, exist_ok=True)
    for split, rows in splits.items():
        content_hash = hashlib.sha256()
        with (output_dir / f"{split}.jsonl").open("xb") as output:
            for row in rows:
                line = (_json(row.chatml()) + "\n").encode("utf-8")
                output.write(line)
                content_hash.update(line)
        stats = {
            "count": len(rows), "sha256": content_hash.hexdigest(),
            "state_set_sha256": state_sets[split],
            "categories": dict(Counter(TRAP if s.trap else s.family for s in rows)),
            "traps_by_family": dict(Counter(s.family for s in rows if s.trap)),
        }
        if mode:
            # Comparing these hashes also checks order and all distractors.
            stats.update(
                paired_sha256=_digest(_json([state_fingerprint(r.state), r.prompt + r.hints, r.answer])
                                      + "\n" for r in rows),
                rag_count=sum(bool(r.hints) for r in rows),
                max_hint_bytes=max(len(r.hints.encode()) for r in rows),
                max_draft_bytes=max(len(r.draft.encode()) for r in rows),
                shortest_steps=dict(Counter(r.witness_steps for r in rows)),
                families=dict(Counter(r.family for r in rows)),
            )
        manifest["splits"][split] = stats
    with (output_dir / "manifest.json").open("x", encoding="utf-8", newline="\n") as f:
        json.dump(manifest, f, ensure_ascii=False, sort_keys=True, indent=2)
        f.write("\n")
    return manifest


def generate_dataset(count: int, seed: int, output_dir: Path, *, format: str | None = None,
                     rag_ratio: float = 0.0, ood_count: int = 0, ood_output_dir: Path | None = None) -> dict:
    output_dir = Path(output_dir)
    outputs = {output_dir: ["train", "val"]}
    if ood_output_dir is not None:
        ood_output_dir = Path(ood_output_dir)
        if not ood_count or ood_output_dir.resolve() == output_dir.resolve():
            raise ValueError("a separate OOD directory requires a positive ood_count and distinct path")
        outputs[ood_output_dir] = ["ood"]
    elif ood_count:
        outputs[output_dir].append("ood")
    for directory, names in outputs.items():
        for filename in ["manifest.json", *(f"{name}.jsonl" for name in names)]:
            if (directory / filename).exists():
                raise FileExistsError(f"refusing to overwrite {filename}")

    splits, gate = build_dataset(count, seed, format=format, rag_ratio=rag_ratio, ood_count=ood_count)
    rows = [row for part in splits.values() for row in part]
    if len({_layout(r.state) for r in rows}) != len(rows) or len({r.prompt for r in rows}) != len(rows):
        raise LeakageError("non-unique layout or rendered prompt")
    mode = format or ("direct" if rag_ratio or ood_count else None)
    manifests = {}
    for directory, names in outputs.items():
        subset = {name: splits[name] for name in names}
        manifests[directory] = _write_dataset(directory, subset, gate, seed, mode, rag_ratio)
    return manifests[output_dir]
