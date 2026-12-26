"""Offline, one-step verification of the GameState stream of a Hearthstone Power.log."""
from __future__ import annotations

from collections import Counter
from copy import copy
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Iterable, Mapping

from hearthstone.enums import BlockType, CardType, GameTag as T, State, Step, Zone
from hslog import packets
from hslog.exceptions import ExporterError, MissingPlayerData
from hslog.export import EntityTreeExporter
from hslog.parser import LogParser
from hslog.player import PlayerReference, coerce_to_entity_id

from .engine import Action, Card, GameState, advance_turn, apply_action, legal_actions
from .powerlog import KEYWORDS, LOG_RECORD, PARSE_ERRORS, initial_tags
from .replay_plays import DEFERRED_DEATHRATTLES, GENERATORS, TRANSFORM_TAGS, FixedPlay, fixed_play
from .replay_powers import PowerStep, power_step


class OutOfScopeReason(str, Enum):
    TURN = "turn_transition"
    INCOMPLETE = "incomplete_block"
    MISSING = "incomplete_state"
    HIDDEN = "unrevealed_card"
    DRAW = "unobserved_draw"
    SECRET = "secret"
    WEAPON = "weapon"
    TITAN = "titan"
    STARSHIP = "starship"
    LOCATION = "location"
    ENCHANTMENT = "aura_or_enchantment"
    GENERATED = "generated_or_transformed"
    TRIGGER = "unsupported_trigger"
    POSITION = "unknown_placement"
    CAP = "nonstandard_mana_cap"
    OVERLOAD = "overload"
    KEYWORD = "unsupported_keyword"
    DEATHRATTLE = "unsupported_deathrattle"
    CARD = "unsupported_card"
    TARGET = "unsupported_target"
    FORMAT = "unsupported_format"


Reason = OutOfScopeReason
ACTIONS = {BlockType.ATTACK, BlockType.PLAY, BlockType.FATIGUE}
# Small, explicit effects from the classic rules subset. Never infer damage or
# cost from the actual outcome of the block being checked.
SPELLS = {
    "CORE_CS1_130": (1, 3, {"direct_damage", "minion_only"}),
    "CS2_029": (4, 6, {"direct_damage"}), "CS1_130": (1, 3, {"direct_damage", "minion_only"}),
    "CS2_057": (3, 4, {"direct_damage", "minion_only"}), "EX1_400": (1, 1, {"aoe", "aoe_all_minions"}),
    "CS2_093": (3, 2, {"aoe", "aoe_enemies"}), "CS2_087": (1, 0, {"buff"}),
}
DRAW_MINION = "CS2_147"
DRAW_ON_DEATH = {"EX1_012", "EX1_096"}
DEATHRATTLES = DRAW_ON_DEATH | {"EX1_029"}
# Permanent stat-only enchantments. These deltas bound the visible totals,
# never add them to the stats already recorded on the minion.
STATIC_BUFFS = {
    "ICC_210e": (1, 1), "RLK_814e": (1, 1),
    "CS2_004e": (0, 2), "ULD_191e": (0, 2), "CS2_087e": (3, 0),
    "BE_013t2e1": (2, 2), "BE_013t2e2": (8, 8),
}
BUFF_METADATA = {
    T.ZONE, T.ATTACHED, T.CONTROLLER, T.CARDTYPE, T.CLASS, T.ENTITY_ID, T.PREMIUM,
    T.CREATOR, T.CREATOR_DBID, T.SPAWN_TIME_COUNT,
}
UNSUPPORTED_KEYWORDS = (T.REBORN, T.IMMUNE, T.DORMANT, T.STEALTH, T.MEGA_WINDFURY)
DEATHRATTLE_TAGS = (T.DEATHRATTLE, T.COPY_DEATHRATTLE, T.PLAYER_DEATHRATTLE, T.SECRET_DEATHRATTLE)
TURN_REFRESH = {T.EXHAUSTED, T.NUM_TURNS_IN_PLAY, T.NUM_ATTACKS_THIS_TURN}
BASE_TAGS = {*KEYWORDS, *TRANSFORM_TAGS, T.COMBO, T.CARDTYPE, T.COST, T.ATK, T.HEALTH, T.CONTROLLER,
             T.TRIGGER_VISUAL, T.SPELLBURST, T.SILENCED, T.CANT_TARGET, T.ALL_TARGETS_RANDOM,
             T.SECRET, T.TITAN, T.STARSHIP, T.STARSHIP_PIECE, T.AURA}
# Unbound player references occur in reconnect logs. Never guess a player for
# mana, fatigue, hero or turn changes. Count non-projected counters and
# unknown numeric tags (no GameTag mapping in the installed card library).
ANONYMOUS_COUNTERS = {
    T.NUM_MINIONS_PLAYER_KILLED_THIS_TURN, T.NUM_FRIENDLY_MINIONS_THAT_DIED_THIS_TURN,
    T.NUM_FRIENDLY_MINIONS_THAT_DIED_THIS_GAME, T.CORPSES, T.DAMAGE_DEALT_TO_HERO_LAST_TURN,
    T.PLAYSTATE, T.AMOUNT_HEALED_THIS_GAME,
}


@dataclass(frozen=True)
class Entity:
    eid: int
    card_id: str
    owner: int
    tags: Mapping[int, int]

    def tag(self, key: T) -> int:
        return self.tags.get(key, 0)

    @property
    def zone(self):
        return self.tag(T.ZONE)

    @property
    def kind(self):
        return self.tag(T.CARDTYPE)

    @property
    def hp(self) -> int:
        return self.tag(T.HEALTH) - self.tag(T.DAMAGE)

    @property
    def position(self) -> int:
        return max(0, self.tag(T.ZONE_POSITION) - 1)

    @property
    def keywords(self) -> set[str]:
        return {name for key, name in KEYWORDS.items() if self.tag(key)}

    @property
    def mana(self) -> int:
        return max(0, self.tag(T.RESOURCES) + self.tag(T.TEMP_RESOURCES)
                   - self.tag(T.RESOURCES_USED) - self.tag(T.OVERLOAD_LOCKED))


@dataclass(frozen=True)
class Snapshot:
    entities: Mapping[int, Entity]
    players: tuple[int, ...]
    turn: int

    def player(self, owner: int) -> Entity | None:
        return next((self.entities[e] for e in self.players if self.entities[e].owner == owner), None)

    def hero(self, owner: int) -> Entity | None:
        player = self.player(owner)
        if player and player.tag(T.HERO_ENTITY):
            return self.entities.get(player.tag(T.HERO_ENTITY))
        return next((e for e in self.zone(owner, Zone.PLAY) if e.kind == CardType.HERO), None)

    def zone(self, owner: int, zone: Zone) -> list[Entity]:
        return [e for e in self.entities.values() if e.owner == owner and e.zone == zone]

    def board(self, owner: int) -> list[Entity]:
        units = [e for e in self.zone(owner, Zone.PLAY) if e.kind == CardType.MINION]
        return sorted(units, key=lambda e: (e.position, e.eid))

    def graveyard(self) -> set[int]:
        return {e.eid for e in self.entities.values() if e.kind == CardType.MINION and e.zone == Zone.GRAVEYARD}

    def weapon(self, owner: int) -> tuple[int, int]:
        for e in self.zone(owner, Zone.PLAY):
            if e.kind == CardType.WEAPON:
                durability = e.tags.get(T.DURABILITY, e.tag(T.HEALTH)) - e.tag(T.DAMAGE)
                return e.tag(T.ATK), durability
        return 0, 0


@dataclass(frozen=True)
class OutcomeTape:
    """Only observed deck-to-hand draws, in reveal order. No future deck information."""
    draws: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True)
class _Skip:
    """The existing scope decision and a fixed, non-identifying diagnostic code."""
    reason: Reason
    detail: str


@dataclass(frozen=True)
class Checkpoint:
    game: int
    packet: int
    kind: str
    source: int
    target: int
    pre: Snapshot
    post: Snapshot
    tape: OutcomeTape = OutcomeTape()
    reason: Reason | None = None
    position: int | None = None
    reason_detail: str | None = None
    play: FixedPlay | None = None
    created: int | None = None
    power: PowerStep | None = None
    opponent_draw: bool = False
    smite_damage: int | None = None


def _id(ref) -> int:
    if isinstance(ref, PlayerReference) and ref.entity_id is None:
        return 0
    return coerce_to_entity_id(ref) or 0


def _nested(block):
    for child in block.packets:
        yield child
        if isinstance(child, (packets.Block, packets.SubSpell)):
            yield from _nested(child)


