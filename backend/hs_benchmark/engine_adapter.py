from __future__ import annotations

import re

from app.game.engine import Card, GameState, PuzzleSolution, solve_lethal

from .cards import CardLibrary, CardSnapshot
from .schema import BenchmarkScenario, CardRef


_TAGS = {
    "TAUNT": "Taunt", "DIVINE_SHIELD": "Divine Shield", "CHARGE": "Charge",
    "RUSH": "Rush", "WINDFURY": "Windfury",
}


def _split_text(card: CardSnapshot) -> tuple[str, str]:
    """Keep deathrattle damage/draw out of the on-play effect parser."""
    text = re.sub(r"\s+", "", card.clean_text).replace("：", ":")
    if card.card_type != "MINION":
        return text, ""
    immediate, _, deathrattle = text.partition("亡语:")
    return immediate, deathrattle


def _effects(card: CardSnapshot) -> set[str]:
    text, _ = _split_text(card)
    text_no_sp = re.sub(r"法术伤害\+\d+", "", text)
    effects: set[str] = set()
    if "造成" in text_no_sp or "伤害" in text_no_sp:
        effects.add("direct_damage")
    if "所有敌人" in text:
        effects.update({"aoe", "aoe_enemies"})
    elif "所有" in text and "伤害" in text:
        effects.add("aoe")
        if card.card_type == "SPELL" and "所有随从" in text:
            effects.discard("direct_damage")
            effects.add("aoe_all_minions")
    elif card.card_type == "SPELL" and re.search(r"对一个随从造成\d+点伤害", text):
        effects.add("minion_only")
    if "抽一张牌" in text:
        effects.add("draw")
    if "获得+" in text:
        effects.add("buff")
    return effects


def _damage(card: CardSnapshot) -> int:
    text, _ = _split_text(card)
    match = re.search(r"(\d+)点伤害", text)
    return int(match.group(1)) if match else 0


def _card(ref: CardRef, library: CardLibrary) -> Card:
    snapshot = library.get(ref.card_id)
    text, deathrattle = _split_text(snapshot)
    tags = {_TAGS[m] for m in snapshot.mechanics if m in _TAGS}
    death_damage = re.match(r"对敌方英雄造成(\d+)点伤害", deathrattle)
    spell_damage_match = re.search(r"法术伤害\+(\d+)", text)
    buff_pair_match = re.search(r"\+(\d+)/\+(\d+)", text)
    buff_attack_match = re.search(r"\+(\d+)攻击力", text)
    return Card(
        card_id=snapshot.card_id, name=snapshot.name, cost=snapshot.cost, attack=snapshot.attack, health=snapshot.health,
        tags=tags, effects=_effects(snapshot), damage=_damage(snapshot), card_type=snapshot.card_type,
        instance_id=ref.instance_id, can_attack=ref.can_attack, attacks_remaining=2 if "Windfury" in tags else 1,
        deathrattle_enemy_hero_damage=int(death_damage.group(1)) if death_damage else 0,
        deathrattle_draw=int(deathrattle.startswith("抽一张牌")),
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
