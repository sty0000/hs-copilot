"""Seeded, one-turn Chinese ChatML generation with engine and held-out checks."""
from __future__ import annotations

import hashlib
import json
import random
from collections import Counter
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
        digest, layout = state_fingerprint(state), _layout(state)
        if digest in self.seen or layout in self.layouts:
            raise LeakageError("duplicate or held-out state/layout")
        self.splits[split].add(digest)
        self.seen.add(digest)
        self.layouts.add(layout)
        return digest

    def audit(self) -> dict:
        train, val = self.splits["train"], self.splits["val"]
        held = set(self.held_out.values())
        overlaps = {"train_val": len(train & val), "train_held_out": len(train & held),
                    "val_held_out": len(val & held)}
        if any(overlaps.values()):
            raise LeakageError("fingerprint intersection")
        return overlaps


def _refs(ids, ready=True):
    return tuple(CardRef(key, can_attack=ready) for key in ids)


def _candidate(rng: random.Random, family: str, cards: CardLibrary):
    """Draw from the pinned classic cards. Never expose a label or a future solution."""
    hand, board, enemy, deck = [], [], [], []
    power = rng.choice((True, False))
    mana = rng.randint(1, 5)
    if family == "divine_shield_order":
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
    board.extend(rng.sample([k for k in ALLIES if k not in enemy], extra))
    rng.shuffle(board)
    rng.shuffle(hand)
    question = BenchmarkScenario(
        scenario_id="generated", category=family, mana=mana, opponent_health=30,
        prompt="己方场上随从均可攻击。请判断本回合能否斩杀，若能，给出一条完整合法路线。",
        hand=_refs(hand), board=_refs(board), opponent_board=_refs(enemy, False), deck=_refs(deck),
        hero_power_available=power, hero_power_name="火焰冲击", hero_power_damage=int(power),
    )
    state = game_state(question, cards)
    if family == "armor_weapon":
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


def _minimum_health(state: GameState) -> int:
    """Exhaust every distinct reachable position. No heuristic pruning or timeout labels."""
    stack, seen = [state], set()
    minimum = state.opponent_health
    while stack:
        current = stack.pop()
        key = state_signature(current)
        if key in seen:
            continue
        seen.add(key)
        if len(seen) >= NODE_LIMIT:
            raise RuntimeError("exhaustive proof exceeded node budget")
        minimum = min(minimum, current.opponent_health)
        if minimum == 0:
            return 0
        for action in legal_actions(current):
            if action.kind != "pass":
                stack.append(apply_action(current, action))
    return minimum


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


@dataclass(frozen=True)
class Sample:
    state: GameState
    family: str
    trap: bool
    prompt: str
    answer: str
    witness_steps: int

    def chatml(self):
        return {"messages": [{"role": "user", "content": self.prompt},
                             {"role": "assistant", "content": self.answer}]}


def _sample(rng, family, trap, cards, gate):
    for _ in range(1000):
        question, state = _candidate(rng, family, cards)
        if _layout(state) in gate.layouts:
            continue
        # These effects are independent of enemy HP. Measure the damage ceiling
        # from 30 HP, discarding capped observations and non-damaging positions.
        maximum = 30 - _minimum_health(state)
        if not 1 <= maximum < 30:
            continue
        state.opponent_health = maximum + 1 if trap else max(1, maximum - rng.choice((0, 0, 1)))
        witness = verify_label(state, trap)
        if not _exercises(family, state, witness):
            continue
        answer = _json({"actions": [] if trap else witness})
        final = replay(state, json.loads(answer)["actions"])
        if (final.opponent_health > 0) != trap:
            raise ValueError("serialized label failed replay")
        return Sample(state, family, trap, _prompt(question, state, cards), answer, len(witness))
    raise RuntimeError(f"could not find another unique {family} layout")


def build_dataset(count: int, seed: int):
    if count < 10:
        raise ValueError("count must be at least 10 for a 90/10 split")
    rng = random.Random(seed)
    cards = load_cards(fixture_cards=True)
    gate = FingerprintGate(cards)
    val_count = round(count / 10)
    splits = {}
    for split, size in (("train", count - val_count), ("val", val_count)):
        # Stratify the traps as well as the five mechanics within each split.
        rows = []
        traps = round(size / 5)
        for n, trap in ((size - traps, False), (traps, True)):
            for i in range(n):
                row = _sample(rng, FAMILIES[i % len(FAMILIES)], trap, cards, gate)
                gate.register(row.state, split)
                rows.append(row)
        rng.shuffle(rows)
        splits[split] = rows
    gate.audit()
    return splits, gate


def generate_dataset(count: int, seed: int, output_dir: Path) -> dict:
    output_dir = Path(output_dir)
    for name in ("train.jsonl", "val.jsonl", "manifest.json"):
        if (output_dir / name).exists():
            raise FileExistsError(f"refusing to overwrite {name}")
    splits, gate = build_dataset(count, seed)
    rows_all = [row for rows in splits.values() for row in rows]
    layouts = {_layout(row.state) for row in rows_all}
    if len(layouts) != count or len({row.prompt for row in rows_all}) != count:
        raise LeakageError("non-unique layout or rendered prompt")
    manifest = {
        "version": 1, "seed": seed, "count": count, "format": "ChatML",
        "held_out_17": gate.held_out, "overlap_counts": gate.audit(),
        "fingerprint": "SHA-256 of canonical engine state_signature JSON, ordered deck",
        "unique_layouts": len(layouts), "exclude_hp_mana_variants": True,
        "verification": {"solver_checks": len(rows_all), "label_replays": len(rows_all),
                         "witness_steps": sum(row.witness_steps for row in rows_all),
                         "one_hp_proofs": sum(row.trap for row in rows_all)},
        "splits": {},
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    for split, rows in splits.items():
        content_hash = hashlib.sha256()
        with (output_dir / f"{split}.jsonl").open("xb") as output:
            for row in rows:
                line = (_json(row.chatml()) + "\n").encode("utf-8")
                output.write(line)
                content_hash.update(line)
        manifest["splits"][split] = {
            "count": len(rows), "sha256": content_hash.hexdigest(),
            "state_set_sha256": hashlib.sha256("".join(sorted(gate.splits[split])).encode()).hexdigest(),
            "categories": dict(Counter(TRAP if s.trap else s.family for s in rows)),
            "traps_by_family": dict(Counter(s.family for s in rows if s.trap)),
        }
    with (output_dir / "manifest.json").open("x", encoding="utf-8", newline="\n") as f:
        json.dump(manifest, f, ensure_ascii=False, sort_keys=True, indent=2)
        f.write("\n")
    return manifest