def _resolution_end(root, start):
    """A client can emit DEATHS/TRIGGER as siblings, separated by bookkeeping."""
    end = start
    for i in range(start, len(root)):
        item = root[i]
        if isinstance(item, packets.Block) and item.type in (BlockType.DEATHS, BlockType.TRIGGER):
            if any(isinstance(p, packets.TagChange) and p.tag in (T.TURN, T.CURRENT_PLAYER, T.STEP)
                   for p in _nested(item)):
                break
            end = i + 1
        elif isinstance(item, packets.TagChange):
            if item.tag in (T.TURN, T.CURRENT_PLAYER, T.STEP, T.NEXT_STEP, T.NUM_OPTIONS_PLAYED_THIS_TURN,
                            T.CARD_TARGET, T.PLAYSTATE):
                break
        elif not isinstance(item, packets.MetaData):
            break
    return end


def _has_deathrattle(entity) -> bool:
    # Both public hslog entities and frozen snapshots may omit the keyword.
    return (getattr(entity, "card_id", "") in DEATHRATTLES | DEFERRED_DEATHRATTLES
            or any(entity.tags.get(t) for t in DEATHRATTLE_TAGS))


class ShadowExporter(EntityTreeExporter):
    """Let hslog own ground truth. Engine predictions never mutate the next pre-state."""

    def __init__(self, packet_tree, game_number=1, *, check=None):
        super().__init__(packet_tree)
        self.check = check
        self.game_number = game_number
        self.checkpoints: list[Checkpoint] = []
        self.depth = 0
        self.action_open = False
        self.complete_blocks = True
        self.pending_turn = None
        self.position = None
        self.reveals = []
        self.anonymous_tags = Counter()

    def export(self):
        root = self.packet_tree.packets
        i = 0
        while i < len(root):
            if self.check:
                self.check()
            item = root[i]
            i += 1
            if isinstance(item, packets.Block) and item.type in ACTIONS:
                end = _resolution_end(root, i)
                if end > i:
                    item = copy(item)
                    item.packets = [*item.packets, *root[i:end]]
                    i = end
            self.export_packet(item)
        self.flush()
        return self

    def snapshot(self) -> Snapshot:
        # Copy tag dictionaries too: hslog changes them in place on every packet.
        if self.check:
            self.check(sum(1 for _ in self.game.entities))
        entities = {
            e.id: Entity(e.id, getattr(e, "card_id", "") or "",
                         getattr(e, "player_id", e.tags.get(T.CONTROLLER, 0)),
                         MappingProxyType(dict(e.tags)))
            for e in self.game.entities
        }
        return Snapshot(MappingProxyType(entities), tuple(p.id for p in self.game.players),
                        self.game.tags.get(T.TURN, 0))

    def _start_step(self, pre, source=0, target=0):
        self.reveals = []
        self.initial_entities = pre.entities
        self.participants = {source, target} - {0}
        self.step_players = pre.players
        self.aura_sources = {e.eid for e in pre.entities.values()
                             if e.zone == Zone.PLAY and e.card_id == "BOT_039" and e.tag(T.AURA)}
        self.effect_skip = None

    def _observe_effect(self, entity, tag):
        # Observe the zone at this event. A temporary effect can be absent from
        # both snapshots, or start after a previously hidden card entered play.
        if not (self.pending_turn or self.action_open) or not entity or self.effect_skip:
            return
        tags = entity.tags
        if entity.id in self.aura_sources:
            if self.pending_turn and tag in TURN_REFRESH:
                return
        elif tags.get(T.ZONE) != Zone.PLAY and entity.id not in self.step_players:
            return
        elif (tag in (T.ATTACHED, T.CARDTYPE, T.ZONE, None) and tags.get(T.CARDTYPE) == CardType.ENCHANTMENT
              and tags.get(T.ATTACHED) in self.participants and entity.id in self.initial_entities):
            # Fresh effects must instead pass the FULL_ENTITY check in _block_reason.
            self.effect_skip = _Skip(Reason.ENCHANTMENT, "block.enchantment_change")
            return
        elif not tags.get(T.AURA) and not (self.aura_sources and _has_deathrattle(entity)):
            return
        stage = "turn" if self.pending_turn else "block"
        self.effect_skip = _Skip(Reason.ENCHANTMENT, f"{stage}.aura_interaction")

    def _finish_turn(self):
        if self.pending_turn:
            packet_id, pre = self.pending_turn
            post = self.snapshot()
            incoming = self.incoming
            skip = self.turn_skip or self.effect_skip
            if not pre.turn or not incoming:
                skip = _Skip(Reason.TURN, "turn.transition")  # Mulligan or absent player transition.
            draws = tuple((eid, cid) for eid, cid in self.reveals if eid in pre.entities
                          and pre.entities[eid].zone == Zone.DECK and post.entities[eid].zone == Zone.HAND)
            self.checkpoints.append(Checkpoint(
                self.game_number, packet_id, "TURN", incoming, 0, pre, post, OutcomeTape(draws),
                reason=skip.reason if skip else None, reason_detail=skip.detail if skip else None,
            ))
            self.pending_turn = None

    def flush(self):
        self._finish_turn()

    def handle_options(self, packet):
        self._finish_turn()
        self.position = None
        super().handle_options(packet)

    def handle_send_option(self, packet):
        self.position = packet.position - 1 if packet.position > 0 else None
        super().handle_send_option(packet)

    def handle_tag_change(self, packet):
        if isinstance(packet.entity, PlayerReference) and not packet.entity.entity_id:
            if isinstance(packet.tag, T) and packet.tag not in ANONYMOUS_COUNTERS:
                raise MissingPlayerData("unbound player state")
            self.anonymous_tags[getattr(packet.tag, "name", str(packet.tag))] += 1
            return
        if not self.action_open and (
            (packet.tag == T.TURN and _id(packet.entity) == self.game.id)
            or packet.tag == T.CURRENT_PLAYER
        ):
            entity = self.game.find_entity_by_id(_id(packet.entity))
            if entity and entity.tags.get(packet.tag, 0) != packet.value:
                if self.pending_turn and packet.tag == T.TURN and self.game.tags.get(T.TURN, 0) != self.pending_turn[1].turn:
                    self._finish_turn()
                if not self.pending_turn:
                    self.pending_turn = (packet.packet_id, self.snapshot())
                    self.incoming = 0
                    self.turn_skip = None
                    self._start_step(self.pending_turn[1])
                    self.position = None
                if packet.tag == T.CURRENT_PLAYER and packet.value:
                    self.incoming = entity.id
        entity = super().handle_tag_change(packet)
        self._observe_effect(entity, packet.tag)
        # An auto-passed turn can have no Options or PLAY packets at all.
        if packet.tag == T.STEP and packet.value == Step.MAIN_ACTION and not self.depth:
            self._finish_turn()
        return entity

    def handle_full_entity(self, packet):
        if self.pending_turn:
            self.turn_skip = _Skip(Reason.GENERATED, "turn.full_entity")
        return super().handle_full_entity(packet)

    def handle_sub_spell(self, packet):
        if self.pending_turn:
            self.turn_skip = _Skip(Reason.TRIGGER, "turn.sub_spell")
        super().handle_sub_spell(packet)

    def handle_show_entity(self, packet):
        entity = super().handle_show_entity(packet)
        if self.action_open or self.pending_turn:
            self._observe_effect(entity, None)
            self.reveals.append((entity.id, packet.card_id))
        return entity

    def handle_hide_entity(self, packet):
        entity = super().handle_hide_entity(packet)
        entity.tag_change(T.ZONE, packet.zone)
        return entity

    def handle_block(self, packet):
        if not packet.ended or getattr(packet, "implicit_end", False):
            self.complete_blocks = False
        top = self.depth == 0 and packet.type in ACTIONS
        if top:
            self._finish_turn()
            pre = self.snapshot()
            source = _id(packet.entity)
            self._start_step(pre, source, _id(packet.target))
            self.action_open = True
        self.depth += 1
        try:
            super().handle_block(packet)  # Consume all nested POWER, DEATHS and TRIGGER packets.
        finally:
            self.depth -= 1
        if not top:
            return
        self.action_open = False
        post = self.snapshot()
        actor = pre.entities.get(source)
        draws = {}
        for eid, cid in self.reveals:
            before, after = pre.entities.get(eid), post.entities.get(eid)
            if packet.type == BlockType.PLAY and actor and source == eid and not actor.card_id:
                # Look ahead only for this entity's identity and revealed base tags.
                show = next(p for p in _nested(packet) if isinstance(p, packets.ShowEntity) and p.entity == eid)
                tags = {k: v for k, v in initial_tags(show).items() if k in BASE_TAGS}
                tags.update(actor.tags)
                actor = replace(actor, card_id=cid, tags=MappingProxyType(tags),
                                owner=actor.owner or tags.get(T.CONTROLLER, 0))
                pre = replace(pre, entities=MappingProxyType({**pre.entities, eid: actor}))
            elif before and before.zone == Zone.DECK and after and after.zone == Zone.HAND:
                draws.setdefault(eid, cid)
        target = _id(packet.target)
        play = fixed_play(pre, actor, target, self.position) if packet.type == BlockType.PLAY else None
        created = _public_creation(packet, pre, post, play) if play and (play.token or play.enchantment) else None
        power = power_step(packet, pre, post) if packet.type == BlockType.PLAY else None
        opponent_draw = _hoarder_trigger(packet, pre, post)
        skip = None if power else _block_reason(packet, pre, post, play, created, opponent_draw)
        smite_damage = None
        if (packet.type == BlockType.PLAY and actor and actor.card_id == "CORE_CS1_130"
                and not opponent_draw and not skip):
            smite_damage = _observed_smite_damage(packet, pre, target)
        skip = skip or self.effect_skip
        self.checkpoints.append(Checkpoint(
            self.game_number, packet.packet_id, BlockType(packet.type).name, source, target,
            pre, post, OutcomeTape(tuple(draws.items())), position=self.position,
            reason=skip.reason if skip else None, reason_detail=skip.detail if skip else None,
            play=play, created=created, power=power, opponent_draw=opponent_draw, smite_damage=smite_damage,
        ))
        self.position = None


