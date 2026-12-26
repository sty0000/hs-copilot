from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Iterable

from hearthstone.enums import BlockType, CardType, GameTag as T, OptionType, State, Zone
from hslog import packets, tokens
from hslog.parser import LogParser
from hslog.player import PlayerReference, coerce_to_entity_id

from .instances import CardInstances
from .tracker import TrackerCounters
from .powerlog import KEYWORDS as POWER_KEYWORDS, LOG_RECORD, PARSE_ERRORS, initial_tags

try:
    from app.core.contracts import CandidateLine, CardCoverage
except ImportError:  # Keep the engine usable on the pre-contract baseline.
    class CardCoverage(str, Enum):
        EXACT = "exact"
        PARTIAL_PROXY = "partial_proxy"
        OPAQUE = "opaque"

    @dataclass(frozen=True, slots=True)
    class CandidateLine:
        line_id: int
        label: str
        actions: tuple[str, ...]
        j_risk: float
        cvar: float
        mean_value: float
        die_next_turn_probability: float
        lethal_probability: float
        card_coverage: CardCoverage = CardCoverage.EXACT

        def to_dict(self) -> dict[str, Any]:
            return {
                "line_id": self.line_id,
                "label": self.label,
                "actions": list(self.actions),
                "solver_anchors": {
                    "j_risk": self.j_risk,
                    "cvar": self.cvar,
                    "mean_value": self.mean_value,
                    "die_next_turn_probability": self.die_next_turn_probability,
                    "lethal_probability": self.lethal_probability,
                    "card_coverage": self.card_coverage.value,
                },
            }


KEYWORD_ALIASES = {
    "嘲讽": "Taunt", "圣盾": "Divine Shield", "突袭": "Rush", "冲锋": "Charge",
    "吸血": "Lifesteal", "剧毒": "Poisonous", "复生": "Reborn", "风怒": "Windfury",
    "法术伤害": "Spell Damage",
}
KEYWORDS = set(KEYWORD_ALIASES.values())
EFFECTS = {"direct_damage", "aoe", "draw", "heal", "single_removal", "buff"}


@dataclass(slots=True)
class Card:
    card_id: str
    name: str
    cost: int = 0
    attack: int = 0
    health: int = 0
    tags: set[str] = field(default_factory=set)
    effects: set[str] = field(default_factory=set)
    card_class: str = "NEUTRAL"
    damage: int = 0
    spell_damage: int = 0
    can_attack: bool = True
    attacks_remaining: int = 1
    card_type: str = ""
    buff_attack: int = 0
    buff_health: int = 0
    is_spell: bool = False
    can_attack_face: bool = True
    deathrattle_enemy_hero_damage: int = 0
    deathrattle_draw: int = 0
    coverage: CardCoverage = CardCoverage.EXACT

    def __post_init__(self) -> None:
        try:
            self.coverage = CardCoverage(self.coverage)
        except ValueError as exc:
            raise ValueError("coverage must be a CardCoverage value") from exc
        if self.card_id.strip().upper() in {"", "UNKNOWN", "?", "UNKNOWN_CARD"}:
            self.coverage = CardCoverage.OPAQUE

    @property
    def taunt(self) -> bool:
        return "Taunt" in self.tags


@dataclass(slots=True)
class GameState:
    turn: int = 1
    mana: int = 1
    hero_health: int = 30
    opponent_health: int = 30
    hand: list[Card] = field(default_factory=list)
    board: list[Card] = field(default_factory=list)
    opponent_board: list[Card] = field(default_factory=list)
    deck_size: int = 30
    opponent_deck_size: int = 30
    fatigue: int = 0
    secrets: list[str] = field(default_factory=list)
    my_hero_attack: int = 0
    opponent_hero_attack: int = 0
    current_player: str = "me"
    match_id: str | None = None
    game_over: bool = False
    game_mode: str = "unknown"
    ranked_deck_id: str | None = None
    played_cards: list[str] = field(default_factory=list)
    own_played_cards: list[str] = field(default_factory=list)
    opponent_played_cards: list[str] = field(default_factory=list)
    own_drawn_cards: list[str] = field(default_factory=list)
    deck: list[Card] = field(default_factory=list)
    hero_power_cost: int = 2
    hero_power_damage: int = 0
    hero_power_available: bool = False
    max_mana: int | None = None
    hero_armor: int = 0
    opponent_armor: int = 0
    hero_weapon_attack: int = 0
    hero_weapon_durability: int = 0
    opponent_weapon_attack: int = 0
    opponent_weapon_durability: int = 0
    hero_can_attack: bool = True
    hero_attacks_remaining: int = 1

    @property
    def coverage_ratio(self) -> float:
        return coverage_ratio(self)

    def copy(self) -> "GameState":
        def clone_cards(cards: list[Card]) -> list[Card]:
            return [Card(
                card_id=card.card_id, name=card.name, cost=card.cost, attack=card.attack,
                health=card.health, tags=set(card.tags), effects=set(card.effects),
                card_class=card.card_class, damage=card.damage, spell_damage=card.spell_damage,
                can_attack=card.can_attack, attacks_remaining=card.attacks_remaining,
                card_type=card.card_type, buff_attack=card.buff_attack, buff_health=card.buff_health,
                is_spell=card.is_spell,
                can_attack_face=card.can_attack_face,
                deathrattle_enemy_hero_damage=card.deathrattle_enemy_hero_damage,
                deathrattle_draw=card.deathrattle_draw,
                coverage=card.coverage,
            ) for card in cards]

        return replace(self, hand=clone_cards(self.hand), board=clone_cards(self.board),
                       opponent_board=clone_cards(self.opponent_board), deck=clone_cards(self.deck),
                       secrets=list(self.secrets), played_cards=list(self.played_cards),
                       own_played_cards=list(self.own_played_cards),
                       opponent_played_cards=list(self.opponent_played_cards),
                       own_drawn_cards=list(self.own_drawn_cards))


@dataclass(slots=True)
class Action:
    kind: str
    card_id: str | None = None
    target: str | None = None
    attack: int = 0
    description: str = ""


@dataclass(slots=True)
class PuzzleSolution:
    feasible: bool
    actions: list[Action] = field(default_factory=list)
    all_solutions: list[list[Action]] = field(default_factory=list)
    min_mana: int = 0
    max_damage: int = 0
    damage: int = 0
    explored_nodes: int = 0
    deduplicated_nodes: int = 0
    upper_bound: int = 0
    prepruned: bool = False


@dataclass(slots=True)
class Route:
    label: str
    actions: list[Action]
    score: float
    lethal_probability: float = 0.0
    die_next_turn_probability: float = 0.0
    rationale: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)


def card_from_json(data: dict[str, Any]) -> Card:
    text = str(data.get("text", data.get("cardText", "")))
    lower = text.lower()
    tags = {keyword for keyword in KEYWORDS if keyword.lower() in lower or data.get(keyword)}
    for chinese, english in KEYWORD_ALIASES.items():
        if chinese in text:
            tags.add(english)
    effects: set[str] = set()
    if any(term in lower for term in ("deal", "damage", "造成", "伤害")): effects.add("direct_damage")
    if any(term in lower for term in ("all enemies", "所有敌人")): effects.add("aoe_enemies")
    if any(term in lower for term in ("all enemies", "all minions", "aoe", "所有敌方", "所有随从")): effects.add("aoe")
    if any(term in lower for term in ("draw", "抽牌", "discover", "发现")): effects.add("draw")
    if any(term in lower for term in ("restore", "heal", "health", "恢复", "治疗")): effects.add("heal")
    if any(term in lower for term in ("destroy", "kill", "remove", "消灭", "摧毁")): effects.add("single_removal")
    if any(term in lower for term in ("give", "buff", "+1/+1", "获得", "使其")): effects.add("buff")
    damage = int(data.get("damage", 0) or _number_before_damage(text))
    return Card(
        card_id=str(data.get("card_id", data.get("id", data.get("cardId", "UNKNOWN")))),
        name=str(data.get("name", "Unknown card")), cost=int(data.get("cost", 0) or 0),
        attack=int(data.get("attack", 0) or 0), health=int(data.get("health", 0) or 0),
        tags=tags, effects=effects,
        card_class=str(data.get("cardClass", data.get("card_class", "NEUTRAL"))),
        damage=damage, spell_damage=int(data.get("spell_damage", 0) or 0),
        can_attack=bool(data.get("can_attack", "Charge" in tags)),
        attacks_remaining=int(data.get("attacks_remaining", 2 if "Windfury" in tags else 1)),
        card_type=str(data.get("card_type", data.get("type", ""))).upper(),
        buff_attack=int(data.get("buff_attack", 0) or 0),
        buff_health=int(data.get("buff_health", 0) or 0),
        is_spell=bool(data.get("is_spell", str(data.get("type", "")).upper() == "SPELL")),
        coverage=_card_coverage(data),
    )


