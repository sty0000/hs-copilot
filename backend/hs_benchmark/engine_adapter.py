from __future__ import annotations

from app.game.engine import Card, GameState, PuzzleSolution, solve_lethal

from .cards import CardLibrary, CardSnapshot
from .schema import BenchmarkScenario, CardRef


def _effects(card: CardSnapshot) -> set[str]:
    import re
    text = card.clean_text
    text_no_sp = re.sub(r"法术伤害\+\d+", "", text)
    effects: set[str] = set()
    if "造成" in text_no_sp or "伤害" in text_no_sp:
        effects.add("direct_damage")
    if "所有敌人" in text:
        effects.update({"aoe", "aoe_enemies"})
    elif "所有" in text and "伤害" in text:
        effects.add("aoe")
    if "抽一张牌" in text:
        effects.add("draw")
    if "获得+" in text or "获得 +" in text:
        effects.add("buff")
    return effects


def _damage(card: CardSnapshot) -> int:
    import re
    match = re.search(r"(\d+)点伤害", card.clean_text)
    return int(match.group(1)) if match else 0


def _card(ref: CardRef, library: CardLibrary) -> Card:
    import re

    snapshot = library.get(ref.card_id)
    text = snapshot.clean_text
    tags = {
        {"TAUNT": "Taunt", "DIVINE_SHIELD": "Divine Shield", "CHARGE": "Charge", "RUSH": "Rush"}[mechanic]
        for mechanic in snapshot.mechanics
        if mechanic in {"TAUNT", "DIVINE_SHIELD", "CHARGE", "RUSH"}
    }
    spell_damage_match = re.search(r"法术伤害\+(\d+)", text)
    buff_pair_match = re.search(r"\+(\d+)/\+(\d+)", text)
    buff_attack_match = re.search(r"\+(\d+)攻击力", text)
    return Card(
        card_id=snapshot.card_id, name=snapshot.name, cost=snapshot.cost, attack=snapshot.attack, health=snapshot.health,
        tags=tags, effects=_effects(snapshot), damage=_damage(snapshot), card_type=snapshot.card_type,
        can_attack=ref.can_attack, attacks_remaining=1,
        spell_damage=int(spell_damage_match.group(1)) if spell_damage_match else 0,
        buff_attack=int(buff_pair_match.group(1)) if buff_pair_match else (int(buff_attack_match.group(1)) if buff_attack_match else 0),
        buff_health=int(buff_pair_match.group(2)) if buff_pair_match else 0,
    )


def game_state(scenario: BenchmarkScenario, library: CardLibrary) -> GameState:
    return GameState(
        mana=scenario.mana, opponent_health=scenario.opponent_health,
        hand=[_card(ref, library) for ref in scenario.hand], board=[_card(ref, library) for ref in scenario.board],
        opponent_board=[_card(ref, library) for ref in scenario.opponent_board], deck=[_card(ref, library) for ref in scenario.deck],
        deck_size=len(scenario.deck), hero_power_cost=scenario.hero_power_cost,
        hero_power_damage=scenario.hero_power_damage, hero_power_available=scenario.hero_power_available,
    )


def solve(scenario: BenchmarkScenario, library: CardLibrary) -> PuzzleSolution:
    return solve_lethal(game_state(scenario, library))