def _mechanic(e: Entity) -> Reason | None:
    if e.zone == Zone.SECRET or e.tag(T.SECRET):
        return Reason.SECRET
    if e.kind == CardType.WEAPON:
        return Reason.WEAPON
    if e.kind == CardType.LOCATION:
        return Reason.LOCATION
    if e.tag(T.TITAN):
        return Reason.TITAN
    if e.tag(T.STARSHIP) or e.tag(T.STARSHIP_PIECE):
        return Reason.STARSHIP
    if e.kind == CardType.ENCHANTMENT or e.tag(T.AURA):
        return Reason.ENCHANTMENT
    if any(e.tag(t) for t in UNSUPPORTED_KEYWORDS):
        return Reason.KEYWORD
    return None


def _buff_removal_packet(item, end: Entity | None) -> bool:
    # Some logs hide the attachment in PLAY before moving it out of the game.
    # Only allow that sequence on removal. The bearer must also die (checked in scope).
    if not end or end.zone != Zone.REMOVEDFROMGAME:
        return False
    if isinstance(item, packets.HideEntity):
        return item.zone in (Zone.PLAY, Zone.REMOVEDFROMGAME)
    if isinstance(item, packets.TagChange):
        # hslog exposes 1234 as an opaque numeric tag during removal.
        return item.tag == 1234 or (item.tag == T.ZONE and item.value == Zone.REMOVEDFROMGAME)
    return False


def _stat_metadata(effect: Entity, *, marker: int = 1) -> bool:
    # Gate the opaque marker per rule. It never supplies a predicted stat.
    return all(not v or k in BUFF_METADATA or (k, v) == (1037, marker) for k, v in effect.tags.items())


def _public_creation(block, pre, post, play: FixedPlay) -> int | None:
    """Bind one fresh public ID for comparison, never copy its statistics into the prediction."""
    fresh = post.entities.keys() - pre.entities.keys()
    if len(fresh) != 1:
        return None
    eid, = fresh
    created = post.entities[eid]
    source, target = _id(block.entity), play.weapon_id or _id(block.target)
    powers = [item for item in block.packets if isinstance(item, packets.Block) and item.type == BlockType.POWER]
    if len(powers) != 1 or _id(powers[0].entity) != source:
        return None
    expected_id = play.token.card_id if play.token else play.enchantment
    if (created.zone != Zone.PLAY or created.owner != pre.entities[source].owner
            or created.tag(T.CREATOR) != source or created.card_id != expected_id):
        return None
    if play.token:
        if (created.kind != CardType.MINION or _mechanic(created) or created.tag(T.ATTACHED)
                or any(created.tag(t) for t in (T.DEATHRATTLE, T.TRIGGER_VISUAL, T.TAG_ONE_TURN_EFFECT,
                                                T.COPIED_FROM_ENTITY_ID, *TRANSFORM_TAGS))
                or T.ATK not in created.tags or not created.tag(T.HEALTH) or not created.tag(T.ZONE_POSITION)):
            return None
    elif (created.kind != CardType.ENCHANTMENT or created.tag(T.ATTACHED) != target
          or not _stat_metadata(created, marker=2 if play.weapon_id else 1)):
        return None

    full = revealed = False
    for item in _nested(block):
        if isinstance(item, (packets.FullEntity, packets.ShowEntity)) and _id(item.entity) == eid:
            if isinstance(item, packets.FullEntity):
                if full or item not in powers[0].packets:
                    return None
                full = True
            else:
                if not full or revealed:
                    return None
                revealed = True
            tags = initial_tags(item)
            if ((item.card_id and item.card_id != created.card_id)
                    or tags.get(T.COPIED_FROM_ENTITY_ID) or any(tags.get(t) for t in TRANSFORM_TAGS)
                    or tags.get(T.ZONE) not in (Zone.SETASIDE, Zone.PLAY)
                    or tags.get(T.CARDTYPE, created.kind) != created.kind
                    or tags.get(T.ATTACHED, target) != target or tags.get(T.CREATOR, source) != source
                    or tags.get(T.CONTROLLER, created.owner) != created.owner):
                return None
        elif isinstance(item, packets.HideEntity) and _id(item.entity) == eid:
            return None
        elif isinstance(item, packets.TagChange) and _id(item.entity) == eid:
            # Numeric counters accompany SETASIDE -> SHOW_ENTITY -> PLAY in hslog.
            if item.tag not in (1068, 4901) and not (item.tag == T.ZONE and item.value == Zone.PLAY):
                return None
    return eid if full else None


def _play_interaction(item, before: Entity, entering: bool) -> bool:
    """Check intermediate transitions too, even if the final board looks unchanged."""
    if isinstance(item, packets.ShowEntity):
        if not entering or item.card_id != before.card_id:
            return True
        changes = initial_tags(item)
    elif isinstance(item, packets.TagChange):
        # A revealed actor may already be a copy. Copying during play changes
        # the effect chain and cannot be treated as an inert entry.
        if item.tag == T.COPIED_FROM_ENTITY_ID:
            return True
        changes = {item.tag: item.value}
    else:
        return True  # Hiding or replacing a participant is not an inert play.
    if T.ZONE in changes and changes[T.ZONE] != Zone.PLAY:
        if not (entering and before.kind == CardType.SPELL and changes[T.ZONE] == Zone.GRAVEYARD):
            return True
    return any(t in changes and changes[t] != before.tag(t) for t in (
        T.CONTROLLER, T.CARDTYPE, T.DAMAGE, T.DEATHRATTLE, T.SILENCED, *TRANSFORM_TAGS,
    ))