def _card_coverage(data: dict[str, Any]) -> CardCoverage:
    cid = str(data.get("card_id", data.get("id", data.get("cardId"))) or "").strip().upper()
    if data.get("known") is False or cid in {"", "UNKNOWN", "?", "UNKNOWN_CARD"}:
        return CardCoverage.OPAQUE
    raw = data.get("coverage", data.get("card_coverage"))
    if raw is not None:
        try:
            bound = CardCoverage(raw)
        except ValueError:
            return CardCoverage.OPAQUE
        if bound is not CardCoverage.EXACT:
            return bound
    # A client cannot promote an ID or a text heuristic into verified rules.
    card_type = str(data.get("card_type", data.get("type", ""))).upper()
    text = str(data.get("text") or data.get("cardText") or "").strip()
    if type(data.get("cost")) is not int or data["cost"] < 0:
        return CardCoverage.PARTIAL_PROXY
    if card_type == "MINION" and text:
        return CardCoverage.PARTIAL_PROXY
    effects = data.get("effects") or []
    if effects:
        if (not isinstance(effects, list) or not all(isinstance(v, str) for v in effects)
                or not set(effects) <= EFFECTS | {"aoe_enemies", "minion_only"}):
            return CardCoverage.PARTIAL_PROXY
        # Only explicit single-effect damage is sufficient to certify a spell.
        if (not text and card_type in {"", "SPELL"} and set(effects) == {"direct_damage"}
                and type(data.get("damage")) is int and data["damage"] > 0):
            return CardCoverage.EXACT
        return CardCoverage.PARTIAL_PROXY
    body = (type(data.get("attack")) is int and data["attack"] >= 0
            and type(data.get("health")) is int and data["health"] > 0)
    if (card_type in {"", "MINION"} and body and not data.get("mechanics")
            and not data.get("tags") and text in {"", "冲锋", "Charge"}):
        return CardCoverage.EXACT
    return CardCoverage.PARTIAL_PROXY


def card_from_payload(data: dict[str, Any]) -> Card:
    """Parse an API card while preserving the compact payload contract.

    ``card_from_json`` is the canonical parser and coverage classifier.  API
    snapshots historically also supplied explicit tags/effects and omitted
    ``can_attack``; retain those conventions without duplicating coverage logic.
    """
    card = card_from_json(data)
    card.tags.update(str(tag) for tag in data.get("tags", []))
    if data.get("taunt"):
        card.tags.add("Taunt")
    card.effects.update(str(effect) for effect in data.get("effects", []))
    if "can_attack" not in data:
        card.can_attack = True
    for field_name in (
        "can_attack", "attacks_remaining", "can_attack_face", "deathrattle_enemy_hero_damage",
        "deathrattle_draw",
    ):
        if field_name in data:
            setattr(card, field_name, bool(data[field_name]) if field_name in {"can_attack", "can_attack_face"} else int(data[field_name]))
    if "is_spell" in data:
        card.is_spell = bool(data["is_spell"])
    return card


def _coverage_rank(coverage: CardCoverage) -> int:
    return {CardCoverage.EXACT: 2, CardCoverage.PARTIAL_PROXY: 1, CardCoverage.OPAQUE: 0}[coverage]


def card_coverage_ratio(state: GameState) -> float:
    """Return the fraction of visible cards with exact symbolic coverage."""
    cards = [*state.hand, *state.board, *state.opponent_board]
    if not cards:
        return 1.0
    return sum(card.coverage is CardCoverage.EXACT for card in cards) / len(cards)


def coverage_ratio(state: GameState) -> float:
    return card_coverage_ratio(state)


def _state_card_coverage(state: GameState) -> CardCoverage:
    cards = [*state.hand, *state.board, *state.opponent_board]
    if not cards:
        return CardCoverage.EXACT
    rank = min(_coverage_rank(card.coverage) for card in cards)
    return (CardCoverage.EXACT if rank == 2 else CardCoverage.PARTIAL_PROXY if rank == 1 else CardCoverage.OPAQUE)


def card_coverage(state: GameState) -> dict[str, Any]:
    cards = [*state.hand, *state.board, *state.opponent_board]
    counts = {coverage.value: 0 for coverage in CardCoverage}
    for card in cards:
        counts[card.coverage.value] += 1
    return {"coverage_ratio": card_coverage_ratio(state), "counts": counts, "total": len(cards)}


def _number_before_damage(text: str) -> int:
    match = re.search(r"(\d+)\s*(?:damage|伤害)", text, re.I)
    return int(match.group(1)) if match else 0


def _remove_one_value(items: list[str], value: str) -> None:
    try:
        items.remove(value)
    except ValueError:
        pass


def _remove_one_card(cards: list[Card], card_id: str) -> None:
    for index, card in enumerate(cards):
        if card.card_id == card_id:
            cards.pop(index)
            return


