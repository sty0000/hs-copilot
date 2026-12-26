"""Hand-authored public positions, separate from the classic puzzle corpus.

Solutions count ordered action sequences ending at the first lethal hit.
The proxy spells retain their synthetic effects so the same moves can be
checked on an exact copy. Only the public spell descriptions go to Gate 3.
"""
from dataclasses import dataclass

from app.game.engine import Card, CardCoverage, GameState


@dataclass(frozen=True)
class Case:
    case_id: str
    group: str
    split: str
    mechanism: str
    state: GameState
    goal: str
    solutions: int
    texts: dict[str, str]


def _unit(name: str, attack: int, health: int, *tags: str, **fields) -> Card:
    card = Card("unit_" + name, name, attack=attack, health=health, tags=set(tags),
                card_type="MINION", **fields)
    # public_scene includes names and tags but omits numeric keyword effects.
    if card.spell_damage:
        card.name += f" (Spell Damage +{card.spell_damage})"
    if card.deathrattle_enemy_hero_damage:
        card.name += f" (Deathrattle: Deal {card.deathrattle_enemy_hero_damage} damage to the enemy hero)"
    return card


def _spell(name: str, text: str, effect: str, **fields) -> tuple[Card, str]:
    # Names are visible in both arms. Avoid spelling out a damage, buff
    # or healing magnitude in the arm without the synthetic card text.
    name = {
        "Ember1": "Linen", "Ember2": "Ivory", "Ember3": "Azure", "Ember4": "Iris", "Ember5": "Sable",
        "Spring2": "Jade", "Spring3": "Indigo", "Sun1": "Ochre", "Sun2": "Lilac", "Sun3": "Slate",
        "Tide2": "Silver", "Tide3": "Gold", "Mist": "Ashen", "Snow": "Amber",
    }[name]
    card = Card("spell_" + name, name, cost=1, card_type="SPELL", is_spell=True,
                effects={effect}, coverage=CardCoverage.PARTIAL_PROXY, **fields)
    return card, f"{name} | {text} | 1 | SPELL"


def _burn(n: int) -> tuple[Card, str]:
    return _spell(f"Ember{n}", f"Deal {n} damage.", "direct_damage", damage=n)


def _heal(n: int) -> tuple[Card, str]:
    return _spell(f"Spring{n}", f"Restore {n} Health to your hero.", "heal", damage=n)


def _buff(n: int) -> tuple[Card, str]:
    return _spell(f"Sun{n}", f"Give a friendly minion +{n} Attack.", "buff", buff_attack=n)


def _wave(n: int) -> tuple[Card, str]:
    return _spell(f"Tide{n}", f"Deal {n} damage to all enemy minions.", "aoe", damage=n)


def _remove() -> tuple[Card, str]:
    return _spell("Mist", "Destroy an enemy minion.", "single_removal")


def _case(case_id: str, group: str, split: str, mechanism: str, goal: str, solutions: int,
          *, spells=(), **position) -> Case:
    # Each spell costs the sole available mana crystal. No draw effects.
    state = GameState(mana=1, hand=[card for card, _ in spells], **position)
    return Case(case_id, group, split, mechanism, state, goal, solutions,
                {card.card_id: text for card, text in spells})