def _hoarder_trigger(block, pre, post) -> bool:
    """Recognize one opposing Loot Hoarder draw without reading the drawn card."""
    source = pre.entities.get(_id(block.entity))
    target = pre.entities.get(_id(block.target))
    if (not source or not target or target.zone != Zone.PLAY
            or target.card_id not in {"CORE_EX1_096", "EX1_096"}):
        return False
    owner = target.owner
    if (owner == source.owner or target.kind != CardType.MINION
            or not target.tag(T.DEATHRATTLE) or target.tag(T.SILENCED)
            or any(target.tag(t) for t in DEATHRATTLE_TAGS[1:])
            or len(pre.zone(owner, Zone.HAND)) >= 10 or target.eid not in post.graveyard()):
        return False
    if block.type == BlockType.PLAY:
        if (source.kind != CardType.SPELL or source.card_id not in {"CS1_130", "CORE_CS1_130"}
                or any(e.card_id in {"NEW1_020", "CORE_NEW1_020"} for e in pre.board(source.owner))
                or any(target.tag(t) for t in (T.ELUSIVE, T.CANT_BE_TARGETED_BY_SPELLS, T.CANT_BE_TARGETED,
                                               T.CANT_BE_TARGETED_BY_OPPONENTS,
                                               T.CANT_BE_TARGETED_BY_ABILITIES, T.UNTOUCHABLE))):
            return False
    elif block.type != BlockType.ATTACK or source.kind != CardType.MINION or _has_deathrattle(source):
        return False
    steps = list(_nested(block))
    triggers = [p for p in steps if isinstance(p, packets.Block) and p.type == BlockType.TRIGGER]
    if (len(triggers) != 1 or _id(triggers[0].entity) != target.eid
            or not any(isinstance(p, packets.Block) and p.type == BlockType.DEATHS for p in steps)):
        return False
    # Only a single, stable DECK -> HAND transition under that trigger is evidence.
    moved = []
    died = power = False
    for item in steps:
        if item is triggers[0] and not died:
            return False
        if isinstance(item, (packets.SubSpell, packets.HideEntity, packets.ShowEntity, packets.FullEntity)):
            return False
        if isinstance(item, packets.Block):
            if item.type == BlockType.POWER:
                if power or block.type != BlockType.PLAY or _id(item.entity) != source.eid or item not in block.packets:
                    return False
                power = True
            elif item.type not in (BlockType.DEATHS, BlockType.TRIGGER):
                return False
        if not isinstance(item, packets.TagChange):
            continue
        eid = _id(item.entity)
        if item.tag in (T.CONTROLLER, T.CARDTYPE, T.SILENCED, T.COPIED_FROM_ENTITY_ID,
                        *DEATHRATTLE_TAGS, *TRANSFORM_TAGS):
            return False
        if item.tag != T.ZONE:
            continue
        if eid == target.eid:
            if died or item.value != Zone.GRAVEYARD:
                return False
            died = True
        elif eid == source.eid and item.value in (Zone.GRAVEYARD, Zone.PLAY):
            continue
        elif item.value == Zone.HAND and item in triggers[0].packets:
            moved.append(eid)
        else:
            return False
    return (power == (block.type == BlockType.PLAY) and len(moved) == 1
            and moved[0] in {e.eid for e in pre.zone(owner, Zone.DECK)}
            and moved[0] in {e.eid for e in post.zone(owner, Zone.HAND)})


def _observed_smite_damage(block, pre: Snapshot, target: int) -> int | None:
    """Retain the observed hit for comparison even if death clears DAMAGE."""
    victim = pre.entities.get(target)
    if not victim:
        return None
    hit = None
    buried = False
    for child in block.packets:
        power = isinstance(child, packets.Block) and child.type == BlockType.POWER
        steps = _nested(child) if isinstance(child, packets.Block) else (child,)
        for item in steps:
            if not isinstance(item, packets.TagChange):
                continue
            if item.tag == T.ZONE and _id(item.entity) == target and item.value == Zone.GRAVEYARD:
                buried = True
            if item.tag == T.DAMAGE:
                if _id(item.entity) != target:
                    return None
                if buried and item.value == 0 and hit is not None:
                    continue
                if hit is not None or buried or not power:
                    return None
                hit = item.value - victim.tag(T.DAMAGE)
    return hit


def _block_reason(block, pre, post, play=None, created=None, opponent_draw=False) -> _Skip | None:
    if not block.ended or getattr(block, "implicit_end", False):
        return _Skip(Reason.INCOMPLETE, "block.incomplete")
    trigger = False
    power_seen = False
    actor = pre.entities.get(_id(block.entity))
    smite = block.type == BlockType.PLAY and actor and actor.card_id == "CORE_CS1_130" and not opponent_draw
    swing = block.type == BlockType.ATTACK and actor and actor.kind == CardType.HERO
    for item in _nested(block):
        if isinstance(item, packets.Block):
            if not item.ended or getattr(item, "implicit_end", False):
                return _Skip(Reason.INCOMPLETE, "block.incomplete_child")
            if smite and item.type != BlockType.DEATHS:
                if (item.type != BlockType.POWER or _id(item.entity) != actor.eid or power_seen
                        or _id(item.target) != _id(block.target) or item not in block.packets):
                    return _Skip(Reason.TRIGGER, "block.extra_effect")
                power_seen = True
            if play:
                if power_seen or item.type != BlockType.POWER or _id(item.entity) != actor.eid:
                    return _Skip(Reason.TRIGGER, "block.extra_effect")
                power_seen = True
            if item.type in ACTIONS or item.type in (BlockType.JOUST, BlockType.GAME_RESET):
                return _Skip(Reason.TRIGGER, "block.nested_action")
            if item.type == BlockType.TRIGGER:
                source = pre.entities.get(_id(item.entity))
                if opponent_draw and _id(item.entity) == _id(block.target):
                    continue
                if swing and source and (source.eid in pre.players or source.kind == CardType.WEAPON):
                    continue  # Still inspect every child for generated cards and effects.
                if not source or source.card_id not in DEATHRATTLES | {"NEW1_020", DRAW_MINION}:
                    trigger = True
        if (play or smite) and isinstance(item, packets.SubSpell):
            return _Skip(Reason.TRIGGER, "block.extra_effect")
        if smite and isinstance(item, packets.TagChange) and item.tag in (
                T.CARDTYPE, T.CONTROLLER, T.CURRENT_PLAYER, T.SPELLPOWER, T.SILENCED, T.ATK, T.HEALTH,
                T.EXHAUSTED, T.NUM_ATTACKS_THIS_TURN, T.FROZEN, *TRANSFORM_TAGS):
            return _Skip(Reason.TRIGGER, "block.modified_smite")
        if isinstance(item, packets.ChangeEntity):
            return _Skip(Reason.GENERATED, "block.change_entity")
        if isinstance(item, packets.ShuffleDeck):
            return _Skip(Reason.GENERATED, "block.shuffle_deck")
        if isinstance(item, (packets.FullEntity, packets.ShowEntity, packets.HideEntity, packets.TagChange)):
            eid = _id(item.entity)
            if eid == created:
                continue
            before, e = pre.entities.get(eid), post.entities.get(eid)
            if play and play.weapon_id:
                if isinstance(item, packets.TagChange) and item.tag == T.CURRENT_PLAYER:
                    return _Skip(Reason.TURN, "block.changed_player")
                if before and before.kind == CardType.HERO:
                    # No refresh, freeze, exhaustion or attack consumption is
                    # part of this effect, even if later reversed in the block.
                    if (before != pre.hero(actor.owner) or not isinstance(item, packets.TagChange)
                            or (item.tag != T.ATK and (item.tag, item.value) != (479, 3))):
                        return _Skip(Reason.WEAPON, "block.changed_hero")
                    continue
            if play and play.weapon_id and eid == play.weapon_id:
                if (not isinstance(item, packets.TagChange)
                        or (item.tag not in (T.ATK, T.HEALTH, T.DURABILITY, T.DAMAGE, T.LAST_AFFECTED_BY)
                            and (item.tag, item.value) not in ((479, 3), (4741, 2)))):
                    return _Skip(Reason.WEAPON, "block.changed_weapon")
                continue
            if (play and before and (eid == actor.eid or (before.zone == Zone.PLAY and before.kind == CardType.MINION))
                    and _play_interaction(item, before, eid == actor.eid)):
                return _Skip(Reason.TRIGGER, "block.play_interaction")
            if (before and before.kind == CardType.ENCHANTMENT and before.zone == Zone.PLAY
                    and before.card_id in STATIC_BUFFS and before.tag(T.ATTACHED)
                    and before.tag(T.ATTACHED) in (_id(block.entity), _id(block.target))
                    and not _buff_removal_packet(item, e)):
                # Even a temporary reattachment must not disappear behind a final removal.
                return _Skip(Reason.ENCHANTMENT, "block.enchantment_change")
            if isinstance(item, packets.HideEntity):
                continue
            if isinstance(item, packets.FullEntity) and eid not in pre.entities:
                if e and e.zone in (Zone.PLAY, Zone.GRAVEYARD) and e.kind == CardType.ENCHANTMENT:
                    return _Skip(Reason.GENERATED, "block.new_enchantment")
                if block.type == BlockType.PLAY and actor and actor.zone == Zone.HAND:
                    played = post.entities.get(actor.eid)
                    if (played and played.zone == Zone.PLAY and played.card_id == actor.card_id
                            and played.kind == CardType.MINION and not played.tag(T.SECRET)):
                        # Only classify the publicly played source. The identity
                        # and contents of the generated hand card are irrelevant.
                        if (actor.card_id in {"CORE_EX1_193", "CORE_KAR_069"}
                                and e and e.zone == Zone.HAND and e.owner == actor.owner):
                            return _Skip(Reason.GENERATED, "block.opaque_hand_generation")
                        if actor.card_id in GENERATORS and GENERATORS[actor.card_id].token:
                            return _Skip(Reason.GENERATED, "block.unconfirmed_summon")
                return _Skip(Reason.GENERATED, "block.new_entity")
            if e and e.zone in (Zone.PLAY, Zone.SECRET, Zone.GRAVEYARD):
                if swing and e.kind == CardType.WEAPON and e.owner == actor.owner:
                    continue
                if reason := _mechanic(e):
                    return _Skip(reason, f"block.{reason.value}")
            if isinstance(item, packets.TagChange) and item.tag == T.ZONE and item.value == Zone.SECRET:
                return _Skip(Reason.SECRET, "block.secret")
    if smite and not power_seen:
        return _Skip(Reason.INCOMPLETE, "block.missing_spell_power")
    return _Skip(Reason.TRIGGER, "block.unknown_trigger") if trigger else None


