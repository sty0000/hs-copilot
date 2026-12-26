"""A build-bound, public subset for the server's private analysis copy."""
from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import TYPE_CHECKING

from hearthstone.enums import CardType, GameTag as T, OptionType, Zone
from hslog import packets

from app.core.contracts import CardCoverage

if TYPE_CHECKING:
    from .engine import GameState, StreamingStateAdapter


# Bound to the GameState build in the regression captures. Revalidate before
# enabling another build. A card import or a request body cannot select it.
BUILD = 258741
SPELLS = {"CS2_029": (4, 6), "CORE_CS2_029": (4, 6), "CORE_CS1_130": (1, 3)}
BODIES = {"CS2_172": (2, 3, 2, set()), "CS1_042": (1, 1, 2, {"Taunt"}),
          "EX1_029": (1, 2, 1, {"Deathrattle"}),
          "CS2_131": (4, 2, 5, {"Charge"})}
# Only known mechanics and descriptive fields may participate. New nonzero
# modifiers, including numeric tags unknown to this parser, require review.
SUPPORTED_FIELDS = {
    T.ENTITY_ID, T.CONTROLLER, T.CARDTYPE, T.ZONE, T.ZONE_POSITION, T.PLAYER_ID, T.TEAM_ID,
    T.STATE, T.STEP, T.NEXT_STEP, T.TURN, T.PLAYSTATE, T.CURRENT_PLAYER, T.FIRST_PLAYER,
    T.MULLIGAN_STATE, T.RESOURCES, T.RESOURCES_USED, T.TEMP_RESOURCES, T.OVERLOAD_LOCKED,
    T.COST, T.ATK, T.HEALTH, T.DAMAGE, T.ARMOR, T.DURABILITY, T.EXHAUSTED, T.NUM_ATTACKS_THIS_TURN,
    T.TAUNT, T.CHARGE, T.DEATHRATTLE, T.CREATOR, T.HERO_ENTITY, T.HERO_POWER_ENTITY,
    T.MAIN_HAND_WEAPON_ENTITY, T.FATIGUE, T.NUM_TURNS_IN_HAND, T.NUM_TURNS_IN_PLAY,
    T.NUM_CARDS_DRAWN_THIS_TURN, T.NUM_CARDS_PLAYED_THIS_TURN, T.NUM_OPTIONS_PLAYED_THIS_TURN,
    T.CARD_TARGET, T.LAST_AFFECTED_BY, T.CLASS, T.FACTION, T.RARITY, T.CARDRACE, T.PREMIUM,
    T.SPAWN_TIME_COUNT, T.TAG_LAST_KNOWN_COST_IN_HAND, T.CREATOR_DBID, T.DISPLAYED_CREATOR,
}


