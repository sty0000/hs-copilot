"""Small, non-damaging PLAY rules for independent one-step replay checks."""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from hearthstone.enums import CardType, GameTag as T, Zone

from .engine import Card

if TYPE_CHECKING:
    from .replay_diff import Entity, Snapshot


@dataclass(frozen=True)
class Summon:
    card_id: str
    attack: int
    health: int


@dataclass(frozen=True)
class FixedPlay:
    token: Summon | None = None
    enchantment: str = ""
    draw: bool = False
    weapon_attack: int = 0
    weapon_id: int | None = None

    def resolve(self, board: list[Card], source: int, target: int) -> None:
        """Apply only the extra effect, after the engine has played the card."""
        if self.token:
            index = next(i for i, unit in enumerate(board) if unit.card_id == str(source))
            board.insert(index + 1, Card("summon", self.token.card_id, attack=self.token.attack,
                                         health=self.token.health, card_type="MINION",
                                         can_attack=False, attacks_remaining=0))
        if self.enchantment and not self.weapon_attack:
            unit = next(unit for unit in board if unit.card_id == str(target))
            unit.health += 2


DRAGONLING = FixedPlay(token=Summon("EX1_025t", 2, 1))
BOAR = FixedPlay(token=Summon("CS2_boar", 1, 1))
SIDEKICK = FixedPlay(enchantment="ULD_191e")
SHIELD = FixedPlay(enchantment="CS2_004e", draw=True)
POISON = FixedPlay(enchantment="CS2_074e", weapon_attack=2)
GENERATORS = {
    "EX1_025": DRAGONLING, "CS2_196": BOAR, "ULD_191": SIDEKICK, "CORE_ULD_191": SIDEKICK,
    "CS2_004": SHIELD, "CORE_CS2_004": SHIELD,
    "CS2_074": POISON,
}
# These minions have no immediate play effect. Their later deaths stay outside
# this rule, including random and hand-dependent deathrattles.
DEFERRED_DEATHRATTLES = {"CORE_EX1_096", "CORE_BAR_310", "CORE_ICC_214", "WON_340", "TIME_850"}
PLAIN_MINIONS = {"CS2_172", "CS2_131", "CS1_042"}
TRANSFORM_TAGS = {T.TRANSFORMED_FROM_CARD, T.PENDING_TRANSFORM_TO_CARD, T.TRANSFORM,
                  T.TIMES_BEEN_TRANSFORMED, T.REAL_TIME_TRANSFORM}


def fixed_play(pre: Snapshot, actor: Entity | None, target: int, position: int | None) -> FixedPlay | None:
    """Select a rule using only public inputs, before inspecting any created entity."""
    if not actor or actor.zone != Zone.HAND or T.COST not in actor.tags or actor.tag(T.COST) < 0:
        return None
    rule = GENERATORS.get(actor.card_id)
    if not rule and actor.card_id not in DEFERRED_DEATHRATTLES | PLAIN_MINIONS:
        return None
    if any(actor.tag(t) for t in (T.COMBO, T.AURA, T.TRIGGER_VISUAL, T.SPELLBURST, T.SILENCED,
                                  T.CANT_TARGET, T.ALL_TARGETS_RANDOM, *TRANSFORM_TAGS)):
        return None
    board = pre.board(actor.owner)
    if bool(actor.tag(T.DEATHRATTLE)) != (actor.card_id in DEFERRED_DEATHRATTLES):
        return None
    summons = rule is not None and rule.token is not None
    if bool(actor.tag(T.BATTLECRY)) != (summons or rule == SIDEKICK):
        return None
    if rule == BOAR and (actor.tag(T.COST), actor.tag(T.ATK), actor.tag(T.HEALTH)) != (3, 2, 3):
        return None
    if rule in (SHIELD, POISON):
        if actor.kind != CardType.SPELL or (rule == SHIELD and not pre.zone(actor.owner, Zone.DECK)):
            return None
        # Spell triggers may kill a minion before the step is over.
        if any(e.card_id in {"NEW1_020", "CORE_NEW1_020"} or e.tag(T.SPELLBURST) for e in board):
            return None
        if rule == POISON:
            player, hero = pre.player(actor.owner), pre.hero(actor.owner)
            weapons = [e for e in pre.zone(actor.owner, Zone.PLAY) if e.kind == CardType.WEAPON]
            if (target or actor.tag(T.COST) != 1 or len(weapons) != 1 or not hero or not player
                    or hero.owner != actor.owner or hero.kind != CardType.HERO or hero.zone != Zone.PLAY
                    or player.tag(T.CURRENT_PLAYER) != 1 or player.mana < 1
                    or any(pre.entities[eid].tag(T.CURRENT_PLAYER) for eid in pre.players if eid != player.eid)):
                return None
            weapon, = weapons
            attack, durability = pre.weapon(actor.owner)
            maxima = {weapon.tag(t) for t in (T.HEALTH, T.DURABILITY) if t in weapon.tags}
            # Only the unmodified dagger. No inferred attack, copied weapon,
            # other attachment, or unrelated hero attack bonus.
            if (weapon.card_id != "CS2_082" or attack != 1 or durability not in (1, 2)
                    or maxima != {2}
                    or hero.tag(T.ATK) != attack or weapon.keywords
                    or any(weapon.tag(t) for t in (T.TRIGGER_VISUAL, T.AURA, T.COPIED_FROM_ENTITY_ID,
                                                    *TRANSFORM_TAGS))
                    or any(e.tag(T.ATTACHED) == weapon.eid and e.zone == Zone.PLAY for e in pre.entities.values())):
                return None
            return replace(rule, weapon_id=weapon.eid)
    else:
        if actor.kind != CardType.MINION or T.ATK not in actor.tags or actor.tag(T.ATK) < 0 or actor.hp <= 0:
            return None
        if (position is None and board) or (position is not None and not 0 <= position <= len(board)):
            return None
        if len(board) + 1 + int(summons) > 7:
            return None
    if rule and rule.enchantment:
        unit = next((e for e in board if e.eid == target), None)
        if not unit or unit.hp <= 0 or T.ATK not in unit.tags:
            return None
        restricted = ((T.CANT_BE_TARGETED_BY_SPELLS, T.ELUSIVE) if rule == SHIELD
                      else (T.CANT_BE_TARGETED_BY_BATTLECRIES,))
        if any(unit.tag(t) for t in (T.CANT_BE_TARGETED, T.UNTOUCHABLE, *restricted)):
            return None
    elif target:
        return None
    return rule or FixedPlay()