def _participants(cp):
    state = cp.pre
    actor = state.entities.get(cp.source)
    owner = actor.owner if actor else 0
    if cp.kind == "FATIGUE" and not owner:
        target = state.entities.get(cp.target)
        owner = target.owner if target else next(
            (state.entities[i].owner for i in state.players if state.entities[i].tag(T.CURRENT_PLAYER)), 0)
    opponents = [state.entities[i].owner for i in state.players if state.entities[i].owner != owner]
    return owner, opponents[0] if len(opponents) == 1 else 0


def _attachment_detail(cp: Checkpoint, entity: Entity) -> str:
    if entity.tag(T.AURA):
        return "board.aura"
    attached = entity.tag(T.ATTACHED)
    if not attached:
        return "board.unbound_enchantment"
    if attached == cp.source:
        return "board.attached_to_source"
    if attached == cp.target:
        return "board.attached_to_target"
    return "board.other_attachment"


def _fixed_minion_stats(cp: Checkpoint, buff: Entity) -> bool:
    """Only project an already-applied stack on a direct combat or damage participant."""
    attached = buff.tag(T.ATTACHED)
    if buff.kind != CardType.ENCHANTMENT or buff.zone != Zone.PLAY or not attached:
        return False
    if cp.kind == "PLAY":
        actor = cp.pre.entities.get(cp.source)
        direct = actor and actor.card_id in SPELLS and "direct_damage" in SPELLS[actor.card_id][2]
        if attached != cp.target or not (direct or cp.power or (cp.play and cp.play.enchantment)):
            return False
    elif cp.kind != "ATTACK" or attached not in (cp.source, cp.target):
        return False
    unit = cp.pre.entities.get(attached)
    after = cp.post.entities.get(attached)
    if (not unit or unit.zone != Zone.PLAY or unit.kind != CardType.MINION or not unit.card_id
            or T.ATK not in unit.tags or T.HEALTH not in unit.tags or unit.hp <= 0 or unit.tag(T.SILENCED)
            or not after or after.kind != unit.kind or after.card_id != unit.card_id
            or after.owner != unit.owner or after.tag(T.SILENCED)):
        return False

    minimum_attack, minimum_health = 0, 1
    for effect in cp.pre.entities.values():
        if effect.zone != Zone.PLAY or effect.kind != CardType.ENCHANTMENT or effect.tag(T.ATTACHED) != attached:
            continue
        if effect.card_id not in STATIC_BUFFS or effect.owner != unit.owner:
            return False
        if not _stat_metadata(effect):
            return False
        # Post-state only vetoes unsupported changes. The engine predicts damage
        # and deaths independently from the pre-state, including stacked buffs.
        end = cp.post.entities.get(effect.eid)
        if after.zone == Zone.GRAVEYARD:
            if (not end or end.zone != Zone.REMOVEDFROMGAME or end.card_id != effect.card_id
                    or end.owner != effect.owner or end.tag(T.ATTACHED) != attached):
                return False
        elif after.zone != Zone.PLAY or end != effect:
            return False
        attack, health = STATIC_BUFFS[effect.card_id]
        minimum_attack += attack
        minimum_health += health
    return unit.tag(T.ATK) >= minimum_attack and unit.tag(T.HEALTH) >= minimum_health


def _inactive_deathrattle_aura(cp: Checkpoint, aura: Entity) -> bool:
    """BOT_039 doubles deathrattles. Require an untouched source and no eligible effects."""
    if (cp.kind not in {"ATTACK", "PLAY", "TURN"} or aura.card_id != "BOT_039"
            or aura.kind != CardType.MINION or aura.zone != Zone.PLAY or not aura.tag(T.AURA)
            or aura.eid in (cp.source, cp.target) or aura.tag(T.SILENCED)
            or any(aura.tag(tag) for tag in UNSUPPORTED_KEYWORDS)):
        return False
    after = cp.post.entities.get(aura.eid)
    if not after or after.card_id != aura.card_id or after.owner != aura.owner:
        return False
    refresh = TURN_REFRESH if cp.kind == "TURN" else set()
    if any(aura.tag(t) != after.tag(t) for t in aura.tags.keys() | after.tags.keys() if t not in refresh):
        return False

    if cp.kind == "PLAY":
        actor = cp.pre.entities.get(cp.source)
        if not actor or not actor.card_id or _has_deathrattle(actor):
            return False
    for snap in (cp.pre, cp.post):
        for entity in snap.entities.values():
            if entity.zone != Zone.PLAY and entity.eid not in snap.players:
                continue
            if _has_deathrattle(entity) or (entity.tag(T.AURA) and entity.eid != aura.eid):
                return False
    return True


def _ordinary_smite(cp: Checkpoint, actor: Entity, me: int, other: int) -> _Skip | None:
    """Restrict the ordinary three-damage cast to one visible minion, on either side."""
    player = cp.pre.player(me)
    if (actor.kind != CardType.SPELL or actor.tag(T.COST) != 1 or not player or player.mana < 1
            or player.tag(T.CURRENT_PLAYER) != 1 or not cp.pre.player(other)
            or cp.pre.player(other).tag(T.CURRENT_PLAYER)
            or any(actor.tag(t) for t in (T.ALL_TARGETS_RANDOM, T.COMBO, T.CANT_TARGET, *TRANSFORM_TAGS))):
        return _Skip(Reason.CARD, "actor.unconfirmed_smite")
    target = cp.pre.entities.get(cp.target)
    if (not target or target.kind != CardType.MINION or target.zone != Zone.PLAY
            or target.owner not in (me, other) or T.ATK not in target.tags or target.hp <= 0
            or any(target.tag(t) for t in (T.ELUSIVE, T.CANT_BE_TARGETED_BY_SPELLS, T.CANT_BE_TARGETED,
                                           T.CANT_BE_TARGETED_BY_OPPONENTS, T.CANT_BE_TARGETED_BY_ABILITIES,
                                           T.UNTOUCHABLE, T.IMMUNE, T.DORMANT, T.STEALTH, T.DIVINE_SHIELD))):
        return _Skip(Reason.TARGET, "actor.damage_target")
    if _has_deathrattle(target):
        return _Skip(Reason.DEATHRATTLE, "actor.target_deathrattle")
    if cp.smite_damage is None:
        return _Skip(Reason.MISSING, "block.unconfirmed_hit")
    if cp.tape.draws or any(
        e.tag(T.SPELLPOWER) or e.tag(T.SPELLBURST) or e.card_id in {"NEW1_020", "CORE_NEW1_020"}
        for e in cp.pre.zone(me, Zone.PLAY) + [player]
    ):
        return _Skip(Reason.TRIGGER, "actor.modified_smite")
    return None