class StreamingStateAdapter:
    """把 hslog Power.log、结构化事件与简化回放收敛为 GameState。"""

    def __init__(self) -> None:
        self._game_number = 0
        self.tracker_only = False
        self.mode_epoch = 0
        self.state_revision = 0
        self.log_health: str | None = None
        self.log_valid_until: float | None = None
        self.reset()

    def reset(self, match_id: str | None = None) -> None:
        # Offline puzzles may default to our turn. A live session never can.
        self.state = GameState(match_id=match_id, current_player="unknown")
        self._turn_evidence = "unknown"
        self._turn_entity: int | None = None
        self._flag_ahead = False
        self._observed_state: GameState | None = None
        self._observed_extra: tuple = ()
        self._loaded_ids: tuple[str, ...] = ()
        self.active_analysis = None
        self.completed_steps: list[str] = []
        self.events: list[dict[str, Any]] = []
        self.match_id = match_id
        self.last_gated_summary: dict[str, Any] | None = None
        self._last_reviewed_match = None
        self._hslog_parser: LogParser | None = None
        self._spectating = False
        self.parse_error = False
        self.instances = CardInstances()
        self._deck_draws: set[int] = set()
        self._concealed_ids: set[int] = set()
        self._non_original: set[int] = set()
        self._opponent_plays: dict[int, str] = {}
        self._opponent_action: packets.Block | None = None
        self.counters = TrackerCounters()
        self._probe: tuple[packets.Block, set[str]] | None = None
        self._starting_size = 30
        self._entered_turn: dict[int, int] = {}
        self._entity_cards: dict[int, str] = {}
        self._entity_tags: dict[int, dict] = {}
        self._visible_cards: dict[int, Card] = {}
        self._game_entity: int | None = None
        self._has_deck_snapshot: bool | None = None
        self._player_entities: dict[int, int] = {}
        self._my_player_id: int | None = None

    def sync_revision(self) -> int:
        """Observe a batch atomically. Wall time and analysis output are not game changes."""
        if self.log_health == "live" and self.log_valid_until is not None and time.time() >= self.log_valid_until:
            self.log_health = "stale"
        extra = (
            self.mode_epoch, self.parse_error, self.awaiting_player, self.action_player, self.log_health, self._loaded_ids,
            self.counters.enemy_fatigue, tuple(self.completed_steps[-20:]), self.opponent_evidence(),
            tuple((slot, tuple(sorted(excluded))) for slot, excluded in self.counters.secrets.items()),
            tuple((c.entity_id, c.zone, c.controller, c.card_id, c.source, c.entered_turn)
                  for c in self.instances.cards.values() if c.zone in {"HAND", "DECK", "PLAY"}),
        )
        if self._observed_state != self.state or self._observed_extra != extra:
            self.state_revision += 1
            self._observed_state, self._observed_extra = self.state.copy(), extra
            self.active_analysis = None
            self.last_gated_summary = None
        return self.state_revision

    @property
    def awaiting_player(self) -> bool:
        return self._spectating or (self._hslog_parser is not None and self._my_player_id is None)

    @property
    def action_player(self) -> str:
        if self.awaiting_player or self.parse_error or self.state.game_over:
            return "unknown"
        return self._turn_evidence if self.state.current_player == self._turn_evidence else "unknown"

    def apply(self, event: dict[str, Any] | str, log_name: str = "Power.log") -> GameState:
        if isinstance(event, str) and log_name.lower() == "power.log":
            self.consume_power_line(event)
        else:
            self._apply_event(self._parse_line(event) if isinstance(event, str) else event)
        self.sync_revision()
        return self.state

    def consume_power_line(self, line: str) -> bool:
        """Return whether a game event was consumed, excluding duplicated task-list records."""
        line = line.lstrip("\ufeff").rstrip("\r\n")
        if tokens.SPECTATOR_MODE_TOKEN in line[:48]:
            self.reset()
            self._spectating = not line.endswith((tokens.SPECTATOR_MODE_END_MODE, tokens.SPECTATOR_MODE_END_GAME))
            return False
        if self._spectating:
            return False
        record = LOG_RECORD.match(line)
        if not record:
            return self._apply_event(self._parse_line(line))
        if record["stream"] != "GameState":
            return False
        if record["method"] == "DebugPrintPower" and record["body"].strip() == "CREATE_GAME":
            self._game_number += 1
            self.reset(str(self._game_number))
            self._hslog_parser = LogParser()
        if self._hslog_parser is None or self.parse_error:
            return False
        try:
            return self._apply_power_line(line, record["body"])
        except PARSE_ERRORS:
            # A damaged game cannot provide reliable recommendations. Never log the raw line.
            self.parse_error = True
            self.last_gated_summary = None
            return False

    def sync_deck_size(self, initial: list[str] | None = None) -> None:
        if initial is not None:
            self._loaded_ids = tuple(initial)
            self._starting_size = len(initial) or 30
        if self._has_deck_snapshot:
            # A reconnect may have omitted all earlier draw transitions. After
            # the opening entity dump only count current friendly deck slots.
            self.state.deck_size = sum(c.controller == "me" and c.zone == "DECK"
                                       for c in self.instances.cards.values())
        else:
            self.state.deck_size = max(0, self._starting_size + self.instances.deck_delta("me"))
        self.state.opponent_deck_size = max(0, 30 + self.instances.deck_delta("opponent"))

    def _move_event(self, event: dict[str, Any], zone: str, source: str | None = None) -> None:
        owner = "me" if event.get("player", event.get("controller")) in {None, "me", "self", 1, "1"} else "opponent"
        cid = str(event.get("card_id") or event.get("cardId") or "")
        origin_hint = "generated" if event.get("generated") else event.get("origin")
        if origin_hint not in ("deck", "generated"):
            origin_hint = None
        eid = self.instances.event_id(event.get("entity_id"), owner, cid, source, origin_hint)
        origin = origin_hint or "deck"
        previous = self.instances.cards.get(eid)
        was_in_hand = previous is not None and previous.zone == "HAND"
        # Never identify evidence by matching a missing ID against a hidden slot.
        raw_id = event.get("entity_id")
        explicit = eid > 0 and (type(raw_id) is int or (isinstance(raw_id, str) and raw_id.isdecimal()))
        if explicit:
            if (origin_hint == "generated" or event.get("creator") or event.get("copied_from_entity_id")
                    or event.get("transformed") or event.get("origin") not in (None, "deck")
                    or (previous and previous.controller != owner)):
                self._non_original.add(eid)
            if origin_hint == "generated" or event.get("creator"):
                self._opponent_plays.pop(eid, None)
            if source == "DECK" and zone == "HAND":
                self._deck_draws.add(eid)
        if zone == "DECK" and not previous:
            origin = "generated"
        if zone == "PLAY" and previous and previous.zone == "PLAY" and previous.controller == owner:
            return
        item = self.instances.move(eid, cid, owner, zone, self.state.turn, origin=origin)
        self.sync_deck_size()
        if zone == "PLAY":
            eligible = (explicit and ((was_in_hand and eid in self._deck_draws) or origin_hint == "deck")
                        and item.original_owner == "opponent" and item.card_id == cid
                        and event.get("player", event.get("controller")) in ("opponent", "enemy", 2, "2")
                        and str(event.get("card_type", "")).upper() != "HERO_POWER")
            self._record_play(item.card_id or "", owner == "me", item.origin == "deck",
                              evidence_id=eid if eligible else None)
        if owner != "me":
            card = self._visible_cards.pop(eid, None)
            if card is not None:
                self.state.hand[:] = [c for c in self.state.hand if c is not card]
            return
        if zone == "HAND" and not was_in_hand and item.card_id:
            if source == "DECK" and item.origin == "deck":
                self.state.own_drawn_cards.append(item.card_id)
            card = Card(item.card_id, item.card_id, coverage=CardCoverage.PARTIAL_PROXY)
            self._visible_cards[eid] = card
            self.state.hand.append(card)
        elif zone != "HAND":
            card = self._visible_cards.pop(eid, None)
            if card is not None:
                self.state.hand[:] = [c for c in self.state.hand if c is not card]
            elif item.card_id and event.get("entity_id") is None:
                _remove_one_card(self.state.hand, item.card_id)
            if zone == "DECK" and was_in_hand and item.origin == "deck":
                _remove_one_value(self.state.own_drawn_cards, item.card_id or "")

    def _apply_event(self, event: dict[str, Any]) -> bool:
        kind = str(event.get("type", event.get("event", ""))).upper()
        if kind in {"TURN_START", "BEGIN_TURN", "TURN_BEGIN"}:
            if self._hslog_parser is not None:
                return False
            self.state.turn = int(event.get("turn", self.state.turn + 1))
            self.counters.start_turn(self.state.turn)
            self.state.mana = min(self.state.turn, 10)
            player = str(event.get("player", ""))
            self._turn_evidence = {"me": "me", "self": "me", "opponent": "opponent"}.get(player, "unknown")
            self.state.current_player = self._turn_evidence
        elif kind in {"PLAY_CARD", "CARD_PLAYED"}:
            if (event.get("player", event.get("controller")) not in {None, "me", "self", 1, "1"}
                    and (event.get("visible", True) not in (True, "true", "1")
                         or str(event.get("zone", "PLAY")).upper() not in ("PLAY", "GRAVEYARD"))):
                return False
            self._move_event(event, "PLAY", "HAND")
        elif kind in {"ATTACK", "ATTACKED"}:
            self.completed_steps.append(f"attack:{event.get('attacker', '')}")
        elif kind in {"DRAW", "CARD_DRAWN"}:
            self._move_event(event, "HAND", "DECK")
        elif kind in {"RETURN_TO_HAND", "BOUNCE"}:
            self._move_event(event, "HAND", "PLAY")
        elif kind in {"SHUFFLE_INTO_DECK", "SHUFFLE"}:
            self._move_event(event, "DECK", "HAND")
        elif kind == "GENERATE":
            self._move_event({**event, "generated": True}, "HAND")
        elif kind == "FATIGUE":
            value = max(0, int(event.get("value", "")))
            if event.get("player", "me") in {"me", "self", 1, "1"}:
                self.state.fatigue = value
            else:
                self.counters.enemy_fatigue = value
        elif kind in {"DAMAGE", "HERO_DAMAGE"}:
            amount = int(event.get("amount", event.get("damage", 0)))
            player = event.get("player", "me")
            _deal_hero_damage(self.state, amount, friendly=player in {"me", "self", 1, "1"})
        elif kind in {"GAME_START", "MATCH_START", "CREATE_GAME"}:
            match_id = event.get("match_id", event.get("matchId"))
            self.reset(str(match_id) if match_id is not None else None)
        elif kind in {"GAME_OVER", "MATCH_END", "GAME_END"}:
            self.completed_steps.append("game_over")
            self.state.game_over = True
        else:
            return False
        if (event.get("player", event.get("controller")) not in {None, "me", "self", 1, "1"}
                and kind not in {"PLAY_CARD", "CARD_PLAYED"}):
            event = {"type": kind, "player": "opponent"}
        self.events.append(event)
        return True

    def _apply_power_line(self, line: str, body: str) -> bool:
        parser = self._hslog_parser
        assert parser is not None
        # hslog 1.20 mutates the current packet for each tag= line. Consume the
        # delta, never mark a whole packet done or walk the growing tree again.
        ps = parser._parsing_state
        previous_block = ps.current_block
        packet = parser.read_line(line)
        if body.startswith("GameEntity EntityID="):
            self._game_entity = coerce_to_entity_id(ps.game_packet.entity)
        elif body.startswith("Player EntityID="):
            player = ps.entity_packet
            self._player_entities[coerce_to_entity_id(player.entity)] = player.player_id
            players = ps.game_packet.players
            humans = [p.player_id for p in players if p.lo != 0]
            if len(players) == 2 and len(humans) == 1:
                self._bind_player(humans[0])
        elif body.startswith("tag="):
            entity = ps.entity_packet
            eid = coerce_to_entity_id(entity.entity)
            tag, value = entity.tags[-1]
            if (tag == T.ZONE and value in (Zone.PLAY, Zone.GRAVEYARD)
                    and isinstance(entity, packets.ShowEntity) and entity.card_id):
                # A recruit can be revealed inside another card's POWER.
                # Only its own SHOW_ENTITY tags may authorize this transition.
                self._concealed_ids.discard(eid)
            self._update_tag(eid, tag, value)
        elif isinstance(packet, (packets.FullEntity, packets.ShowEntity, packets.ChangeEntity)):
            eid = coerce_to_entity_id(packet.entity)
            if isinstance(packet, packets.ChangeEntity):
                self._non_original.add(eid)
            self._entity_cards[eid] = packet.card_id or ""
            self._entity_tags.setdefault(eid, {}).update(initial_tags(packet))
            if isinstance(packet, packets.ShowEntity) and packet.card_id and (
                    self._entity_tags[eid].get(T.ZONE) in (Zone.PLAY, Zone.GRAVEYARD)
                    or (isinstance(previous_block, packets.Block) and previous_block.type == BlockType.PLAY
                        and previous_block.entity == eid)):
                self._concealed_ids.discard(eid)
            self._project_entity(eid)
        elif isinstance(packet, packets.TagChange):
            ref = packet.entity
            if isinstance(ref, PlayerReference):
                # Named player tags carry a lazy reference. Never guess whose
                # resources or turn an unresolved name represents.
                if ref.entity_id not in self._player_entities:
                    return False
                ref = coerce_to_entity_id(ref)
            if not isinstance(ref, int):
                return False
            self._update_tag(ref, packet.tag, packet.value)
        elif isinstance(packet, packets.HideEntity):
            self._entity_cards.pop(packet.entity, None)
            self._update_tag(packet.entity, T.ZONE, packet.zone)
        elif isinstance(packet, packets.Option) and packet.optype == "option" and packet.type == OptionType.POWER:
            # Opposing hero powers are also listed with error=REQ_YOUR_TURN.
            # A disabled option is never evidence of the local perspective.
            if packet.error is not None:
                return False
            # A local action's source identifies our controller. Targets, the
            # first player and arbitrary revealed cards are not ownership signals.
            tags = self._entity_tags.get(packet.entity, {}) if isinstance(packet.entity, int) else {}
            if tags.get(T.ZONE) == Zone.HAND or (tags.get(T.ZONE) == Zone.PLAY and tags.get(T.CARDTYPE) == CardType.HERO_POWER):
                self._bind_player(tags.get(T.CONTROLLER))
            if self._my_player_id is not None and self._has_deck_snapshot is None:
                self._has_deck_snapshot = any(c.controller == "me" and c.zone == "DECK"
                                              for c in self.instances.cards.values())
                self.sync_deck_size()
        elif isinstance(previous_block, packets.Block) and body in {"BLOCK_END", "ACTION_END"}:
            self._finish_block(previous_block)
        elif (ps.current_block is not previous_block and isinstance(ps.current_block, packets.Block)
              and ps.current_block.type == BlockType.PLAY):
            # hslog 1.20.0 updates current_block and returns None for BLOCK_START.
            packet = ps.current_block
            if not isinstance(previous_block, packets.Block):
                tags = self._entity_tags.get(packet.entity, {}) if isinstance(packet.entity, int) else {}
                self._opponent_action = packet if (
                    tags.get(T.ZONE) == Zone.HAND and tags.get(T.CONTROLLER) in self._player_entities.values()
                    and self._my_player_id is not None and tags[T.CONTROLLER] != self._my_player_id
                ) else None
            # Only a confirmed local play from hand can test an existing slot.
            self._probe = None
            if (self._my_player_id is not None and not isinstance(previous_block, packets.Block)
                    and isinstance(packet.entity, int) and len(self.counters.secrets) == 1
                    and self._entity_tags.get(packet.entity, {}).get(T.ZONE) == Zone.HAND
                    and self._entity_tags.get(packet.entity, {}).get(T.CONTROLLER) == self._my_player_id
                    and any(pid == self._my_player_id and self._entity_tags.get(eid, {}).get(T.CURRENT_PLAYER)
                            for eid, pid in self._player_entities.items())):
                self._probe = packet, next(iter(self.counters.secrets.values()))
        else:
            return body == "CREATE_GAME"
        return True

    def _bind_player(self, controller: int | None) -> None:
        if not controller or controller not in self._player_entities.values():
            return
        if self._my_player_id is not None:
            if controller != self._my_player_id:
                # Conflicting local action sources cannot establish a safe perspective.
                self.reset()
                self.parse_error = True
            return
        self._my_player_id = controller
        for eid in self._entity_tags:
            self._project_entity(eid)

    def _update_tag(self, eid: int, tag: T, value: int) -> None:
        tags = self._entity_tags.setdefault(eid, {})
        previous_zone = tags.get(T.ZONE)
        if tag == T.ZONE and previous_zone != value and value in (Zone.HAND, Zone.DECK, Zone.SECRET):
            # This can precede perspective binding. Moving to PLAY alone does
            # not establish that the cached identity was publicly revealed.
            self._concealed_ids.add(eid)
        if tag == T.ZONE and previous_zone == Zone.DECK and value == Zone.HAND:
            self._deck_draws.add(eid)
        if tag == T.CONTROLLER and tags.get(tag) and tags[tag] != value:
            self._non_original.add(eid)
        if value and tag in (T.CREATOR, T.COPIED_FROM_ENTITY_ID, T.TRANSFORMED_FROM_CARD,
                             T.PENDING_TRANSFORM_TO_CARD, T.TRANSFORM, T.TIMES_BEEN_TRANSFORMED,
                             T.REAL_TIME_TRANSFORM):
            self._non_original.add(eid)
            if tag in (T.CREATOR, T.COPIED_FROM_ENTITY_ID):
                self._opponent_plays.pop(eid, None)
        if tag == T.CURRENT_PLAYER and eid in self._player_entities and value == 1:
            if self._turn_entity is not None and eid != self._turn_entity:
                self._flag_ahead = True
            self._turn_entity = eid
        tags[tag] = value
        if tag == T.ZONE and previous_zone != value:
            self._entered_turn[eid] = self.state.turn
        if tag == T.TURN and eid == self._game_entity:
            # TURN and the two CURRENT_PLAYER updates may cross poll boundaries.
            # A completed switch can precede TURN. Otherwise wait for fresh proof.
            if value != self.state.turn:
                if not self._flag_ahead or value != self.state.turn + 1:
                    self._turn_entity = None
                    self.state.current_player = self._turn_evidence = "unknown"
                self._flag_ahead = False
            self.state.turn = max(1, int(value))
            self.counters.start_turn(self.state.turn)
        elif tag == T.STATE and eid == self._game_entity and value == State.COMPLETE:
            self._apply_event({"type": "GAME_OVER"})
        if (tag == T.ZONE and previous_zone == Zone.DECK and value == Zone.HAND
                and self._my_player_id is not None and tags.get(T.CONTROLLER) == self._my_player_id
                and self._entity_cards.get(eid)):
            self.state.own_drawn_cards.append(self._entity_cards[eid])
        self._project_entity(eid)

    def _project_entity(self, eid: int) -> None:
        if self._my_player_id is None:
            return
        tags = self._entity_tags.get(eid, {})
        if eid in self._player_entities:
            own = self._player_entities[eid] == self._my_player_id
            # The two flags can change in either order, even across polls.
            active = [entity for entity in self._player_entities
                      if self._entity_tags.get(entity, {}).get(T.CURRENT_PLAYER) == 1]
            self._turn_evidence = "unknown"
            if active == [self._turn_entity]:
                self._turn_evidence = "me" if self._player_entities[active[0]] == self._my_player_id else "opponent"
            self.state.current_player = self._turn_evidence
            if T.FATIGUE in tags:
                if own:
                    self.state.fatigue = max(0, tags[T.FATIGUE])
                else:
                    self.counters.enemy_fatigue = max(0, tags[T.FATIGUE])
            if own and T.RESOURCES in tags:
                self.state.mana = max(0, tags[T.RESOURCES] + tags.get(T.TEMP_RESOURCES, 0)
                                      - tags.get(T.RESOURCES_USED, 0) - tags.get(T.OVERLOAD_LOCKED, 0))
            return
        controller, zone, kind = tags.get(T.CONTROLLER), tags.get(T.ZONE), tags.get(T.CARDTYPE)
        card_id = self._entity_cards.get(eid)
        own = controller == self._my_player_id
        if own and card_id and zone in (Zone.PLAY, Zone.GRAVEYARD):
            # A friendly play is already visible without SHOW_ENTITY. It stays
            # public through a control change until it enters a hidden zone.
            self._concealed_ids.discard(eid)
        elif not own and eid in self._concealed_ids:
            card_id = None
        self.counters.secret(eid, bool(
            not own and controller in self._player_entities.values() and zone == Zone.SECRET
            and not any(tags.get(tag) for tag in (T.QUEST, T.SIDE_QUEST, T.QUESTLINE))
        ))
        if controller in self._player_entities.values() and zone is not None and (
            zone in {Zone.HAND, Zone.DECK} or eid in self.instances.cards
            or (zone == Zone.PLAY and kind == CardType.MINION)
        ):
            existing = self.instances.cards.get(eid)
            origin = "generated" if tags.get(T.CREATOR) or (own and card_id == "GAME_005") else "deck"
            if not existing and zone == Zone.PLAY:
                origin = "generated"
            before = (existing.zone, existing.controller, existing.origin) if existing else None
            item = self.instances.move(eid, card_id, "me" if own else "opponent",
                                       Zone(zone).name, self._entered_turn.get(eid, self.state.turn), origin=origin)
            if not existing and not own and zone == Zone.HAND and origin == "deck":
                item.source = "unknown"
            if before != (item.zone, item.controller, item.origin):
                self.sync_deck_size()
        destination = None
        if card_id and controller in self._player_entities.values():
            if zone == Zone.HAND and own:
                destination = self.state.hand
            elif zone == Zone.PLAY and kind == CardType.MINION:
                destination = self.state.board if own else self.state.opponent_board
            elif zone == Zone.PLAY and kind == CardType.HERO and T.HEALTH in tags:
                hp = tags[T.HEALTH] - tags.get(T.DAMAGE, 0)
                if own:
                    self.state.hero_health, self.state.hero_armor = hp, tags.get(T.ARMOR, 0)
                else:
                    self.state.opponent_health, self.state.opponent_armor = hp, tags.get(T.ARMOR, 0)

        card = self._visible_cards.get(eid)
        if card is not None and (destination is None or not any(item is card for item in destination)):
            for cards in (self.state.hand, self.state.board, self.state.opponent_board):
                if cards is not destination:
                    cards[:] = [item for item in cards if item is not card]
        if destination is None:
            self._visible_cards.pop(eid, None)
            return
        if card is None:
            card = self._visible_cards[eid] = Card(card_id, card_id, coverage=CardCoverage.PARTIAL_PROXY)
        if not any(item is card for item in destination):
            destination.append(card)
        card.name = card.card_id = card_id
        card.card_type = getattr(kind, "name", "")
        card.is_spell = kind == CardType.SPELL
        card.cost = tags.get(T.COST, 0)
        card.attack = tags.get(T.ATK, 0)
        card.health = tags.get(T.HEALTH, 0) - tags.get(T.DAMAGE, 0)
        card.tags = {name for key, name in POWER_KEYWORDS.items() if tags.get(key)}
        card.can_attack = not tags.get(T.EXHAUSTED, 0)

    def _finish_block(self, block: packets.Block) -> None:
        if not isinstance(block.entity, int) or self._my_player_id is None:
            return
        eid = block.entity
        if block.type == BlockType.ATTACK:
            self.completed_steps.append(f"attack:{eid}")
        elif block.type == BlockType.PLAY:
            # The public reveal may occur inside PLAY, after BLOCK_START.
            tags = self._entity_tags.get(eid, {})
            controller, card_id = tags.get(T.CONTROLLER), self._entity_cards.get(eid)
            from_enemy_hand = block is self._opponent_action
            if from_enemy_hand:
                self._opponent_action = None
                # A failed/cancelled play may leave the revealed card in hand.
                if tags.get(T.ZONE) in (Zone.HAND, Zone.DECK, Zone.SECRET):
                    self._concealed_ids.add(eid)
            if not card_id or controller not in self._player_entities.values() or tags.get(T.CARDTYPE) == CardType.HERO_POWER:
                return
            own = controller == self._my_player_id
            if not own and (eid in self._concealed_ids or tags.get(T.ZONE) not in {Zone.PLAY, Zone.GRAVEYARD}):
                return
            if own and self._probe and self._probe[0] is block:
                self._check_secret(block, tags)
                self._probe = None
            instance = self.instances.cards.get(eid)
            # A previously cached hidden ID is not evidence of what was played.
            # Require a reveal of this entity in the public action itself.
            eligible = (from_enemy_hand and instance and instance.original_owner == "opponent"
                        and eid in self._deck_draws
                        and any(isinstance(p, packets.ShowEntity) and p.entity == eid and p.card_id == card_id
                                for p in block.packets))
            self._record_play(card_id, own, instance is None or instance.origin == "deck",
                              evidence_id=eid if eligible else None)

    def _check_secret(self, block: packets.Block, tags: dict) -> None:
        slots = self.counters.secrets
        if len(slots) != 1 or self._probe is None or self._probe[1] is not next(iter(slots.values())):
            return
        # Do not eliminate on an intervening trigger, a counter, a full enemy
        # board, a locked slot, or a missing resolution of the played card.
        if (any(isinstance(p, packets.Block) for p in block.packets)
                or any(t.get(T.SECRET_LOCKED) for t in self._entity_tags.values())
                or tags.get(T.COUNTER) or self.state.current_player != "me"):
            return
        if tags.get(T.CARDTYPE) == CardType.SPELL and tags.get(T.ZONE) == Zone.GRAVEYARD:
            self.counters.exclude("spell")
        if (tags.get(T.CARDTYPE) == CardType.MINION and tags.get(T.ZONE) == Zone.PLAY
                and len(self.state.opponent_board) < 7):
            self.counters.exclude("minion")

    def opponent_evidence(self) -> tuple[str, ...]:
        """Public original-card plays in first-play order, one observation per instance."""
        return tuple(self._opponent_plays.values())

    def _record_play(self, card_id: str, own: bool, original: bool, *, evidence_id: int | None = None) -> None:
        if not card_id:
            return
        if (not own and original and evidence_id is not None and evidence_id not in self._non_original
                and card_id.strip().upper() not in {"", "?", "UNKNOWN", "UNKNOWN_CARD", "GAME_005"}):
            self._opponent_plays.setdefault(evidence_id, card_id)
        (self.state.own_played_cards if own else self.state.opponent_played_cards).append(card_id)
        self.state.played_cards.append(card_id)
        self.completed_steps.append(f"play:{card_id}")
        if own and original:
            _remove_one_value(self.state.own_drawn_cards, card_id)

    @staticmethod
    def _parse_line(line: str) -> dict[str, Any]:
        text = line.strip()
        if not text:
            return {"type": ""}
        match = re.match(r"^(?P<kind>[A-Z_]+)(?::|\s+)?\s*(?P<rest>.*)$", text)
        if not match:
            return {"type": text}
        event: dict[str, Any] = {"type": match.group("kind")}
        for token in match.group("rest").split():
            if "=" in token:
                key, value = token.split("=", 1)
                try:
                    event[key] = int(value)
                except ValueError:
                    event[key] = value.strip("\"'")
        return event