@dataclass
class LiveEvidence:
    metadata: dict[str, str] = field(default_factory=dict)
    invalid: bool = False
    epoch: int = 0
    options: dict[int, set[int]] = field(default_factory=dict)
    seen: set[tuple[int, int | None]] = field(default_factory=set)
    stale_instances: set[int] = field(default_factory=set)
    accepting: bool = False
    source: int | None = None

    def invalidate(self) -> None:
        self.invalid = True
        self.epoch += 1

    def observe(self, method: str, body: str, packet, nested: bool) -> None:
        if method == "DebugPrintGame":
            key, _, value = body.strip().partition("=")
            if key in ("BuildNumber", "GameType", "FormatType"):
                if self.metadata.setdefault(key, value) != value:
                    self.invalidate()
                self.epoch += 1
            return
        if method != "DebugPrintOptions" or body.startswith("id="):
            if self.accepting or self.options:
                self.epoch += 1
            self.source = None
            self.options.clear()
            self.seen.clear()
            self.accepting = method == "DebugPrintOptions" and not nested
            return
        if not self.accepting or not isinstance(packet, packets.Option):
            return
        self.epoch += 1
        if (isinstance(packet.entity, int) and
                ((packet.optype == "option" and packet.type == OptionType.POWER)
                 or (packet.optype == "target" and self.source is not None))):
            key = (packet.entity, None) if packet.optype == "option" else (self.source, packet.entity)
            if key in self.seen:
                self.accepting = False
                self.options.clear()
                return
            self.seen.add(key)
        if packet.optype == "option":
            self.source = None
            if packet.type == OptionType.POWER and isinstance(packet.entity, int) and packet.error is None:
                self.source = packet.entity
                self.options[self.source] = set()
        elif packet.optype == "target" and self.source is not None:
            if isinstance(packet.entity, int) and packet.error is None:
                self.options[self.source].add(packet.entity)
        else:
            self.source = None

    def project(self, adapter: StreamingStateAdapter, state: GameState) -> GameState:
        version = self.metadata.get("BuildNumber", "")
        build = int(version) if version.isascii() and version.isdigit() and len(version) <= 9 else None
        state.live_evidence = {"build": build, "status": "unverified_build"}
        if (version != str(BUILD) or self.metadata.get("GameType") not in {"GT_RANKED", "GT_CASUAL", "GT_VS_AI"}
                or self.metadata.get("FormatType") not in {"FT_STANDARD", "FT_WILD"}):
            return state
        state.live_evidence["status"] = "unsupported_state"
        if (self.invalid or adapter.action_player != "me" or adapter.tracker_only or state.secrets
                or adapter._hslog_parser is None or len(adapter._player_entities) != 2):
            return state
        # Build atomically. A single unknown source, modifier or target denies
        # every upgrade, including the otherwise empty-hand hero power case.
        candidate = state.copy()
        targets = self._bind(adapter, candidate)
        if not targets:
            return state
        if not self.options or not self._legal_options(candidate, *targets):
            state.live_evidence["status"] = "awaiting_options"
            return state
        candidate.live_evidence = {"build": build, "status": "verified_scope"}
        return candidate

    def _bind(self, adapter: StreamingStateAdapter, state: GameState) -> tuple[int, int, int | None] | None:
        me = adapter._my_player_id
        players = adapter._player_entities
        tags = adapter._entity_tags
        if not me or len(set(players.values())) != 2:
            return None
        own = next((eid for eid, owner in players.items() if owner == me), None)
        if (not own or T.RESOURCES not in tags[own] or tags[own].get(T.CURRENT_PLAYER) != 1
                or len(state.hand) > 10 or max(len(state.board), len(state.opponent_board)) > 7):
            return None
        heroes = {}
        power = weapon = None
        visible = [*state.hand, *state.board, *state.opponent_board]
        cards = {c.instance_id: c for c in visible}
        if not visible and not self.options:
            return None
        if len(cards) != len(visible) or any(not c.instance_id or not c.position_known for c in visible):
            return None
        for eid, data in tags.items():
            zone, kind, owner = data.get(T.ZONE), data.get(T.CARDTYPE), data.get(T.CONTROLLER)
            if zone == Zone.SECRET or (zone == Zone.HAND and owner not in players.values()):
                return None
            system = eid in players or eid == adapter._game_entity
            if not system and zone != Zone.PLAY and not (zone == Zone.HAND and owner == me):
                continue  # Do not look up an opposing hand or any deck identity.
            if any(value and tag not in SUPPORTED_FIELDS for tag, value in data.items()):
                return None
            if data.get(T.DEATHRATTLE) and (system or kind != CardType.MINION or owner != me
                                           or self.metadata["FormatType"] != "FT_WILD"
                                           or data[T.DEATHRATTLE] != 1):
                return None
            if system:
                continue
            if (owner not in players.values() or eid in self.stale_instances
                    or (zone == Zone.PLAY and eid in adapter._concealed_ids)):
                return None
            creator = data.get(T.CREATOR)
            if creator or eid in adapter._non_original:
                # Only two public creation links have a known meaning here.
                if not creator or zone != Zone.PLAY or kind not in (CardType.HERO_POWER, CardType.WEAPON):
                    return None
                if kind == CardType.HERO_POWER and not any(
                        pid == owner and tags[player].get(T.HERO_ENTITY) == creator
                        for player, pid in players.items()):
                    return None
            cid = adapter._entity_cards.get(eid)
            if not cid:
                return None
            if zone == Zone.PLAY and kind == CardType.HERO:
                if (owner in heroes or not re.fullmatch(r"HERO_(?:0[1-9]|1[01])", cid)
                        or data.get(T.HEALTH) != 30 or (owner != me and data.get(T.ATK))
                        or data.get(T.DAMAGE, 0) < 0 or data.get(T.ARMOR, 0) < 0):
                    return None
                heroes[owner] = eid
            elif zone == Zone.PLAY and kind == CardType.HERO_POWER:
                if not re.fullmatch(r"HERO_0[1-9]bp", cid):
                    return None
                if owner == me:
                    if power or data.get(T.COST) != 2:
                        return None
                    power = eid
                    if cid == "HERO_08bp":
                        state.hero_power_available = not data.get(T.EXHAUSTED)
                        state.hero_power_cost, state.hero_power_damage = 2, 1
                    elif cid != "HERO_03bp" or data.get(T.EXHAUSTED) != 1:
                        return None  # Equipping a new weapon is outside this ruleset.
            elif zone == Zone.PLAY and kind == CardType.WEAPON:
                if weapon or owner != me or cid != "CS2_082" or data.get(T.ATK) != 1:
                    return None
                base = {data[t] for t in (T.DURABILITY, T.HEALTH) if t in data}
                damage = data.get(T.DAMAGE, 0)
                if base != {2} or damage not in (0, 1):
                    return None
                weapon = eid
                state.hero_weapon_attack, state.hero_weapon_durability = 1, 2 - damage
            else:
                card = cards.pop(str(eid), None)
                if card is None or card.card_id != cid:
                    return None
                if cid in SPELLS and zone == Zone.HAND and kind == CardType.SPELL:
                    cost, damage = SPELLS[cid]
                    if data.get(T.COST) != cost or card.tags or card.attack or card.health or data.get(T.DAMAGE):
                        return None
                    card.damage, card.effects = damage, {"direct_damage"}
                    if cid == "CORE_CS1_130":
                        card.effects.add("minion_only")
                elif cid in BODIES and kind == CardType.MINION:
                    cost, attack, health, keywords = BODIES[cid]
                    if ((zone == Zone.HAND and data.get(T.COST) != cost) or card.tags != keywords
                            or data.get(T.ATK) != attack or data.get(T.HEALTH) != health
                            or card.health <= 0 or card.health > health or (zone == Zone.HAND and card.health != health)):
                        return None
                    if zone == Zone.PLAY:
                        card.can_attack = not data.get(T.EXHAUSTED) and not data.get(T.NUM_ATTACKS_THIS_TURN)
                    if cid == "EX1_029":
                        card.deathrattle_enemy_hero_damage = 2
                else:
                    return None
                card.coverage = CardCoverage.EXACT
        if cards or len(heroes) != 2 or any(tags[eid].get(T.HERO_ENTITY) != heroes[owner]
                                           for eid, owner in players.items()):
            return None
        hero = heroes[me]
        hero_id = adapter._entity_cards[hero]
        stats = tags[hero]
        if power and adapter._entity_cards[power] != hero_id + "bp":
            return None
        if any(data.get(T.HERO_POWER_ENTITY, power or 0) != (power or 0) for data in (stats, tags[own])):
            return None
        if any(data.get(T.MAIN_HAND_WEAPON_ENTITY, weapon or 0) != (weapon or 0)
               for data in (stats, tags[own])) or stats.get(T.ATK, 0) != state.hero_weapon_attack:
            return None
        if weapon:
            if (hero_id != "HERO_03" or not power or tags[power].get(T.CREATOR) != hero
                    or tags[weapon].get(T.CREATOR) != power
                    or tags[own].get(T.MAIN_HAND_WEAPON_ENTITY) != weapon):
                return None
            state.hero_can_attack = not stats.get(T.EXHAUSTED) and not stats.get(T.NUM_ATTACKS_THIS_TURN)
            state.hero_attacks_remaining = int(state.hero_can_attack)
        return hero, next(eid for owner, eid in heroes.items() if owner != me), power

    def _legal_options(self, state: GameState, hero: int, enemy: int, power: int | None) -> bool:
        from .engine import legal_actions

        for action in legal_actions(state):
            if action.kind == "pass":
                continue
            source = int(action.source_ref.instance_id) if action.source_ref else power
            if action.kind == "hero_attack":
                source = hero
            if source not in self.options:
                return False
            if action.target is not None:
                target = int(action.target_ref.instance_id) if action.target_ref else enemy
                if target not in self.options[source]:
                    return False
        return True