def _scope(cp, me, other) -> _Skip | None:
    if cp.reason:
        return _Skip(cp.reason, cp.reason_detail or "checkpoint.unspecified")
    if len(cp.pre.players) != 2:
        return _Skip(Reason.FORMAT, "state.player_count")
    if not me or not other:
        return _Skip(Reason.MISSING, "state.participants")
    actor = cp.pre.entities.get(cp.source)
    combat = cp.kind == "ATTACK"
    smite = cp.kind == "PLAY" and actor and actor.card_id == "CORE_CS1_130" and not cp.opponent_draw
    if cp.kind == "PLAY" and actor:
        if smite and (skip := _ordinary_smite(cp, actor, me, other)):
            return skip
        if smite or cp.opponent_draw:
            cast = cp.post.entities.get(cp.source)
            if (not cast or cast.kind != CardType.SPELL or cast.zone != Zone.GRAVEYARD
                    or cast.owner != me or cast.card_id != actor.card_id):
                return _Skip(Reason.MISSING, "actor.unconfirmed_cast")
        if actor.kind == CardType.HERO_POWER and not cp.power:
            return _Skip(Reason.CARD, "actor.unsupported_power")
        if actor.card_id in GENERATORS and (not cp.play or not cp.created):
            return _Skip(Reason.GENERATED, "block.unconfirmed_creation")
        if actor.card_id in DEFERRED_DEATHRATTLES and not cp.play:
            return _Skip(Reason.DEATHRATTLE, "actor.deathrattle")
    if cp.play:
        expected_zone = Zone.GRAVEYARD if actor.kind == CardType.SPELL else Zone.PLAY
        played = cp.post.entities.get(cp.source)
        if (not played or played.zone != expected_zone or played.owner != me
                or played.card_id != actor.card_id or played.kind != actor.kind):
            return _Skip(Reason.MISSING, "actor.unconfirmed_play")
        if (len(cp.tape.draws) != int(cp.play.draw)
                or any(cp.pre.entities[eid].owner != me for eid, _ in cp.tape.draws)):
            return _Skip(Reason.DRAW, "state.unobserved_draw")
    participants = {0, cp.source, cp.target}
    if cp.kind == "TURN":
        participants = {0}
    elif cp.kind == "PLAY" and actor and actor.card_id in SPELLS and "aoe" in SPELLS[actor.card_id][2]:
        participants.update(unit.eid for unit in cp.pre.board(other))
    for effect in cp.pre.entities.values():
        if (effect.zone == Zone.PLAY and effect.owner not in (me, other)
                and (effect.tag(T.AURA) or (effect.kind == CardType.ENCHANTMENT
                                           and effect.tag(T.ATTACHED) in participants))):
            return _Skip(Reason.ENCHANTMENT, "board.unknown_controller")
    checked_stacks = set()
    for owner in (me, other):
        for snap in (cp.pre, cp.post):
            hero = snap.hero(owner)
            if not hero or not hero.tag(T.HEALTH) or not snap.player(owner):
                return _Skip(Reason.MISSING, "state.hero_or_player")
        for entity in cp.pre.zone(owner, Zone.PLAY) + cp.pre.zone(owner, Zone.SECRET):
            if entity.kind == CardType.WEAPON and not entity.tag(T.AURA):
                if combat and owner == me and actor.kind == CardType.HERO and any(
                    entity.tag(t) for t in (T.LIFESTEAL, T.WINDFURY, T.DEATHRATTLE, T.POISONOUS)
                ):
                    return _Skip(Reason.WEAPON, "board.weapon_keyword")
                continue
            if cp.kind in {"ATTACK", "PLAY", "TURN"} and entity.zone == Zone.PLAY and not entity.tag(T.AURA):
                # Static attachments away from participants do not fire. New effects
                # during resolution are gated separately by the exporter.
                if entity.kind == CardType.ENCHANTMENT:
                    attached = entity.tag(T.ATTACHED)
                    if attached not in participants or attached in checked_stacks:
                        continue
                    if _fixed_minion_stats(cp, entity):
                        checked_stacks.add(attached)
                        continue
            if reason := _mechanic(entity):
                if reason == Reason.ENCHANTMENT and _inactive_deathrattle_aura(cp, entity):
                    continue
                detail = _attachment_detail(cp, entity) if reason == Reason.ENCHANTMENT else f"board.{reason.value}"
                return _Skip(reason, detail)
        for unit in cp.pre.board(owner):
            if not unit.card_id or unit.hp <= 0:
                return _Skip(Reason.MISSING, "board.incomplete_minion")
            if cp.kind == "TURN":
                if unit.tag(T.FROZEN):
                    return _Skip(Reason.KEYWORD, "board.frozen")
                continue
            if cp.opponent_draw and unit.eid == cp.target:
                continue
            if (smite and unit.eid != cp.target and unit.card_id in DEFERRED_DEATHRATTLES
                    and unit.eid not in cp.post.graveyard()):
                continue  # A single-target cast does not hit these bystanders.
            if (owner == other and unit.card_id in {"CORE_EX1_096", "EX1_096"}
                    and unit.eid in cp.post.graveyard()):
                return _Skip(Reason.DEATHRATTLE, "board.opposing_deathrattle")
            if (not cp.play and not cp.power and unit.tag(T.DEATHRATTLE) and (unit.card_id not in DEATHRATTLES or owner == other)
                    and (not combat or unit.eid in cp.post.graveyard())):
                return _Skip(Reason.DEATHRATTLE,
                             "board.friendly_deathrattle" if owner == me else "board.opposing_deathrattle")
    if cp.kind == "TURN":
        player = cp.pre.player(me)
        if player.tag(T.RESOURCES) >= 10 and player.tag(T.MAXRESOURCES) > 10:
            return _Skip(Reason.CAP, "turn.mana_cap")
        if player.tag(T.OVERLOAD_OWED) or player.tag(T.OVERLOAD_LOCKED):
            return _Skip(Reason.OVERLOAD, "turn.overload")
        if not cp.pre.zone(me, Zone.DECK) and not cp.pre.player(me).tag(T.FATIGUE):
            # No visible deck may mean an incomplete log. A separate top-level
            # FATIGUE packet is verified on its own, never charged twice.
            if not cp.post.player(me).tag(T.FATIGUE) and not cp.post.hero(me).tag(T.FATIGUE):
                return _Skip(Reason.TURN, "turn.unconfirmed_fatigue")
        return None
    if cp.kind == "FATIGUE":
        if cp.pre.zone(me, Zone.DECK):
            return _Skip(Reason.MISSING, "state.nonempty_deck")
        return None
    if not actor or not actor.card_id:
        return _Skip(Reason.HIDDEN, "actor.unrevealed")
    if reason := _mechanic(actor):
        return _Skip(reason, f"actor.{reason.value}")
    if cp.kind == "ATTACK":
        if actor.kind == CardType.HERO:
            if actor.eid != cp.pre.hero(me).eid or cp.pre.weapon(me)[1] <= 0:
                return _Skip(Reason.WEAPON, "actor.unconfirmed_weapon")
            if actor.tag(T.ATK) not in (0, cp.pre.weapon(me)[0]):
                return _Skip(Reason.ENCHANTMENT, "actor.modified_attack")
        elif actor.kind != CardType.MINION or actor.zone != Zone.PLAY:
            return _Skip(Reason.CARD, "actor.invalid_attacker")
        if cp.target not in {cp.pre.hero(other).eid, *(e.eid for e in cp.pre.board(other))}:
            return _Skip(Reason.TARGET, "actor.attack_target")
    elif cp.power:
        return None
    elif actor.zone != Zone.HAND:
        return _Skip(Reason.CARD, "actor.not_in_hand")
    elif cp.play:
        # A fixed play has already validated placement, targets and entry.
        # Unsupported deathrattle resolution still blocks the entire step.
        if cp.post.graveyard() - cp.pre.graveyard():
            return _Skip(Reason.DEATHRATTLE, "block.unexpected_death")
    elif actor.card_id not in SPELLS:
        if actor.kind != CardType.MINION or actor.hp <= 0:
            return _Skip(Reason.CARD, "actor.unsupported_play")
        if actor.tag(T.COMBO):
            return _Skip(Reason.TRIGGER, "actor.combo")
        if actor.tag(T.BATTLECRY) and actor.card_id != DRAW_MINION:
            return _Skip(Reason.TRIGGER, "actor.battlecry")
        if actor.tag(T.DEATHRATTLE) and actor.card_id not in DEATHRATTLES:
            return _Skip(Reason.DEATHRATTLE, "actor.deathrattle")
        if cp.position is None and cp.pre.board(me):
            # Opponent placement is not always logged. Never infer it from the answer.
            return _Skip(Reason.POSITION, "actor.placement")
        # A supported minion play must have a complete, observed entry in play.
        played = cp.post.entities.get(cp.source)
        if not played or played.zone != Zone.PLAY:
            return _Skip(Reason.MISSING, "actor.minion_not_in_play")
    else:
        # Resolve targets from the pre-state only. A missing or stale target must
        # not be interpreted as a successful targeted play from the post-state.
        targets = {e.eid for e in cp.pre.board(other)} | {cp.pre.hero(other).eid}
        friendly_targets = {e.eid for e in cp.pre.board(me)}
        if smite:
            targets.update(friendly_targets)
        effects = SPELLS[actor.card_id][2]
        if "direct_damage" in effects:
            if cp.target not in targets or ("minion_only" in effects and cp.target == cp.pre.hero(other).eid):
                return _Skip(Reason.TARGET, "actor.damage_target")
        elif "buff" in effects:
            if cp.target not in friendly_targets:
                return _Skip(Reason.TARGET, "actor.buff_target")
        elif "aoe" in effects:
            if cp.target:
                return _Skip(Reason.TARGET, "actor.aoe_target")
        # A spell must leave hand within its own PLAY resolution. Do not accept
        # truncated/early-closing blocks as a completed cast.
        played = cp.post.entities.get(cp.source)
        if not played or played.zone == Zone.HAND:
            return _Skip(Reason.MISSING, "actor.unconfirmed_cast")
    drawn = {e.eid for e in cp.post.zone(me, Zone.HAND)
             if (old := cp.pre.entities.get(e.eid)) and old.zone == Zone.DECK}
    if drawn != {eid for eid, cid in cp.tape.draws if cid}:
        return _Skip(Reason.DRAW, "state.unobserved_draw")
    return None