def hand_probability(remaining_copies: int, deck_size: int, draws: int) -> float:
    if deck_size <= 0 or remaining_copies <= 0 or draws <= 0:
        return 0.0
    draws = min(draws, deck_size)
    remaining_copies = min(remaining_copies, deck_size)
    miss = math.comb(deck_size - remaining_copies, draws) / math.comb(deck_size, draws) if draws <= deck_size - remaining_copies else 0.0
    return 1.0 - miss


STRATEGY_WEIGHTS: dict[str, dict[str, float]] = {
    "快攻": {"face_damage": 1.5, "board": 0.8, "safety": 0.25, "resource": 0.1},
    "节奏": {"face_damage": 0.9, "board": 1.2, "safety": 0.7, "resource": 0.6},
    "控场": {"face_damage": 0.3, "board": 1.0, "safety": 1.5, "resource": 1.0},
    "贪婪": {"face_damage": 0.6, "board": 0.7, "safety": 0.5, "resource": 1.5},
}


def evaluate_state(state: GameState, strategy: str = "节奏", alpha: float = 0.7, weights: dict[str, float] | None = None) -> float:
    selected = weights or STRATEGY_WEIGHTS.get(strategy, STRATEGY_WEIGHTS["节奏"])
    board_value = sum(card.attack + card.health * 0.35 + _keyword_value(card) for card in state.board)
    enemy_value = sum(card.attack + card.health * 0.2 for card in state.opponent_board)
    face = 30 - state.opponent_health
    safety = state.hero_health - sum(card.attack for card in state.opponent_board)
    resource = state.deck_size + len(state.hand) - state.opponent_deck_size
    heuristic = (selected["face_damage"] * face + selected["board"] * board_value +
                 selected["safety"] * safety - 0.2 * enemy_value + selected["resource"] * resource)
    return alpha * heuristic + (1.0 - alpha) * (face + board_value - enemy_value + safety * 0.2)


