"""Offline, one-step verification of the GameState stream of a Hearthstone Power.log."""
from __future__ import annotations

import re
from collections import Counter
from copy import copy
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Iterable, Mapping

from hearthstone.enums import BlockType, CardType, GameTag as T, Zone
from hslog import packets
from hslog.exceptions import ExporterError, MissingPlayerData, ParsingError
from hslog.export import EntityTreeExporter
from hslog.parser import LogParser
from hslog.player import PlayerReference, coerce_to_entity_id

from .engine import Action, Card, GameState, apply_action, legal_actions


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
    ARMOR = "armor"
    KEYWORD = "unsupported_keyword"
    DEATHRATTLE = "unsupported_deathrattle"
    CARD = "unsupported_card"
    TARGET = "unsupported_target"
    FORMAT = "unsupported_format"


Reason = OutOfScopeReason
ACTIONS = {BlockType.ATTACK, BlockType.PLAY, BlockType.FATIGUE}
KEYWORDS = {
    T.DIVINE_SHIELD: "Divine Shield", T.TAUNT: "Taunt", T.RUSH: "Rush", T.CHARGE: "Charge",
    T.WINDFURY: "Windfury", T.POISONOUS: "Poisonous", T.LIFESTEAL: "Lifesteal",
    T.SPELLPOWER: "Spell Damage", T.REBORN: "Reborn", T.STEALTH: "Stealth",
    T.BATTLECRY: "Battlecry", T.DEATHRATTLE: "Deathrattle",
}
# Small, explicit effects from the classic rules subset. Never infer damage or
# cost from the actual outcome of the block being checked.
SPELLS = {
    "CS2_029": (4, 6, {"direct_damage"}), "CS1_130": (1, 3, {"direct_damage", "minion_only"}),
    "CS2_057": (3, 4, {"direct_damage", "minion_only"}), "EX1_400": (1, 1, {"aoe", "aoe_all_minions"}),
    "CS2_093": (3, 2, {"aoe", "aoe_enemies"}), "CS2_087": (1, 0, {"buff"}),
}
DRAW_MINION = "CS2_147"
DRAW_ON_DEATH = {"EX1_012", "EX1_096"}
DEATHRATTLES = DRAW_ON_DEATH | {"EX1_029"}
BASE_TAGS = {*KEYWORDS, T.CARDTYPE, T.COST, T.ATK, T.HEALTH, T.CONTROLLER,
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


@dataclass(frozen=True)
class OutcomeTape:
    """Only observed deck-to-hand draws, in reveal order. No future deck information."""
    draws: tuple[tuple[int, str], ...] = ()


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


class ShadowExporter(EntityTreeExporter):
    """Let hslog own ground truth. Engine predictions never mutate the next pre-state."""

    def __init__(self, packet_tree, game_number=1):
        super().__init__(packet_tree)
        self.game_number = game_number
        self.checkpoints: list[Checkpoint] = []
        self.depth = 0
        self.action_open = False
        self.pending_turn = None
        self.position = None
        self.reveals = []
        self.anonymous_tags = Counter()

    def export(self):
        root = self.packet_tree.packets
        i = 0
        while i < len(root):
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
        entities = {
            e.id: Entity(e.id, getattr(e, "card_id", "") or "",
                         getattr(e, "player_id", e.tags.get(T.CONTROLLER, 0)),
                         MappingProxyType(dict(e.tags)))
            for e in self.game.entities
        }
        return Snapshot(MappingProxyType(entities), tuple(p.id for p in self.game.players),
                        self.game.tags.get(T.TURN, 0))

    def _finish_turn(self):
        if self.pending_turn:
            packet_id, pre = self.pending_turn
            self.checkpoints.append(Checkpoint(self.game_number, packet_id, "TURN", 0, 0,
                                               pre, self.snapshot(), reason=Reason.TURN))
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
            or (packet.tag == T.CURRENT_PLAYER and packet.value)
        ):
            entity = self.game.find_entity_by_id(_id(packet.entity))
            if entity and entity.tags.get(packet.tag, 0) != packet.value:
                if self.pending_turn and packet.tag == T.TURN and self.game.tags.get(T.TURN, 0) != self.pending_turn[1].turn:
                    self._finish_turn()
                if not self.pending_turn:
                    self.pending_turn = (packet.packet_id, self.snapshot())
                    self.position = None
        return super().handle_tag_change(packet)

    def handle_show_entity(self, packet):
        entity = super().handle_show_entity(packet)
        if self.action_open:
            self.reveals.append((entity.id, packet.card_id))
        return entity

    def handle_hide_entity(self, packet):
        entity = super().handle_hide_entity(packet)
        entity.tag_change(T.ZONE, packet.zone)
        return entity

    def handle_block(self, packet):
        top = self.depth == 0 and packet.type in ACTIONS
        if top:
            self._finish_turn()
            pre = self.snapshot()
            source = _id(packet.entity)
            self.reveals = []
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
                tags = {k: v for k, v in show.tags if k in BASE_TAGS}
                tags.update(actor.tags)
                actor = replace(actor, card_id=cid, tags=MappingProxyType(tags),
                                owner=actor.owner or tags.get(T.CONTROLLER, 0))
                pre = replace(pre, entities=MappingProxyType({**pre.entities, eid: actor}))
            elif before and before.zone == Zone.DECK and after and after.zone == Zone.HAND:
                draws.setdefault(eid, cid)
        reason = _block_reason(packet, pre, post)
        self.checkpoints.append(Checkpoint(
            self.game_number, packet.packet_id, BlockType(packet.type).name, source, _id(packet.target),
            pre, post, OutcomeTape(tuple(draws.items())), reason, self.position,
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
    if any(e.tag(t) for t in (T.REBORN, T.IMMUNE, T.DORMANT, T.STEALTH, T.MEGA_WINDFURY)):
        return Reason.KEYWORD
    return None


def _block_reason(block, pre, post):
    if not block.ended or getattr(block, "implicit_end", False):
        return Reason.INCOMPLETE
    trigger = False
    for item in _nested(block):
        if isinstance(item, packets.Block):
            if not item.ended or getattr(item, "implicit_end", False):
                return Reason.INCOMPLETE
            if item.type in ACTIONS or item.type in (BlockType.JOUST, BlockType.GAME_RESET):
                return Reason.TRIGGER
            if item.type == BlockType.TRIGGER:
                source = pre.entities.get(_id(item.entity))
                if not source or source.card_id not in DEATHRATTLES | {"NEW1_020", DRAW_MINION}:
                    trigger = True
        if isinstance(item, (packets.ChangeEntity, packets.ShuffleDeck)):
            return Reason.GENERATED
        if isinstance(item, (packets.FullEntity, packets.ShowEntity, packets.TagChange)):
            eid = _id(item.entity)
            e = post.entities.get(eid)
            if e and e.zone in (Zone.PLAY, Zone.SECRET, Zone.GRAVEYARD):
                if reason := _mechanic(e):
                    return reason
            if isinstance(item, packets.FullEntity) and eid not in pre.entities:
                return Reason.GENERATED
            if isinstance(item, packets.TagChange) and item.tag == T.ZONE and item.value == Zone.SECRET:
                return Reason.SECRET
    return Reason.TRIGGER if trigger else None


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


def _scope(cp, me, other):
    if cp.reason:
        return cp.reason
    if len(cp.pre.players) != 2:
        return Reason.FORMAT
    if not me or not other:
        return Reason.MISSING
    actor = cp.pre.entities.get(cp.source)
    combat = cp.kind == "ATTACK" and actor and actor.kind == CardType.MINION
    for owner in (me, other):
        for snap in (cp.pre, cp.post):
            hero = snap.hero(owner)
            if not hero or not hero.tag(T.HEALTH) or not snap.player(owner):
                return Reason.MISSING
        hero = cp.pre.hero(owner)
        armor = hero.tag(T.ARMOR)
        if armor != cp.post.hero(owner).tag(T.ARMOR) or (armor and (not combat or cp.target == hero.eid)):
            return Reason.ARMOR
        for entity in cp.pre.zone(owner, Zone.PLAY) + cp.pre.zone(owner, Zone.SECRET):
            # Passive equipment and attachments outside minion combat do not
            # participate. Any activation/change is gated by _block_reason.
            if combat and entity.zone == Zone.PLAY and not entity.tag(T.AURA):
                if entity.kind == CardType.WEAPON:
                    continue
                if entity.kind == CardType.ENCHANTMENT and entity.tag(T.ATTACHED) not in (
                    0, cp.source, cp.target
                ):
                    continue
            if reason := _mechanic(entity):
                return reason
        for unit in cp.pre.board(owner):
            if not unit.card_id or unit.hp <= 0:
                return Reason.MISSING
            if (unit.tag(T.DEATHRATTLE) and (unit.card_id not in DEATHRATTLES or owner == other)
                    and (not combat or unit.eid in cp.post.graveyard())):
                return Reason.DEATHRATTLE
    if cp.kind == "FATIGUE":
        if cp.pre.zone(me, Zone.DECK):
            return Reason.MISSING
        return None
    if not actor or not actor.card_id:
        return Reason.HIDDEN
    if reason := _mechanic(actor):
        return reason
    if cp.kind == "ATTACK":
        if actor.kind != CardType.MINION or actor.zone != Zone.PLAY:
            return Reason.CARD
        if cp.target not in {cp.pre.hero(other).eid, *(e.eid for e in cp.pre.board(other))}:
            return Reason.TARGET
    elif actor.zone != Zone.HAND:
        return Reason.CARD
    elif actor.card_id not in SPELLS:
        if actor.kind != CardType.MINION or actor.hp <= 0:
            return Reason.CARD
        if actor.tag(T.BATTLECRY) and actor.card_id != DRAW_MINION:
            return Reason.TRIGGER
        if actor.tag(T.DEATHRATTLE) and actor.card_id not in DEATHRATTLES:
            return Reason.DEATHRATTLE
        if cp.position is None and cp.pre.board(me):
            # Opponent placement is not always logged. Never infer it from the answer.
            return Reason.POSITION
    elif cp.target == cp.pre.hero(me).eid:
        return Reason.TARGET
    drawn = {e.eid for e in cp.post.zone(me, Zone.HAND)
             if (old := cp.pre.entities.get(e.eid)) and old.zone == Zone.DECK}
    if drawn != {eid for eid, cid in cp.tape.draws if cid}:
        return Reason.DRAW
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
    state = GameState(
        turn=pre.turn, mana=player.mana, hero_health=hero.hp, opponent_health=enemy.hp,
        board=[_card(e) for e in pre.board(me)], opponent_board=[_card(e) for e in pre.board(other)],
        hand=[_card(e) for e in pre.zone(me, Zone.HAND)],
        deck_size=deck_size, opponent_deck_size=len(pre.zone(other, Zone.DECK)), deck=deck,
        fatigue=player.tag(T.FATIGUE) or hero.tag(T.FATIGUE),
    )
    target = "enemy_hero" if cp.target == enemy.eid else str(cp.target) if cp.target else None
    if cp.kind == "FATIGUE":
        # A draw with no card left uses the engine's fatigue path. This is a
        # game event, not a spell, and must not fire after-cast triggers.
        state.hand.append(Card("fatigue", "fatigue", effects={"draw"}, card_type="GAME"))
        action = Action("play", "fatigue")
    else:
        actor = pre.entities[cp.source]
        if actor.card_id in SPELLS and "aoe" in SPELLS[actor.card_id][2]:
            target = "enemy_board"
        action = Action(cp.kind.lower(), str(cp.source), target)
    legal = any((a.kind, a.card_id, a.target) == (action.kind, action.card_id, action.target)
                for a in legal_actions(state))
    after = apply_action(state, action)
    # A selected position is an input, never inferred from the resulting board.
    if cp.kind == "PLAY" and cp.position is not None and after.board and after.board[-1].card_id == action.card_id:
        after.board.insert(cp.position, after.board.pop())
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

    check("legal_action", legal, True)
    alive = set()
    initial = set()
    for side, owner, hp, board, mana in (
        ("actor", me, after.hero_health, after.board, after.mana),
        ("opponent", other, after.opponent_health, after.opponent_board, cp.pre.player(other).mana),
    ):
        check(f"{side}.hp", hp, cp.post.hero(owner).hp)
        check(f"{side}.mana", mana, cp.post.player(owner).mana)
        predicted = [_board_row(cp.pre.entities[int(c.card_id)], c.attack, c.health, c.tags) for c in board]
        actual = [_board_row(e, e.tag(T.ATK), e.hp, e.keywords) for e in cp.post.board(owner)]
        check(f"{side}.board", predicted, actual)
        initial.update(e.eid for e in cp.pre.board(owner))
        alive.update(int(c.card_id) for c in board)
    check("deaths", sorted(initial - alive), sorted(cp.post.graveyard() - cp.pre.graveyard()))
    check("actor.deck_size", after.deck_size, len(cp.post.zone(me, Zone.DECK)))
    check("draws", [c.card_id for c in after.hand if c.name.startswith("draw:")],
          [cid for _, cid in cp.tape.draws])
    return diffs


_LOG = re.compile(r"^[DWE] [\d:.]+ (?P<stream>\w+)\.(?P<method>\w+)\(\) -\s*(?P<body>.*)$")
_PARSE_ERRORS = (ParsingError, MissingPlayerData, LookupError, ValueError, TypeError,
                 AttributeError, AssertionError, NotImplementedError)


@dataclass
class Replay:
    checkpoints: list[Checkpoint] = field(default_factory=list)
    games: int = 0
    game_state_lines: int = 0
    ignored_power_task_list: int = 0
    anonymous_tags: Counter = field(default_factory=Counter)
    errors: list[dict] = field(default_factory=list)


def parse_powerlog(lines: Iterable[str]) -> Replay:
    """Accept only GameState.* records. Never serialize names, raw lines or account IDs."""
    result = Replay()
    parser = None
    bad_line = None

    def finish():
        if parser is None or not parser.games:
            return
        tree = parser.games[-1]
        exporter = ShadowExporter(tree, result.games)
        try:
            parser.flush()
            exporter.export()
        except (ExporterError, EntityTreeExporter.EntityNotFound, *_PARSE_ERRORS) as exc:
            result.errors.append({"game": result.games, "stage": "export", "error": type(exc).__name__})
        result.checkpoints.extend(exporter.checkpoints)
        result.anonymous_tags.update(exporter.anonymous_tags)

    for number, line in enumerate(lines, 1):
        match = _LOG.match(line.lstrip("\ufeff"))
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
        except _PARSE_ERRORS as exc:
            # Never trust later state in a damaged tree. Restart at the next game.
            bad_line = number
            result.errors.append({"game": result.games, "stage": "parse", "line": number,
                                  "error": type(exc).__name__})
    finish()
    if not result.games:
        result.errors.append({"stage": "parse", "error": "no_create_game"})
    return result


def verify_replay(replay: Replay) -> dict:
    rows = []
    skips = Counter()
    divergences = []
    for index, cp in enumerate(replay.checkpoints, 1):
        me, other = _participants(cp)
        actor = cp.pre.entities.get(cp.source)
        row = {"checkpoint": index, "game": cp.game, "packet": cp.packet, "turn": cp.pre.turn,
               "kind": cp.kind, "player": me, "entity_id": cp.source,
               "card_id": actor.card_id if actor else "", "target": cp.target}
        reason = _scope(cp, me, other)
        if reason:
            skips[reason.value] += 1
            row.update(status="SKIPPED_OUT_OF_SCOPE", reason=reason.value)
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
        "divergence_count": len(divergences),
        "divergences": divergences, "checkpoints": rows,
    }


def verify_powerlog(path: Path | str) -> dict:
    with Path(path).open("r", encoding="utf-8-sig") as handle:
        return verify_replay(parse_powerlog(handle))