def _card(e: Entity) -> Card:
    # Keep an entity-specific engine key. Two copies of a card can trade independently.
    cid = e.card_id
    card = Card(
        str(e.eid), "Wild Pyromancer" if cid == "NEW1_020" else cid,
        cost=e.tag(T.COST), attack=e.tag(T.ATK), health=e.hp, tags=e.keywords,
        card_type="MINION", spell_damage=e.tag(T.SPELLPOWER),
        deathrattle_enemy_hero_damage=2 if cid == "EX1_029" else 0,
        deathrattle_draw=int(cid in DRAW_ON_DEATH),
        can_attack=not e.tag(T.EXHAUSTED) and not e.tag(T.FROZEN),
        can_attack_face=not e.tag(T.CANNOT_ATTACK_HEROES),
        attacks_remaining=max(0, (2 if e.tag(T.WINDFURY) else 1) - e.tag(T.NUM_ATTACKS_THIS_TURN)),
    )
    if cid in SPELLS:
        cost, damage, effects = SPELLS[cid]
        card.cost = e.tags.get(T.COST, cost)
        card.card_type = "SPELL"
        card.effects = effects.copy()
        card.damage = damage
        card.buff_attack = 3 if cid == "CS2_087" else 0
    elif cid in GENERATORS and GENERATORS[cid].weapon_attack:
        card.card_type = "SPELL"
    elif cid in GENERATORS and GENERATORS[cid].draw:
        card.card_type = "SPELL"
        card.effects = {"draw"}
    elif cid == DRAW_MINION:
        card.effects = {"draw"}
    return card


def _simulate(cp, me, other):
    pre = cp.pre
    hero, enemy = pre.hero(me), pre.hero(other)
    player = pre.player(me)
    deck_size = len(pre.zone(me, Zone.DECK))
    deck = [Card(cid, f"draw:{eid}") for eid, cid in cp.tape.draws]
    # Preserve deck length without letting identities of future draws leak.
    deck.extend(Card("?", "unknown") for _ in range(deck_size - len(deck)))
    attack, durability = pre.weapon(me)
    their_attack, their_durability = pre.weapon(other)
    state = GameState(
        turn=pre.turn, mana=player.mana, hero_health=hero.hp, opponent_health=enemy.hp,
        max_mana=player.tag(T.RESOURCES), hero_armor=hero.tag(T.ARMOR), opponent_armor=enemy.tag(T.ARMOR),
        hero_weapon_attack=attack, hero_weapon_durability=durability,
        opponent_weapon_attack=their_attack, opponent_weapon_durability=their_durability,
        hero_can_attack=not hero.tag(T.EXHAUSTED) and not hero.tag(T.FROZEN),
        hero_attacks_remaining=max(0, 1 - hero.tag(T.NUM_ATTACKS_THIS_TURN)),
        current_player="opponent" if cp.kind == "TURN" else "me",
        board=[_card(e) for e in pre.board(me)], opponent_board=[_card(e) for e in pre.board(other)],
        hand=[_card(e) for e in pre.zone(me, Zone.HAND)],
        deck_size=deck_size, opponent_deck_size=len(pre.zone(other, Zone.DECK)), deck=deck,
        fatigue=player.tag(T.FATIGUE) or hero.tag(T.FATIGUE),
    )
    target = "enemy_hero" if cp.target == enemy.eid else str(cp.target) if cp.target else None
    if cp.power:
        cp.power.resolve(state, pre)
        return state, cp.power.legal
    if cp.kind == "TURN":
        return advance_turn(state), True
    if cp.kind == "ATTACK" and cp.source == hero.eid:
        action = Action("hero_attack", target=target)
    elif cp.kind == "FATIGUE":
        # A draw with no card left uses the engine's fatigue path. This is a
        # game event, not a spell, and must not fire after-cast triggers.
        state.hand.append(Card("fatigue", "fatigue", effects={"draw"}, card_type="GAME"))
        action = Action("play", "fatigue")
    else:
        actor = pre.entities[cp.source]
        if cp.play and cp.play.enchantment:
            # The base engine handles cost, hand, placement and observed draw.
            # The fixed effect targets the pre-validated minion separately.
            target = None
        if actor.card_id in SPELLS and "aoe" in SPELLS[actor.card_id][2]:
            target = "enemy_board"
        action = Action(cp.kind.lower(), str(cp.source), target)
    legal = any((a.kind, a.card_id, a.target) == (action.kind, action.card_id, action.target)
                for a in legal_actions(state))
    after = apply_action(state, action)
    # A selected position is an input, never inferred from the resulting board.
    if cp.kind == "PLAY" and cp.position is not None and after.board and after.board[-1].card_id == action.card_id:
        after.board.insert(cp.position, after.board.pop())
    if legal and cp.play:
        cp.play.resolve(after.board, cp.source, cp.target)
        after.hero_weapon_attack += cp.play.weapon_attack
    return after, legal


def _board_row(e, attack, hp, keywords):
    return {"entity_id": e.eid, "card_id": e.card_id, "attack": attack,
            "current_hp": hp, "keywords": sorted(keywords)}


def _differences(cp, me, other):
    after, legal = _simulate(cp, me, other)
    diffs = {}

    def check(key, predicted, actual):
        if predicted != actual:
            diffs[key] = {"predicted": predicted, "actual": actual}

    def check_hero_hp(side, predicted, actual):
        if not (predicted == 0 and actual < 0):
            check(f"{side}.hp", predicted, actual)

    check("legal_action", legal, True)
    if cp.smite_damage is not None:
        check("target.damage_dealt", SPELLS["CORE_CS1_130"][1], cp.smite_damage)
    if cp.power or cp.opponent_draw or (cp.kind == "PLAY" and cp.pre.entities[cp.source].card_id == "CORE_CS1_130"):
        # Predict the draw from simulated death, not from the observed zone change.
        count = int(cp.opponent_draw and all(c.card_id != str(cp.target) for c in after.opponent_board))
        check("opponent.deck_size", after.opponent_deck_size - count, len(cp.post.zone(other, Zone.DECK)))
        check("opponent.hand_size", len(cp.pre.zone(other, Zone.HAND)) + count, len(cp.post.zone(other, Zone.HAND)))
        check("actor.hand_size", len(after.hand), len(cp.post.zone(me, Zone.HAND)))
    if cp.power:
        check("actor.power_ready", False, not cp.post.entities[cp.source].tag(T.EXHAUSTED))
    if cp.play:
        check("actor.hand_size", len(after.hand), len(cp.post.zone(me, Zone.HAND)))
        for zone in (Zone.DECK, Zone.HAND):
            check(f"opponent.{zone.name.lower()}_size", len(cp.pre.zone(other, zone)), len(cp.post.zone(other, zone)))
        if cp.play.weapon_id:
            check("actor.hero_attack", cp.pre.hero(me).tag(T.ATK) + cp.play.weapon_attack,
                  cp.post.hero(me).tag(T.ATK))
            before = cp.pre.entities[cp.play.weapon_id]
            observed = cp.post.entities[cp.play.weapon_id]
            check("actor.weapon_damage", before.tag(T.DAMAGE), observed.tag(T.DAMAGE))
            # Snapshot.weapon() prefers DURABILITY, so compare both sources
            # independently when the log supplies redundant maximums.
            for tag in (T.HEALTH, T.DURABILITY):
                check(f"actor.weapon_max_{tag.name.lower()}", before.tags.get(tag), observed.tags.get(tag))
        elif not cp.play.draw:
            check("actor.position", (cp.position or 0) + 1, cp.post.entities[cp.source].tag(T.ZONE_POSITION))
    if cp.kind == "TURN":
        check("turn", after.turn, cp.post.turn)
        check("current_player", after.current_player == "me", bool(cp.post.player(me).tag(T.CURRENT_PLAYER)))
        check("actor.max_mana", after.max_mana, cp.post.player(me).tag(T.RESOURCES))
        check("actor.hand_size", len(after.hand), len(cp.post.zone(me, Zone.HAND)))
        check("actor.fatigue", after.fatigue, cp.post.player(me).tag(T.FATIGUE) or cp.post.hero(me).tag(T.FATIGUE))
        check("actor.hero_ready", after.hero_can_attack, not cp.post.hero(me).tag(T.EXHAUSTED))
        for entity in cp.post.zone(me, Zone.PLAY):
            if entity.kind == CardType.HERO_POWER:
                check("actor.power_ready", after.hero_power_available, not entity.tag(T.EXHAUSTED))
        check("actor.minions_ready", [c.can_attack for c in after.board],
              [not e.tag(T.EXHAUSTED) for e in cp.post.board(me)])
    alive = set()
    initial = set()
    for side, owner, hp, board, mana in (
        ("actor", me, after.hero_health, after.board, after.mana),
        ("opponent", other, after.opponent_health, after.opponent_board, cp.pre.player(other).mana),
    ):
        check_hero_hp(side, hp, cp.post.hero(owner).hp)
        check(f"{side}.mana", mana, cp.post.player(owner).mana)
        prefix = "hero" if owner == me else "opponent"
        check(f"{side}.armor", getattr(after, prefix + "_armor"), cp.post.hero(owner).tag(T.ARMOR))
        atk, durability = cp.post.weapon(owner)
        check(f"{side}.weapon_attack", getattr(after, prefix + "_weapon_attack"), atk)
        check(f"{side}.weapon_durability", getattr(after, prefix + "_weapon_durability"), durability)
        predicted = []
        for c in board:
            if c.card_id == "summon":
                # Only the opaque entity number is bound to the log.
                token = Entity(cp.created, c.name, owner, {})
                predicted.append(_board_row(token, c.attack, c.health, c.tags))
                observed = cp.post.entities[cp.created]
                check("summon.position", (cp.position or 0) + 2, observed.tag(T.ZONE_POSITION))
                check("summon.max_health", c.health, observed.tag(T.HEALTH))
                check("summon.exhausted", not c.can_attack, bool(observed.tag(T.EXHAUSTED)))
            else:
                predicted.append(_board_row(cp.pre.entities[int(c.card_id)], c.attack, c.health, c.tags))
        actual = [_board_row(e, e.tag(T.ATK), e.hp, e.keywords) for e in cp.post.board(owner)]
        check(f"{side}.board", predicted, actual)
        initial.update(e.eid for e in cp.pre.board(owner))
        alive.update(int(c.card_id) for c in board if c.card_id != "summon")
    check("deaths", sorted(initial - alive), sorted(cp.post.graveyard() - cp.pre.graveyard()))
    check("actor.deck_size", after.deck_size, len(cp.post.zone(me, Zone.DECK)))
    predicted_draws = [c.card_id for c in after.hand if c.name.startswith("draw:")]
    actual_draws = [cid for _, cid in cp.tape.draws]
    if predicted_draws != actual_draws:
        # Report the mismatch without serializing either hand's card identities.
        diffs["draws"] = {"predicted": len(predicted_draws), "actual": len(actual_draws),
                          "sequence_matches": False}
    return diffs