def _keyword_value(card: Card) -> float:
    return sum(value for tag, value in {
        "Taunt": 0.8, "Divine Shield": 1.0, "Rush": 0.7, "Charge": 1.2,
        "Lifesteal": 0.8, "Poisonous": 1.0, "Reborn": 0.9,
        "Windfury": 1.0, "Spell Damage": 0.5,
    }.items() if tag in card.tags)


def _spell_damage_bonus(state: GameState) -> int:
    return sum(card.spell_damage for card in state.board)


def _deal_hero_damage(state: GameState, amount: int, *, friendly: bool = False) -> int:
    """Return damage absorbed by armor and health together."""
    amount = max(0, amount)
    armor = state.hero_armor if friendly else state.opponent_armor
    absorbed = min(armor, amount)
    lost = min(state.hero_health if friendly else state.opponent_health, amount - absorbed)
    if friendly:
        state.hero_armor -= absorbed
        state.hero_health -= lost
    else:
        state.opponent_armor -= absorbed
        state.opponent_health -= lost
    return absorbed + lost


def _deal_minion_damage(target: Card, amount: int, poisonous: bool = False) -> int:
    # Leave casualties in place until both sides of combat (or the whole AoE) resolve.
    if amount <= 0:
        return 0
    if "Divine Shield" in target.tags:
        target.tags.remove("Divine Shield")
        return 0
    target.health = 0 if poisonous else target.health - amount
    return amount


def _remove_dead_minions(state: GameState) -> None:
    dead = [card for card in state.board if card.health <= 0]
    state.board = [card for card in state.board if card.health > 0]
    state.opponent_board = [card for card in state.opponent_board if card.health > 0]
    for card in dead:
        if card.deathrattle_enemy_hero_damage > 0:
            _deal_hero_damage(state, card.deathrattle_enemy_hero_damage)
        for _ in range(card.deathrattle_draw):
            _draw_card(state)