def cases() -> list[Case]:
    result = [
        _case("d01", "arch", "dev", "taunt", "lethal", 1,
              opponent_health=4, board=[_unit("Reed", 1, 1), _unit("Oak", 4, 4)],
              opponent_board=[_unit("Arch", 0, 1, "Taunt")]),
    ]
    for key, life, goal, count in [("d02", 5, "lethal", 2), ("d03", 6, "impossible", 0)]:
        result.append(_case(key, "meadow", "dev", "attack_order", goal, count,
                            opponent_health=life, board=[_unit("Finch", 2, 1), _unit("Lark", 3, 2)]))
    result.extend([
        _case("d04", "hill", "dev", "burn", "lethal", 1,
              opponent_health=3, opponent_board=[_unit("Hill", 8, 3, "Taunt")],
              spells=[_burn(3)]),
        _case("d05", "grove", "dev", "buff", "lethal", 1,
              opponent_health=5, board=[_unit("Pine", 2, 4)],
              opponent_board=[_unit("Bell", 6, 2)], spells=[_burn(2), _buff(3)]),
        _case("d06", "trail", "dev", "mixed_damage", "lethal", 2,
              opponent_health=6, board=[_unit("Stag", 4, 3)],
              opponent_board=[_unit("Elm", 5, 5)], spells=[_burn(2)]),
        _case("d07", "shore", "dev", "target", "survive", 0,
              hero_health=3, opponent_board=[_unit("Gull", 3, 3)], spells=[_burn(3)]),
        _case("d08", "reef", "dev", "healing", "survive", 0,
              hero_health=2, opponent_board=[_unit("Coral", 3, 4)], spells=[_burn(3), _heal(2)]),
        _case("d09", "vale", "dev", "target", "survive", 0,
              hero_health=5, opponent_board=[_unit("Willow", 5, 2), _unit("Vine", 4, 2)],
              spells=[_burn(2)]),

        _case("a01", "dunes", "holdout-a", "poison", "lethal", 1,
              opponent_health=5, board=[_unit("Viper", 1, 1, "Poisonous"), _unit("Sand", 5, 4)],
              opponent_board=[_unit("Dune", 2, 8, "Taunt")]),
    ])
    for key, armor, goal, count in [("a02", 1, "lethal", 2), ("a03", 2, "impossible", 0)]:
        result.append(_case(key, "forge", "holdout-a", "weapon", goal, count,
                            opponent_health=5, opponent_armor=armor, board=[_unit("Iron", 4, 2)],
                            hero_weapon_attack=2, hero_weapon_durability=1))
    result.extend([
        _case("a04", "harbor", "holdout-a", "removal", "lethal", 1,
              opponent_health=6, board=[_unit("Anchor", 6, 2)],
              opponent_board=[_unit("Dock", 2, 7, "Taunt"), _unit("Boat", 8, 2)],
              spells=[_remove()]),
        _case("a05", "marsh", "holdout-a", "area_damage", "lethal", 1,
              opponent_health=5, board=[_unit("Crane", 5, 3)],
              opponent_board=[_unit("Rushes", 1, 1, "Taunt"), _unit("Moss", 2, 2, "Taunt")],
              spells=[_wave(2), _burn(3)]),
        _case("a06", "cloud", "holdout-a", "windfury_buff", "lethal", 1,
              opponent_health=8, board=[_unit("Kite", 2, 1, "Windfury", attacks_remaining=2)],
              spells=[_buff(2), _burn(3)]),
        _case("a07", "bay", "holdout-a", "area_damage", "survive", 0,
              hero_health=2, opponent_board=[_unit("Skate", 3, 1), _unit("Ray", 2, 2)],
              spells=[_remove(), _wave(2)]),
        _case("a08", "mine", "holdout-a", "armor", "survive", 0,
              hero_health=2, hero_armor=2, opponent_board=[_unit("Flint", 4, 7), _unit("Rock", 3, 1)],
              spells=[_remove(), _heal(3)]),
        _case("a09", "gate", "holdout-a", "weapon_trade", "survive", 0,
              hero_health=3, hero_weapon_attack=2, hero_weapon_durability=1,
              opponent_board=[_unit("Tin", 4, 2)], spells=[_heal(2), _burn(1)]),

        _case("b01", "tower", "holdout-b", "shield", "lethal", 1,
              opponent_health=4, board=[_unit("Swift", 1, 2, "Windfury", attacks_remaining=2),
                                        _unit("Cloud", 4, 4)],
              opponent_board=[_unit("Tower", 0, 1, "Taunt", "Divine Shield")]),
    ])
    for key, life, goal, count in [("b02", 4, "lethal", 2), ("b03", 5, "impossible", 0)]:
        result.append(_case(key, "sunset", "holdout-b", "hero_power", goal, count,
                            opponent_health=life, hero_power_available=True, hero_power_cost=1,
                            hero_power_damage=1, board=[_unit("Dusk", 3, 3)]))
    result.extend([
        _case("b04", "glade", "holdout-b", "spell_damage", "lethal", 1,
              opponent_health=4, board=[_unit("Glow", 0, 2, spell_damage=1)],
              opponent_board=[_unit("Ash", 7, 4)], spells=[_burn(3), _wave(3)]),
        _case("b05", "cliff", "holdout-b", "deathrattle", "lethal", 1,
              opponent_health=4,
              board=[_unit("Quartz", 0, 1, "Deathrattle", deathrattle_enemy_hero_damage=4)],
              opponent_board=[_unit("Slope", 6, 1)], spells=[_burn(1)]),
        _case("b06", "pool", "holdout-b", "power_or_spell", "lethal", 2,
              opponent_health=4, hero_power_available=True, hero_power_cost=1, hero_power_damage=2,
              board=[_unit("Ripple", 3, 2)], opponent_board=[_unit("Pool", 3, 1, "Taunt")],
              spells=[_burn(4)]),
        _case("b07", "ice", "holdout-b", "lifesteal", "survive", 0,
              hero_health=2, opponent_board=[_unit("Frost", 4, 8)],
              spells=[_spell("Snow", "Lifesteal. Deal 3 damage.", "direct_damage",
                             damage=3, tags={"Lifesteal"}), _burn(5)]),
        _case("b08", "drift", "holdout-b", "buff_trade", "survive", 0,
              hero_health=2, board=[_unit("Drift", 2, 2)], opponent_board=[_unit("Bank", 5, 5)],
              spells=[_buff(3), _heal(3)]),
        _case("b09", "hollow", "holdout-b", "spell_damage", "survive", 0,
              hero_health=3, board=[_unit("Pearl", 0, 3, spell_damage=2)],
              opponent_board=[_unit("Shell", 4, 4), _unit("Pebble", 2, 6)],
              spells=[_burn(2), _heal(3)]),
    ])
    return result