@dataclass
class Replay:
    checkpoints: list[Checkpoint] = field(default_factory=list)
    games: int = 0
    game_state_lines: int = 0
    ignored_power_task_list: int = 0
    anonymous_tags: Counter = field(default_factory=Counter)
    errors: list[dict] = field(default_factory=list)
    completed_games: set[int] = field(default_factory=set)


def parse_powerlog(lines: Iterable[str], *, check=None) -> Replay:
    """Accept only GameState.* records. Never serialize names, raw lines or account IDs."""
    result = Replay()
    parser = None
    bad_line = None

    def finish():
        if parser is None or not parser.games:
            return
        tree = parser.games[-1]
        exporter = ShadowExporter(tree, result.games, check=check)
        try:
            parser.flush()
            exporter.export()
        except (ExporterError, EntityTreeExporter.EntityNotFound, *PARSE_ERRORS) as exc:
            result.errors.append({"game": result.games, "stage": "export", "error": type(exc).__name__})
        else:
            if (not bad_line and exporter.complete_blocks and exporter.game
                    and exporter.game.tags.get(T.STATE) == State.COMPLETE):
                result.completed_games.add(result.games)
        result.checkpoints.extend(exporter.checkpoints)
        result.anonymous_tags.update(exporter.anonymous_tags)

    for number, line in enumerate(lines, 1):
        match = LOG_RECORD.match(line.lstrip("\ufeff"))
        if not match:
            continue
        if match["stream"] == "PowerTaskList":
            result.ignored_power_task_list += 1
        if match["stream"] != "GameState":
            continue
        result.game_state_lines += 1
        if match["method"] == "DebugPrintPower" and match["body"].strip() == "CREATE_GAME":
            finish()
            parser = LogParser()
            result.games += 1
            bad_line = None
        if parser is None or bad_line:
            continue
        try:
            # hslog may implicitly close broken blocks at an options boundary.
            if match["method"] == "DebugPrintOptions" and match["body"].startswith("id="):
                current = parser._parsing_state.current_block
                while isinstance(current, packets.Block):
                    current.implicit_end = True
                    current = current.parent
            parser.read_line(line.lstrip("\ufeff").rstrip("\r\n"))
        except PARSE_ERRORS as exc:
            # Never trust later state in a damaged tree. Restart at the next game.
            bad_line = number
            result.errors.append({"game": result.games, "stage": "parse", "line": number,
                                  "error": type(exc).__name__})
    finish()
    if not result.games:
        result.errors.append({"stage": "parse", "error": "no_create_game"})
    return result


def verify_replay(replay: Replay, *, include_skip_details: bool = False) -> dict:
    rows = []
    skips = Counter()
    divergences = []
    weapon_checks = []
    for index, cp in enumerate(replay.checkpoints, 1):
        me, other = _participants(cp)
        actor = cp.pre.entities.get(cp.source)
        played = cp.post.entities.get(cp.source)
        public = actor and (actor.zone == Zone.PLAY or (
            cp.kind == "PLAY" and played and played.zone in (Zone.PLAY, Zone.GRAVEYARD)
            and played.card_id == actor.card_id and not played.tag(T.SECRET)))
        row = {"checkpoint": index, "game": cp.game, "packet": cp.packet, "turn": cp.pre.turn,
               "kind": cp.kind, "player": me, "entity_id": cp.source,
               "card_id": actor.card_id if public else "", "target": cp.target}
        if skip := _scope(cp, me, other):
            reason = skip.reason
            skips[reason.value] += 1
            row.update(status="SKIPPED_OUT_OF_SCOPE", reason=reason.value)
            if include_skip_details:
                row["skip_detail"] = skip.detail
            # A generated follow-up invalidates the full step. Report the
            # narrower swing counter separately, without granting coverage.
            if (reason == Reason.GENERATED and cp.kind == "ATTACK" and me and other
                    and actor == cp.pre.hero(me) and cp.pre.hero(other) and cp.pre.weapon(me)[1] > 0):
                after, legal = _simulate(cp, me, other)
                predicted = [after.hero_weapon_attack, after.hero_weapon_durability]
                actual = list(cp.post.weapon(me))
                weapon_checks.append({"checkpoint": index, "packet": cp.packet, "predicted": predicted,
                                      "actual": actual, "matched": legal and predicted == actual})
        else:
            # Each trial starts from the authoritative snapshot, even after a mismatch.
            delta = _differences(cp, me, other)
            if delta:
                row["status"] = "DIVERGENCE"
                divergences.append({**row, "fields": delta})
            else:
                row["status"] = "MATCH"
        rows.append(row)
    in_scope = len(rows) - sum(skips.values())
    matched = in_scope - len(divergences)
    return {
        "games": replay.games, "game_state_lines": replay.game_state_lines,
        "ignored_power_task_list": replay.ignored_power_task_list, "errors": replay.errors,
        "ignored_anonymous_tags": dict(replay.anonymous_tags),
        "total_checkpoints": len(rows), "by_kind": dict(Counter(row["kind"] for row in rows)),
        "in_scope_by_kind": dict(Counter(row["kind"] for row in rows if row["status"] != "SKIPPED_OUT_OF_SCOPE")),
        "coverage_rate": in_scope / len(rows) if rows else None,
        "in_scope": in_scope, "matched": matched,
        "consistency_rate": matched / in_scope if in_scope else None,
        "skipped_count": sum(skips.values()), "skipped_out_of_scope": dict(skips),
        "partial_weapon_checks": weapon_checks,
        "partial_weapon_failures": sum(not item["matched"] for item in weapon_checks),
        "divergence_count": len(divergences),
        "divergences": divergences, "checkpoints": rows,
    }


def verify_powerlog(path: Path | str) -> dict:
    with Path(path).open("r", encoding="utf-8-sig") as handle:
        return verify_replay(parse_powerlog(handle))