def _trigger_wild_pyromancer(state: GameState) -> None:
    if not any(card.name in {"狂野炎术师", "Wild Pyromancer"} for card in state.board):
        return
    for board in (state.board, state.opponent_board):
        for card in board:
            _deal_minion_damage(card, 1)
    _remove_dead_minions(state)


def _draw_card(state: GameState) -> None:
    if state.deck:
        drawn = state.deck.pop(0)
        if len(state.hand) < 10:
            state.hand.append(drawn)
        state.deck_size = len(state.deck)
        return
    if state.deck_size > 0:
        state.deck_size -= 1
        return
    state.fatigue += 1
    _deal_hero_damage(state, state.fatigue, friendly=True)


def advance_turn(state: GameState) -> GameState:
    """Start the next turn on the incoming player's projection (one hand and deck)."""
    result = state.copy()
    result.turn += 1
    result.current_player = "opponent" if state.current_player == "me" else "me"
    cap = state.mana if state.max_mana is None else state.max_mana
    result.mana = result.max_mana = min(10, cap + 1)
    result.hero_power_available = result.hero_can_attack = True
    result.hero_attacks_remaining = 1
    for unit in result.board:
        unit.can_attack = unit.can_attack_face = True
        unit.attacks_remaining = 2 if "Windfury" in unit.tags else 1
    _draw_card(result)
    return result


def _armed(state: GameState) -> bool:
    return (state.hero_can_attack and state.hero_attacks_remaining > 0
            and state.hero_weapon_attack > 0 and state.hero_weapon_durability > 0)


def _damage_targets(state: GameState, *, minion_only: bool = False) -> Iterable[Card]:
    yield from state.opponent_board
    # Preserve the existing face-spell/power action space except for friendly deathrattles.
    for card in state.board:
        if minion_only or card.deathrattle_enemy_hero_damage or card.deathrattle_draw:
            yield card


def _board_full_for(state: GameState, card: Card) -> bool:
    implicit_minion = not card.card_type and not card.is_spell and card.effects.isdisjoint(EFFECTS)
    return len(state.board) >= 7 and (card.card_type == "MINION" or implicit_minion)


def legal_actions(state: GameState) -> list[Action]:
    actions = [Action("pass", description="结束回合")]
    taunts = [card for card in state.opponent_board if card.taunt]
    for card in state.hand:
        if card.cost > state.mana or _board_full_for(state, card):
            continue
        if "direct_damage" in card.effects:
            minion_only = "minion_only" in card.effects
            if not minion_only:
                actions.append(Action("play", card.card_id, "enemy_hero", description=f"使用 {card.name} → 敌方英雄"))
            actions.extend(Action("play", card.card_id, target.card_id, description=f"使用 {card.name} → {target.name}")
                           for target in _damage_targets(state, minion_only=minion_only))
        elif "single_removal" in card.effects or "aoe" in card.effects:
            actions.append(Action("play", card.card_id, "enemy_board", description=f"使用 {card.name}"))
        elif "buff" in card.effects:
            for target in state.board:
                actions.append(Action("play", card.card_id, target.card_id, description=f"使用 {card.name} → {target.name}"))
        else:
            actions.append(Action("play", card.card_id, description=f"使用 {card.name}"))
    if (
        state.hero_power_available
        and state.hero_power_damage > 0
        and state.mana >= state.hero_power_cost
    ):
        actions.append(Action("hero_power", target="enemy_hero", attack=state.hero_power_damage, description="使用英雄技能 → 敌方英雄"))
        actions.extend(
            Action("hero_power", target=target.card_id, attack=state.hero_power_damage, description=f"使用英雄技能 → {target.name}")
            for target in _damage_targets(state)
        )
    if _armed(state):
        for target in taunts or [*state.opponent_board, None]:
            actions.append(Action("hero_attack", target=target.card_id if target else "enemy_hero",
                                  attack=state.hero_weapon_attack, description=f"英雄攻击 → {target.name if target else '敌方英雄'}"))
    for card in state.board:
        if card.attack > 0 and card.can_attack and card.attacks_remaining > 0:
            targets = taunts or state.opponent_board
            if card.can_attack_face and not taunts:
                targets = [*targets, None]
            for target in targets:
                target_id = target.card_id if target else "enemy_hero"
                actions.append(Action("attack", card.card_id, target_id, card.attack,
                                      f"{card.name} 攻击 {target.name if target else '英雄'}"))
    return actions


def _action_key(action: Action) -> tuple[str, str | None, str | None]:
    return action.kind, action.card_id, action.target


def _is_legal_action(state: GameState, action: Action) -> bool:
    if action.kind == "pass":
        return action.card_id is None and action.target is None
    if action.kind == "play" and action.card_id is not None:
        card = next((candidate for candidate in state.hand if candidate.card_id == action.card_id), None)
        if card is None or card.cost > state.mana or _board_full_for(state, card):
            return False
        if "single_removal" in card.effects:
            valid_targets = {enemy.card_id for enemy in state.opponent_board}
            return action.target in valid_targets or action.target == "enemy_board"
        if "aoe" in card.effects:
            # Some legacy callers represent an all-enemy spell as face-targeted
            # even though the resolver applies its effect globally.
            return action.target in {None, "enemy_board", "enemy_hero"}
    return _action_key(action) in {_action_key(candidate) for candidate in legal_actions(state)}


def apply_action(state: GameState, action: Action) -> GameState:
    if not isinstance(action, Action) or not _is_legal_action(state, action):
        return state.copy()
    next_state = state.copy()
    if action.kind == "play" and action.card_id:
        card = next((candidate for candidate in next_state.hand if candidate.card_id == action.card_id), None)
        if card is None or card.cost > next_state.mana or _board_full_for(next_state, card):
            return next_state
        # Replay can receive arbitrary actions, including ones absent from legal_actions().
        damage_target = None
        if "direct_damage" in card.effects and "aoe" not in card.effects:
            minion_only = "minion_only" in card.effects
            if action.target != "enemy_hero":
                targets = _damage_targets(next_state, minion_only=minion_only)
                damage_target = next((t for t in targets if t.card_id == action.target), None)
            if minion_only and damage_target is None:
                return next_state
        next_state.hand.remove(card)
        next_state.mana -= card.cost
        is_spell = card.is_spell or card.card_type == "SPELL" or (
            not card.card_type and bool(card.effects & {"direct_damage", "aoe", "draw", "heal", "single_removal", "buff"})
        )
        if "aoe" in card.effects:
            damage = max(card.damage, 1) + _spell_damage_bonus(next_state)
            for enemy in next_state.opponent_board:
                _deal_minion_damage(enemy, damage, "Poisonous" in card.tags)
            if "aoe_all_minions" in card.effects:
                for ally in next_state.board:
                    _deal_minion_damage(ally, damage, "Poisonous" in card.tags)
            if "aoe_enemies" in card.effects:
                _deal_hero_damage(next_state, damage)
        elif "single_removal" in card.effects and action.target:
            next_state.opponent_board = [enemy for enemy in next_state.opponent_board if enemy.card_id != action.target]
        elif "direct_damage" in card.effects:
            damage = max(card.damage, card.attack, 1) + _spell_damage_bonus(next_state)
            if action.target == "enemy_hero":
                damage = _deal_hero_damage(next_state, damage)
            elif damage_target is not None:
                damage = _deal_minion_damage(damage_target, damage, "Poisonous" in card.tags)
            else:
                damage = 0
            if "Lifesteal" in card.tags:
                next_state.hero_health = min(30, next_state.hero_health + damage)
        elif "draw" in card.effects:
            _draw_card(next_state)
            if card.card_type == "MINION":
                card.can_attack = False
                card.attacks_remaining = 0
                next_state.board.append(card)
        elif "heal" in card.effects:
            next_state.hero_health = min(30, next_state.hero_health + max(1, card.damage or card.health or 2))
        elif "buff" in card.effects:
            target = next((minion for minion in next_state.board if minion.card_id == action.target), None)
            if target:
                target.attack += card.buff_attack or card.attack
                target.health += card.buff_health or card.health
        elif is_spell:
            pass
        else:
            card.can_attack = "Charge" in card.tags or "Rush" in card.tags
            card.attacks_remaining = 2 if "Windfury" in card.tags else 1
            card.can_attack_face = "Rush" not in card.tags
            next_state.board.append(card)
        if is_spell:
            # Resolve spell casualties before surviving after-cast triggers.
            _remove_dead_minions(next_state)
            _trigger_wild_pyromancer(next_state)
            return next_state
    elif action.kind == "hero_power":
        if (not next_state.hero_power_available or next_state.mana < next_state.hero_power_cost
                or action.target is None):
            return next_state
        next_state.mana -= next_state.hero_power_cost
        next_state.hero_power_available = False
        if action.target == "enemy_hero":
            _deal_hero_damage(next_state, next_state.hero_power_damage)
        else:
            target = next((t for t in _damage_targets(next_state) if t.card_id == action.target), None)
            if target:
                _deal_minion_damage(target, next_state.hero_power_damage)
    elif action.kind == "hero_attack":
        if not _armed(next_state):
            return next_state
        defender = next((c for c in next_state.opponent_board if c.card_id == action.target), None)
        if any(c.taunt for c in next_state.opponent_board) and not (defender and defender.taunt):
            return next_state
        if action.target == "enemy_hero":
            _deal_hero_damage(next_state, next_state.hero_weapon_attack)
        elif defender:
            _deal_minion_damage(defender, next_state.hero_weapon_attack)
            _deal_hero_damage(next_state, defender.attack, friendly=True)
        else:
            return next_state
        next_state.hero_weapon_durability -= 1
        if not next_state.hero_weapon_durability:
            next_state.hero_weapon_attack = 0
        next_state.hero_attacks_remaining -= 1
        next_state.hero_can_attack = next_state.hero_attacks_remaining > 0
    elif action.kind == "attack":
        attacker = next((card for card in next_state.board if card.card_id == action.card_id), None)
        taunts = [card for card in next_state.opponent_board if card.taunt]
        if not attacker or attacker.attack <= 0 or not attacker.can_attack or attacker.attacks_remaining <= 0:
            return next_state
        if action.target == "enemy_hero":
            if taunts or not attacker.can_attack_face:
                return next_state
            attacker.attacks_remaining -= 1
            attacker.can_attack = attacker.attacks_remaining > 0
            attacker.can_attack_face = attacker.attacks_remaining > 0
            dealt = _deal_hero_damage(next_state, attacker.attack)
            if "Lifesteal" in attacker.tags:
                next_state.hero_health = min(30, next_state.hero_health + dealt)
        else:
            defender = next((card for card in next_state.opponent_board if card.card_id == action.target), None)
            if defender is None or (taunts and not defender.taunt):
                return next_state
            attacker.attacks_remaining -= 1
            attacker.can_attack = attacker.attacks_remaining > 0
            attacker.can_attack_face = attacker.can_attack_face and attacker.can_attack
            dealt = _deal_minion_damage(defender, attacker.attack, "Poisonous" in attacker.tags)
            _deal_minion_damage(attacker, defender.attack, "Poisonous" in defender.tags)
            if "Lifesteal" in attacker.tags:
                next_state.hero_health = min(30, next_state.hero_health + dealt)
    _remove_dead_minions(next_state)
    return next_state


