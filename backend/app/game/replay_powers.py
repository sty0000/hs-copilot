"""One-step replay checks for unmodified Lesser Heal and Dagger Mastery."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from hearthstone.enums import BlockType, CardType, GameTag as T, Zone
from hslog import packets

from .powerlog import initial_tags
from .replay_plays import TRANSFORM_TAGS

if TYPE_CHECKING:
    from .engine import GameState
    from .replay_diff import Entity, Snapshot


LESSER_HEAL = {"HERO_09dbp", "HERO_09blhp"}
DAGGER = "HERO_03bp"
MODIFIERS = {
    T.HERO_POWER_DISABLED, T.HERO_POWER_DOUBLE, T.TAG_HERO_POWER_DOUBLE, T.CARD_COSTS_HEALTH,
    T.HEALING_DOES_DAMAGE, T.ALL_HEALING_DOUBLE, T.CURRENT_HEALING_POWER, T.CANT_HEAL,
    T.ALL_TARGETS_RANDOM, T.HEROPOWER_ADDITIONAL_ACTIVATIONS, T.HEROPOWER_UNLIMITED_USES,
    T.OUTGOING_HEALING_CAP, T.OUTGOING_HEALING_ADJUSTMENT, T.OUTGOING_HEALING_MULTIPLIER,
}
TARGET_RESTRICTIONS = {
    T.CANT_BE_TARGETED, T.CANT_BE_TARGETED_BY_HERO_POWERS, T.CANT_BE_TARGETED_BY_ABILITIES,
    T.CANT_BE_HEALED, T.ELUSIVE, T.UNTOUCHABLE, T.OVERHEAL, T.INCOMING_HEALING_MULTIPLIER,
    T.INCOMING_HEALING_ADJUSTMENT, T.INCOMING_HEALING_CAP,
}


@dataclass(frozen=True)
class PowerStep:
    owner: int
    target: int  # Only Dagger Mastery has no target.
    legal: bool = True

    def resolve(self, state: GameState, pre: Snapshot) -> None:
        state.mana -= 2
        state.hero_power_available = False
        if not self.target:
            state.hero_weapon_attack, state.hero_weapon_durability = 1, 2
            return
        recipient = pre.entities[self.target]
        healed = min(recipient.tag(T.HEALTH), recipient.hp + 2)
        friendly = recipient.owner == self.owner
        if recipient.kind == CardType.MINION:
            board = state.board if friendly else state.opponent_board
            next(card for card in board if card.card_id == str(self.target)).health = healed
        elif friendly:
            state.hero_health = healed
        else:
            state.opponent_health = healed


def _plain_dagger(weapon: Entity) -> bool:
    # Some logs use HEALTH for a weapon's maximum durability.
    durability = {weapon.tag(tag) for tag in (T.HEALTH, T.DURABILITY) if tag in weapon.tags}
    return (weapon.card_id == "CS2_082" and weapon.kind == CardType.WEAPON
            and len(durability) == 1
            and not any(weapon.tag(t) for t in (T.DEATHRATTLE, T.AURA, T.TRIGGER_VISUAL, T.POISONOUS,
                                              T.WINDFURY, T.LIFESTEAL, T.COPIED_FROM_ENTITY_ID, *TRANSFORM_TAGS)))


def _weapon_ids(pre: Snapshot, post: Snapshot, actor: Entity) -> tuple[int, int] | None:
    """Bind only the public identity of the created dagger. Compare stats separately."""
    fresh = post.entities.keys() - pre.entities.keys()
    equipped = [e for e in pre.zone(actor.owner, Zone.PLAY) if e.kind == CardType.WEAPON]
    if len(fresh) != 1 or len(equipped) > 1:
        return None
    weapon = post.entities[next(iter(fresh))]
    if (not _plain_dagger(weapon) or weapon.zone != Zone.PLAY or weapon.owner != actor.owner
            or weapon.tag(T.CREATOR) != actor.eid or T.ATK not in weapon.tags or weapon.tag(T.DAMAGE)):
        return None
    if not equipped:
        return weapon.eid, 0
    old = equipped[0]
    end = post.entities.get(old.eid)
    if (not _plain_dagger(old) or old.tag(T.ATK) != 1 or old.tags.get(T.DURABILITY, old.tag(T.HEALTH)) != 2
            or old.tag(T.DAMAGE) not in (0, 1) or not end or end.zone != Zone.GRAVEYARD
            or any(e.kind == CardType.ENCHANTMENT and e.zone == Zone.PLAY and e.tag(T.ATTACHED) == old.eid
                   for e in pre.entities.values())):
        return None
    return weapon.eid, old.eid


def power_step(block, pre: Snapshot, post: Snapshot) -> PowerStep | None:
    from .replay_diff import _id, _mechanic, _nested

    actor = pre.entities.get(_id(block.entity))
    if (not actor or actor.kind != CardType.HERO_POWER or actor.zone != Zone.PLAY
            or actor.card_id not in LESSER_HEAL | {DAGGER} or actor.tag(T.COST) != 2
            or actor.tag(T.EXHAUSTED) or actor.tag(T.CANT_TARGET) or _mechanic(actor)
            or block.type != BlockType.PLAY or not block.ended or getattr(block, "implicit_end", False)):
        return None
    player, hero = pre.player(actor.owner), pre.hero(actor.owner)
    if (not player or not hero or not player.tag(T.CURRENT_PLAYER) or player.mana < 2
            or any(e.tag(t) for e in (player, hero, actor) for t in MODIFIERS)):
        return None
    target = _id(block.target)
    new = old = 0
    if actor.card_id == DAGGER:
        ids = _weapon_ids(pre, post, actor)
        if target or not ids:
            return None
        new, old = ids
    else:
        unit = pre.entities.get(target)
        if (not unit or unit.zone != Zone.PLAY or unit.kind not in (CardType.HERO, CardType.MINION)
                or not pre.player(unit.owner) or unit.hp <= 0 or unit.tag(T.DAMAGE) < 0 or _mechanic(unit)
                or (unit.kind == CardType.HERO and pre.hero(unit.owner) != unit)
                or (unit.owner != actor.owner and unit.tag(T.CANT_BE_TARGETED_BY_OPPONENTS))
                or any(unit.tag(t) for t in TARGET_RESTRICTIONS) or pre.entities.keys() != post.entities.keys()):
            return None

    # A supported step has one direct POWER, a single creation for the dagger,
    # and optionally a DEATHS block retiring an old dagger. No nested triggers.
    power = None
    created = retired = healed = False
    for item in _nested(block):
        if isinstance(item, packets.MetaData):
            continue
        if isinstance(item, packets.Block):
            if not item.ended or getattr(item, "implicit_end", False):
                return None
            if (item.type == BlockType.POWER and item in block.packets and _id(item.entity) == actor.eid
                    and power is None and _id(item.target) in (0, target)):
                power = item
            elif item.type == BlockType.DEATHS and old and not retired:
                retired = True
            else:
                return None
            continue
        if isinstance(item, packets.FullEntity):
            tags = initial_tags(item)
            if (not new or created or not power or item not in power.packets or _id(item.entity) != new
                    or item.card_id != "CS2_082" or tags.get(T.CREATOR) != actor.eid
                    or tags.get(T.CONTROLLER) != actor.owner or tags.get(T.CARDTYPE) != CardType.WEAPON
                    or tags.get(T.ZONE) not in (Zone.SETASIDE, Zone.PLAY)):
                return None
            created = True
            continue
        if not isinstance(item, packets.TagChange):
            return None
        eid, tag = _id(item.entity), item.tag
        before = pre.entities.get(eid)
        if before and before.zone in (Zone.HAND, Zone.DECK, Zone.SECRET):
            return None
        if tag == T.ZONE:
            if not ((new and eid == new and created and item.value == Zone.PLAY)
                    or (old and eid == old and item.value == Zone.GRAVEYARD)):
                return None
        elif tag == T.DAMAGE:
            if old and eid == old:
                continue
            if (not target or eid != target or not power or item not in power.packets
                    or healed or item.value > unit.tag(T.DAMAGE)):
                return None
            healed = True
        elif tag == T.ATK and new and eid == hero.eid and item.value == 1:
            continue
        elif tag == T.EXHAUSTED and eid == actor.eid and item.value == 1:
            continue
        elif tag in MODIFIERS | TARGET_RESTRICTIONS | TRANSFORM_TAGS or tag in (
            T.CONTROLLER, T.CARDTYPE, T.CREATOR, T.COPIED_FROM_ENTITY_ID, T.ATK, T.HEALTH, T.COST,
            T.DURABILITY, T.ARMOR, T.AURA, T.ATTACHED, T.DEATHRATTLE, T.SILENCED, T.EXHAUSTED,
        ):
            return None
    if not power or bool(new) != created or bool(old) != retired:
        return None
    return PowerStep(actor.owner, target)
