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
          "CS2_131": (4, 2, 5, {"Charge"})}
UNSUPPORTED = {
    T.AURA, T.SECRET, T.TRIGGER_VISUAL, T.SPELLPOWER, T.SPELLBURST, T.DEATHRATTLE, T.BATTLECRY,
    T.COMBO, T.SILENCED, T.DIVINE_SHIELD, T.STEALTH, T.IMMUNE, T.DORMANT, T.FROZEN, T.ELUSIVE,
    T.CANT_ATTACK, T.CANNOT_ATTACK_HEROES, T.CANT_TARGET, T.CANT_DAMAGE, T.UNTOUCHABLE, T.HEALTH_MINIMUM,
    T.CANT_BE_TARGETED, T.CANT_BE_TARGETED_BY_OPPONENTS, T.CANT_BE_TARGETED_BY_SPELLS,
    T.CANT_BE_TARGETED_BY_ABILITIES, T.ALL_TARGETS_RANDOM, T.CARD_COSTS_HEALTH,
    T.CURRENT_HEROPOWER_DAMAGE_BONUS, T.HERO_POWER_DOUBLE, T.HERO_POWER_DISABLED,
    T.WINDFURY, T.MEGA_WINDFURY, T.POISONOUS, T.LIFESTEAL, T.REBORN, T.IGNORE_DAMAGE,
    T.IMMUNE_TO_FIRE_SPELLS, T.MULTIPLY_HERO_DAMAGE, T.COPIED_FROM_ENTITY_ID,
    T.TRANSFORMED_FROM_CARD, T.PENDING_TRANSFORM_TO_CARD, T.TIMES_BEEN_TRANSFORMED,
}
UNSUPPORTED.update(t for t in T if "DAMAGE" in t.name and t.name.startswith(("INCOMING_", "OUTGOING_")))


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

    def _bind(self, adapter: StreamingStateAdapter, state: GameState) -> tuple[int, int | None] | None:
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
        power = None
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
            if any(data.get(tag) for tag in UNSUPPORTED):
                return None
            if system:
                continue
            if (owner not in players.values() or eid in self.stale_instances
                    or (zone == Zone.PLAY and eid in adapter._concealed_ids)
                    or eid in adapter._non_original or data.get(T.CREATOR)):
                return None
            cid = adapter._entity_cards.get(eid)
            if not cid:
                return None
            if zone == Zone.PLAY and kind == CardType.HERO:
                if (owner in heroes or not re.fullmatch(r"HERO_(?:0[1-9]|1[01])", cid)
                        or data.get(T.HEALTH) != 30 or data.get(T.ATK)
                        or data.get(T.DAMAGE, 0) < 0 or data.get(T.ARMOR, 0) < 0):
                    return None
                heroes[owner] = eid
            elif zone == Zone.PLAY and kind == CardType.HERO_POWER:
                if not re.fullmatch(r"HERO_0[1-9]bp", cid):
                    return None
                if owner == me:
                    if power or cid != "HERO_08bp" or data.get(T.COST) != 2:
                        return None
                    power = eid
                    state.hero_power_available = not data.get(T.EXHAUSTED)
                    state.hero_power_cost, state.hero_power_damage = 2, 1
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
                else:
                    return None
                card.coverage = CardCoverage.EXACT
        if cards or len(heroes) != 2 or any(tags[eid].get(T.HERO_ENTITY) != heroes[owner]
                                           for eid, owner in players.items()):
            return None
        if power and adapter._entity_cards.get(heroes[me]) != "HERO_08":
            return None
        return next(eid for owner, eid in heroes.items() if owner != me), power

    def _legal_options(self, state: GameState, enemy: int, power: int | None) -> bool:
        from .engine import legal_actions

        for action in legal_actions(state):
            if action.kind == "pass":
                continue
            source = int(action.source_ref.instance_id) if action.source_ref else power
            if source not in self.options:
                return False
            if action.target is not None:
                target = int(action.target_ref.instance_id) if action.target_ref else enemy
                if target not in self.options[source]:
                    return False
        return True