def _state_signature(state: GameState) -> tuple[Any, ...]:
    def cards(items: list[Card]) -> tuple[tuple[Any, ...], ...]:
        return tuple(sorted(
            (
                card.card_id,
                card.cost,
                card.attack,
                card.health,
                tuple(sorted(card.tags)),
                tuple(sorted(card.effects)),
                card.card_class,
                card.damage,
                card.spell_damage,
                card.can_attack,
                card.attacks_remaining,
                card.card_type,
                card.buff_attack,
                card.buff_health,
                card.is_spell,
                card.can_attack_face,
                card.deathrattle_enemy_hero_damage,
                card.deathrattle_draw,
                card.coverage.value,
            )
            for card in items
        ))

    return (
        state.turn,
        state.mana,
        state.hero_health,
        state.opponent_health,
        cards(state.hand),
        cards(state.board),
        cards(state.opponent_board),
        tuple(cards([card])[0] for card in state.deck),
        state.deck_size,
        state.fatigue,
        state.my_hero_attack,
        state.hero_power_cost,
        state.hero_power_damage,
        state.hero_power_available,
        state.hero_armor, state.opponent_armor, state.hero_weapon_attack, state.hero_weapon_durability,
        state.opponent_weapon_attack, state.opponent_weapon_durability, state.hero_can_attack,
        state.hero_attacks_remaining, state.current_player, state.max_mana,
    )


def state_signature(state: GameState) -> tuple[Any, ...]:
    """公开的、置换无关的残局搜索状态签名。"""
    return _state_signature(state)


def _damage_upper_bound(state: GameState) -> int:
    """Return a deliberately optimistic one-turn face-damage bound for safe pruning."""
    if any(c.deathrattle_draw for c in state.board) or any(c.deathrattle_draw for c in state.hand):
        # The hand alone cannot bound a draw chain. Applied face damage is capped at current HP.
        return state.opponent_health
    spell_damage = _spell_damage_bonus(state)
    spell_damage += sum(
        max(0, card.spell_damage)
        for card in state.hand
        if card.cost <= state.mana
    )
    total = max(0, state.my_hero_attack)
    if _armed(state):
        total += state.hero_weapon_attack * state.hero_attacks_remaining
    total += sum(max(0, card.deathrattle_enemy_hero_damage) for card in state.board)
    buff_swings = max((card.attacks_remaining for card in state.board if card.can_attack), default=1)
    if any({"Charge", "Windfury"} <= card.tags for card in state.hand):
        buff_swings = max(buff_swings, 2)
    total += sum(
        max(0, card.attack) * max(0, card.attacks_remaining)
        for card in state.board
        if card.can_attack and card.can_attack_face
    )
    for card in state.hand:
        if card.cost > state.mana:
            continue
        total += max(0, card.deathrattle_enemy_hero_damage)
        if ("direct_damage" in card.effects and "minion_only" not in card.effects) or "aoe_enemies" in card.effects:
            total += max(card.damage, card.attack, 1) + spell_damage
        if "Charge" in card.tags and "Rush" not in card.tags:
            total += max(0, card.attack) * (2 if "Windfury" in card.tags else 1)
        if "buff" in card.effects:
            total += max(card.buff_attack, card.attack, 0) * max(1, buff_swings)
    if state.hero_power_available and state.mana >= state.hero_power_cost:
        total += max(0, state.hero_power_damage)
    return total


def can_act(state: GameState) -> bool:
    return (state.current_player == "me" and not state.game_over
            and state.hero_health > 0 and state.opponent_health > 0)


def _advance_action(state: GameState, action: Action) -> GameState | None:
    """Resolve a generated legal action. Pass ends the line without advancing the turn."""
    if action.kind == "pass":
        return state
    updated = apply_action(state, action)
    return updated if updated != state else None


def replay_turn(state: GameState, actions: Iterable[Action]) -> GameState | None:
    """Return the final position for an executable nonempty line, or None."""
    current = state
    previous = None
    for action in actions:
        if previous is not None and previous.kind == "pass":
            return None
        if not can_act(current) or not isinstance(action, Action):
            return None
        # External callers may omit the display name and attack preview.
        key = _action_key(action)
        legal = next((a for a in legal_actions(current) if _action_key(a) == key), None)
        if legal is None:
            return None
        updated = _advance_action(current, legal)
        if updated is None:
            return None
        current, previous = updated, legal
    return current if previous is not None else None


def solve_lethal(
    state: GameState,
    max_solutions: int = 20,
    max_nodes: int = 4000,
) -> PuzzleSolution:
    if max_solutions < 1 or max_nodes < 1:
        raise ValueError("max_solutions and max_nodes must be at least 1")
    initial_mana = state.mana
    initial_health = state.opponent_health
    coverage = _state_card_coverage(state)
    upper_bound = _damage_upper_bound(state)
    if coverage is not CardCoverage.EXACT or state.secrets or not can_act(state):
        # Proxies can estimate damage but cannot certify lethal.
        return PuzzleSolution(False, max_damage=min(upper_bound, max(0, initial_health - 1)),
                              damage=min(upper_bound, max(0, initial_health - 1)),
                              upper_bound=upper_bound, prepruned=True)
    if not any("draw" in card.effects for card in state.hand) and upper_bound < initial_health:
        return PuzzleSolution(False, upper_bound=upper_bound, prepruned=True)

    solutions: list[tuple[list[Action], int]] = []
    max_damage = 0
    nodes = 0
    deduplicated = 0
    visited: set[tuple[Any, ...]] = set()

    def visit(current: GameState, actions: list[Action]) -> None:
        nonlocal nodes, deduplicated, max_damage
        if nodes >= max_nodes or len(solutions) >= max_solutions:
            return
        if current.hero_health <= 0 or _state_card_coverage(current) is not CardCoverage.EXACT:
            return
        max_damage = max(max_damage, initial_health - current.opponent_health)
        if current.opponent_health <= 0:
            solutions.append((actions, initial_mana - current.mana))
            return
        if not can_act(current):
            return
        signature = _state_signature(current)
        if signature in visited:
            deduplicated += 1
            return
        visited.add(signature)
        nodes += 1
        for action in legal_actions(current):
            if action.kind == "pass":
                continue
            updated = _advance_action(current, action)
            if updated is not None and _state_signature(updated) != signature:
                visit(updated, [*actions, action])

    visit(state, [])
    solutions.sort(key=lambda item: (item[1], len(item[0])))
    return PuzzleSolution(
        bool(solutions),
        solutions[0][0] if solutions else [],
        [actions for actions, _ in solutions],
        solutions[0][1] if solutions else 0,
        max_damage,
        initial_health if solutions else max_damage,
        nodes,
        deduplicated,
        upper_bound,
        False,
    )


def _lethal_first(
    state: GameState,
    strategy: str,
    deadline: float,
    max_nodes: int = 4000,
) -> tuple[float, list[Action]]:
    if not can_act(state):
        return 0, []
    best_damage = 0
    best_actions: list[Action] = []
    visited: set[tuple[int, tuple[str, ...], tuple[str, ...]]] = set()
    nodes = 0

    def visit(current: GameState, actions: list[Action]) -> None:
        nonlocal best_damage, best_actions, nodes
        if current.hero_health <= 0 or nodes >= max_nodes or time.perf_counter() > deadline:
            return
        nodes += 1
        damage = state.opponent_health - current.opponent_health
        if current.opponent_health <= 0:
            best_damage = 10_000
            best_actions = actions
            return
        if damage > best_damage:
            best_damage, best_actions = damage, actions
        if not can_act(current):
            return
        hand_key = tuple(sorted(card.card_id for card in current.hand))
        board_key = tuple(sorted(f"{card.card_id}:{card.health}:{card.can_attack}:{','.join(sorted(card.tags))}" for card in current.board))
        enemy_key = tuple(sorted(f"{card.card_id}:{card.health}:{','.join(sorted(card.tags))}" for card in current.opponent_board))
        key = (current.mana, hand_key, board_key, enemy_key, current.opponent_health,
               current.opponent_armor, current.hero_weapon_durability, current.hero_attacks_remaining)
        if key in visited:
            return
        visited.add(key)
        options = [action for action in legal_actions(current) if action.kind != "pass"]
        options.sort(key=lambda action: (
            0 if action.kind == "attack" and action.target == "enemy_hero" else
            0 if action.kind == "play" and next(("direct_damage" in c.effects or "Charge" in c.tags for c in current.hand if c.card_id == action.card_id), False) else 1,
            -action.attack,
        ))
        for action in options:
            updated = _advance_action(current, action)
            if updated is None:
                continue
            if (updated.mana == current.mana and updated.opponent_health == current.opponent_health
                    and updated.opponent_armor == current.opponent_armor and updated.opponent_board == current.opponent_board):
                continue
            visit(updated, [*actions, action])

    visit(state, [])
    return best_damage, best_actions


def plan_routes(
    state: GameState,
    strategy: str = "节奏",
    beam_width: int = 8,
    depth: int = 3,
    max_routes: int = 3,
) -> list[Route]:
    if max_routes < 1:
        raise ValueError("max_routes must be positive")
    if not can_act(state):
        return []
    max_routes = min(max_routes, 5)
    start = time.perf_counter()
    deadline = start + 0.22
    lethal_damage, lethal_actions = _lethal_first(state, strategy, deadline)
    exact = _state_card_coverage(state) is CardCoverage.EXACT and not state.secrets
    candidates: list[tuple[GameState, list[Action]]] = [(state, [])]
    for _ in range(depth):
        expanded: list[tuple[GameState, list[Action]]] = []
        for current, actions in candidates:
            if not can_act(current) or (actions and actions[-1].kind == "pass"):
                expanded.append((current, actions))
                continue
            for action in legal_actions(current):
                next_state = _advance_action(current, action)
                if next_state is not None:
                    expanded.append((next_state, [*actions, action]))
        expanded.sort(key=lambda pair: (pair[0].opponent_health <= 0 < pair[0].hero_health,
                                        evaluate_state(pair[0], strategy)), reverse=True)
        candidates = expanded[:max(1, beam_width)]
        if time.perf_counter() > deadline:
            break
    if lethal_actions:
        lethal_state = replay_turn(state, lethal_actions)
        if lethal_state is not None:
            candidates.insert(0, (lethal_state, lethal_actions))
    routes: list[Route] = []
    seen: set[tuple[str, ...]] = set()
    for final, actions in candidates:
        if not actions:
            continue
        signature = tuple(action.description for action in actions)
        if signature in seen:
            continue
        seen.add(signature)
        won = (exact and final.opponent_health <= 0 < final.hero_health
               and _state_card_coverage(final) is CardCoverage.EXACT)
        lethal = 1.0 if won else min(0.99, max(0.0, lethal_damage / max(final.opponent_health, 1) / 3))
        threat = sum(card.attack for card in final.opponent_board)
        die_next = min(0.99, max(0.0, (threat + 4 - final.hero_health) / max(final.hero_health, 1)))
        label = "极限斩杀" if won else ("稳健防斩杀" if die_next > 0.65 else "节奏施压")
        routes.append(Route(label, actions, evaluate_state(final, strategy), lethal, die_next,
                            [f"评估分 {evaluate_state(final, strategy):.2f}",
                             f"coverage_ratio={final.coverage_ratio:.3f}"], ["effect_simulator", "lethal_dfs", "beam_search"]))
    return sorted(routes, key=lambda route: (route.label == "极限斩杀", route.score), reverse=True)[:max_routes]


def candidate_lines(
    state: GameState,
    strategy: str = "节奏",
    beam_width: int = 8,
    depth: int = 3,
    top_k: int = 3,
) -> list[CandidateLine]:
    if not 3 <= top_k <= 5:
        raise ValueError("top_k must be in [3, 5]")
    routes = plan_routes(state, strategy, beam_width, depth, top_k)
    coverage = _state_card_coverage(state)
    lines = []
    for line_id, route in enumerate(routes):
        final = state
        for action in route.actions:
            final = apply_action(final, action)
        value = evaluate_state(final, strategy)
        lines.append(CandidateLine(
            line_id=line_id, label=route.label,
            actions=tuple(action.description for action in route.actions),
            j_risk=value, cvar=value - route.die_next_turn_probability,
            mean_value=value, die_next_turn_probability=route.die_next_turn_probability,
            lethal_probability=route.lethal_probability, card_coverage=coverage,
        ))
    return lines


def read_archetype(cards_played: Iterable[str], archetypes: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    observed = set(cards_played)
    scored = []
    for name, data in archetypes.items():
        signature = set(data.get("signature", []))
        hits = len(observed & signature)
        prior = max(0.001, float(data.get("prior", 0.1)))
        posterior = prior * (1 + hits) / (1 + len(signature))
        decay = float(data.get("aoe_decay", 1.0))
        if not hits:
            posterior *= max(0.05, min(1.0, decay))
        scored.append({"archetype": name, "posterior": posterior, "key_answers": data.get("answers", []), "hits": hits})
    total = sum(item["posterior"] for item in scored) or 1.0
    for item in scored:
        item["posterior"] /= total
    return sorted(scored, key=lambda item: item["posterior"], reverse=True)[:2]


def anti_lethal(state: GameState, archetypes: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    attack = sum(card.attack for card in state.opponent_board)
    taunts = sum(card.health for card in state.board if card.taunt)
    blocked = min(attack, sum(card.attack for card in state.board if card.taunt))
    hero_power = max(0, state.opponent_hero_attack)
    threat = max(0, attack - blocked) + hero_power
    risk = min(0.99, max(0.0, (threat + 4) / max(state.hero_health, 1)))
    level = "red" if risk > 0.65 else ("yellow" if risk > 0.35 else "green")
    combos = []
    for archetype in (archetypes or []):
        if archetype["posterior"] >= 0.2:
            for answer in archetype.get("key_answers", []):
                combos.append({"archetype": archetype["archetype"], "cards": [answer], "probability": round(archetype["posterior"] * 0.25, 3)})
    if threat + 4 >= state.hero_health:
        combos.insert(0, {"archetype": "board_lethal", "cards": [f"场攻 {attack}", f"英雄攻击 {hero_power}"], "probability": round(risk, 3)})
    outs = ["清除高攻随从", "架起嘲讽"] if risk > 0.35 else []
    return {"risk": risk, "level": level, "threat": threat, "taunt_health": taunts, "outs": outs, "lethal_combinations": combos}


def monte_carlo_outs(
    state: GameState, trials: int = 500, remaining_copies: int = 1,
    cycling_draws: int = 1, strategy: str = "节奏",
) -> float:
    trials = max(1, min(int(trials), 500))
    draw_probability = hand_probability(remaining_copies, state.deck_size, cycling_draws)
    lethal_now = sum(max(card.damage, card.attack, 0) for card in state.hand if "direct_damage" in card.effects)
    lethal_now += sum(card.attack for card in state.board if "Charge" in card.tags)
    if lethal_now >= state.opponent_health:
        return 1.0
    weights = STRATEGY_WEIGHTS.get(strategy, STRATEGY_WEIGHTS["节奏"])
    disadvantage = max(0.0, (state.opponent_health - state.hero_health) / 30)
    desperation = 1.0 + min(1.5, disadvantage * max(0.0, weights["face_damage"]))
    target = max(1, state.opponent_health - lethal_now)
    card_damage = max((card.damage or card.attack or 3 for card in state.hand if "direct_damage" in card.effects), default=3)
    per_trial = min(1.0, draw_probability * max(0.05, card_damage / target) * desperation)
    # 固定均匀网格模拟，保持纯 CPU 与确定性；trial 数仍按调用约定上限 500。
    successes = sum(1 for index in range(trials) if ((index * 2654435761) % trials) < int(per_trial * trials))
    return successes / trials
