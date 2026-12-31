from __future__ import annotations

import json
import math
import re
import time
from collections import deque
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Iterable

from hearthstone.enums import BlockType, CardType, ChoiceType, GameTag as T, Mulligan, OptionType, PlayState, State, Zone
from hslog import packets, tokens
from hslog.parser import LogParser
from hslog.player import PlayerReference, coerce_to_entity_id

from .graveyard import GraveyardHistory
from .instances import CardInstance, CardInstances
from .live_projection import LiveEvidence
from .matchup import MatchupEvidence
from .mechanics import AYA_COIN_IDS, BOTTOM_DECK_CREATORS, RAFAAM_CARD_IDS, TOP_DECK_CREATORS
from .players import LivePlayers
from .tracker import TrackerCounters
from .powerlog import KEYWORDS as POWER_KEYWORDS, LOG_RECORD, PARSE_ERRORS, initial_tags
from .powerlog import SPECTATOR_EXITS, check_power_fields, spectator_marker

_STARTER_TAGS = {"FIRST_PLAYER", str(int(T.FIRST_PLAYER))}
_REQUIRE_ENTITY = _STARTER_TAGS | {"CONTROLLER", str(int(T.CONTROLLER))}
_QUEST_TAGS = (T.QUEST, T.SIDE_QUEST, T.QUESTLINE)
_OTHER_SECRET_ZONE_EFFECTS = (T.SIGIL, T.OBJECTIVE, T.OBJECTIVE_AURA, T.PALADIN_AURA, T.RITUAL)
_SECRET_ROLES = _QUEST_TAGS + _OTHER_SECRET_ZONE_EFFECTS
_SECRET_TAGS = _SECRET_ROLES + (T.SECRET_LOCKED,)
_PROBE_TAGS = frozenset((*_SECRET_TAGS, T.ZONE, T.CONTROLLER, T.CARDTYPE, T.CURRENT_PLAYER, T.TURN, T.COUNTER))
_COIN_CARD_RE = re.compile(r"^[A-Z0-9]+(?:_[A-Z0-9]+)*_COIN\d*$")
_GAME_META_RE = re.compile(r"^(BuildNumber|GameType|FormatType)=([A-Za-z0-9_]+)$")
_FORMAT_NAMES = {"FT_STANDARD": "standard", "FT_WILD": "wild", "FT_CLASSIC": "classic", "FT_TWIST": "twist"}
_GAME_TYPE_NAMES = {
    "GT_RANKED": "ranked", "GT_CASUAL": "casual", "GT_ARENA": "arena",
    "GT_UNDERGROUND_ARENA": "arena",
    "GT_TAVERNBRAWL": "brawl", "GT_TB_1P_VS_AI": "brawl", "GT_TB_2P_COOP": "brawl",
    "GT_VS_AI": "vs_ai", "GT_VS_FRIEND": "friendly",
    "GT_BATTLEGROUNDS": "battlegrounds", "GT_BATTLEGROUNDS_FRIENDLY": "battlegrounds",
}
_ACTOR_OWNER_TAGS = frozenset({
    T.RESOURCES_USED, T.NUM_CARDS_PLAYED_THIS_TURN,
    T.HEROPOWER_ACTIVATIONS_THIS_TURN, T.NUM_FRIENDLY_MINIONS_THAT_ATTACKED_THIS_TURN,
})


def is_coin_card_id(card_id: str | None) -> bool:
    if not card_id:
        return False
    cid = card_id.strip().upper()
    return cid == "GAME_005" or cid in AYA_COIN_IDS or bool(_COIN_CARD_RE.fullmatch(cid))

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
    instance_id: str | None = None
    position_known: bool = True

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
    live_evidence: dict[str, int | str | None] | None = None

    @property
    def coverage_ratio(self) -> float:
        return coverage_ratio(self)

    def copy(self) -> "GameState":
        def clone_cards(cards: list[Card]) -> list[Card]:
            # This runs on every search edge. Copy mutable fields without the
            # per-field reflection cost of dataclasses.replace in the hot loop.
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
                coverage=card.coverage, instance_id=card.instance_id, position_known=card.position_known,
            ) for card in cards]

        return replace(self, hand=clone_cards(self.hand), board=clone_cards(self.board),
                       opponent_board=clone_cards(self.opponent_board), deck=clone_cards(self.deck),
                       secrets=list(self.secrets), played_cards=list(self.played_cards),
                       own_played_cards=list(self.own_played_cards),
                       opponent_played_cards=list(self.opponent_played_cards),
                       own_drawn_cards=list(self.own_drawn_cards))


@dataclass(frozen=True, slots=True)
class ActionRef:
    """A public card in the position immediately before this action."""
    instance_id: str | None
    controller: str
    zone: str
    position: int
    position_known: bool = True


@dataclass(slots=True)
class Action:
    kind: str
    card_id: str | None = None
    target: str | None = None
    attack: int = 0
    description: str = ""
    source_ref: ActionRef | None = None
    target_ref: ActionRef | None = None

    def public_dict(self) -> dict[str, Any]:
        result = {"kind": self.kind, "description": self.description,
                  "card_id": self.card_id, "target": self.target}
        for key, ref in (("source_ref", self.source_ref), ("target_ref", self.target_ref)):
            if ref is not None:
                result[key] = {"instance_id": ref.instance_id, "controller": ref.controller,
                               "zone": ref.zone, "position": ref.position if ref.position_known else None}
        return result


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
    damage_basis: str = "unknown"
    simulated_damage: int | None = None
    terminal: bool = False
    coverage: CardCoverage | None = None

    def metrics(self, coverage: CardCoverage | None = None, *, verified: bool = False) -> dict[str, Any]:
        """Gate inputs may lower confidence, never upgrade the simulated line."""
        basis = self.damage_basis
        if coverage is CardCoverage.OPAQUE:
            basis = "unknown"
        elif coverage is CardCoverage.PARTIAL_PROXY and basis == "exact":
            basis = "estimate"
        return {
            "damage_basis": basis,
            "simulated_damage": self.simulated_damage if basis != "unknown" else None,
            "next_turn_risk": None if self.terminal or basis == "unknown" else self.die_next_turn_probability,
            "lethal_verified": bool(verified and basis == "exact" and self.terminal and self.lethal_probability == 1),
        }

    def display_label(self, verified: bool = False) -> str:
        if verified:
            return "斩杀已验真"
        return "模拟致死" if self.label == "极限斩杀" else self.label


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
    if (data.get("known") is False or cid in {"", "UNKNOWN", "?", "UNKNOWN_CARD"}
            or not (type(data.get("damage")) is int and data["damage"] > 0
                    or type(data.get("attack")) is int and type(data.get("health")) is int
                    or data.get("effects") or data.get("text") or data.get("cardText"))):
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
                and not data.get("mechanics") and not data.get("tags") and not data.get("taunt")
                and not any(data.get(key) for key in KEYWORDS)
                and data.get("attack", 0) == 0 and not data.get("health")
                and data.get("is_spell", True) is True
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
    if data.get("instance_id") is not None:
        raw_id = data["instance_id"]
        if type(raw_id) not in (int, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(raw_id)):
            raise ValueError("invalid instance_id")
        card.instance_id = str(raw_id)
    card.tags.update(str(tag) for tag in data.get("tags", []))
    if data.get("taunt"):
        card.tags.add("Taunt")
    card.effects.update(str(effect) for effect in data.get("effects", []))
    # The simulator has legacy minimum damage defaults. These are not
    # observations and cannot justify a numeric estimate for an API card.
    if card.effects & {"direct_damage", "aoe"} and card.damage <= 0:
        card.coverage = CardCoverage.OPAQUE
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
    match = re.search(r"(\d+)\s*(?:damage|点?伤害)", text, re.I)
    return int(match.group(1)) if match else 0


def _remove_one_value(items: list[str], value: str) -> None:
    try:
        items.remove(value)
    except ValueError:
        pass


def _boundary_id(event: dict[str, Any]) -> str | None:
    supplied = [event[key] for key in ("match_id", "matchId") if key in event]
    if not supplied or any(type(value) not in (str, int) for value in supplied):
        return None
    ids = {str(value).strip() for value in supplied}
    return ids.pop() if len(ids) == 1 and "" not in ids else None


def _public_compact_play(event: dict[str, Any], instances: CardInstances) -> bool:
    """Do not let a local alias override an opponent's hidden zone."""
    sides = [event[key] for key in ("player", "controller") if key in event]
    if any(type(side) not in (int, str) for side in sides):
        return False
    own = all(side in ("me", "self", 1, "1") for side in sides)
    if not own and not all(side in ("opponent", "enemy", 2, "2") for side in sides):
        return False
    raw_id = event.get("entity_id")
    if raw_id is not None:
        if type(raw_id) not in (int, str) or not str(raw_id).isdecimal() or int(raw_id) <= 0:
            return False
        previous = instances.cards.get(int(raw_id))
        if previous and previous.controller == "opponent" and own:
            # A play alone cannot establish that a hidden card changed hands.
            return False
    ids = [event[key] for key in ("card_id", "cardId") if event.get(key) is not None]
    if any(not isinstance(cid, str) or cid != ids[0] for cid in ids):
        return False
    zone = str(event.get("zone", "PLAY")).upper()
    return (event.get("visible", True) in (True, "true", "1")
            and str(event.get("card_type", "")).upper() != "HERO_POWER"
            and (zone in ("PLAY", "GRAVEYARD") or (own and bool(sides) and zone == "SECRET")))


@dataclass(slots=True)
class _HandPlay:
    block: packets.Block
    controller: int
    turn: int | None
    revealed: str | None = None
    confirmed: str | None = None
    # Object identity distinguishes a replacement even if it has the same ID.
    secret: dict[str, int] | None = None
    stable_secrets: frozenset[int] = frozenset()
    kind: CardType | None = None
    drawn_original: str | None = None
    on_board: bool = False
    local_draw: bool = False
    resolved: bool = False
    controller_flipped: bool = False
    cost: int | None = None


@dataclass(slots=True)
class _ActionProbe:
    block: packets.Block
    action: str
    turn: int | None
    stable_secrets: frozenset[int]
    attacker_is_minion: bool = True
    opp_board_space: bool = True
    own_has_minion: bool = False
    any_minion_on_board: bool = False


@dataclass(slots=True)
class _UnboundSlot:
    controller: int
    zone: Zone
    original_id: str | None = None
    transferred: bool = False
    played_draw: bool = False
    board_name: str | None = None
    local_minion: bool = False
    generated: bool = False
    hand_shown: bool = False


@dataclass(slots=True)
class _BoardEvent:
    turn: int | None
    controller: int
    name: str | None
    # A hand reveal alone is never public evidence about an opponent.
    # Keep only the instance reference until we can establish ownership.
    local_copy: int | None = None
    entity_id: int | None = None
    starship_stats: tuple[int, int] | None = None


@dataclass(slots=True)
class _DeathWave:
    block: packets.Block
    rows: list[_BoardEvent] = field(default_factory=list)


_GAME_STARTS = frozenset({"GAME_START", "MATCH_START", "CREATE_GAME"})
_GAME_ENDS = frozenset({"GAME_OVER", "MATCH_END", "GAME_END"})


class StreamingStateAdapter:
    """把 hslog Power.log、结构化事件与简化回放收敛为 GameState。"""

    def __init__(self) -> None:
        self._game_number = 0
        self.draw_epoch = 0
        self.tracker_only = False
        self.mode_epoch = 0
        self.state_revision = 0
        self.log_health: str | None = None
        self.deck_unavailable = False
        self.log_valid_until: float | None = None
        self.reset()

    def reset(self, match_id: str | None = None, *, spectating: bool = False) -> None:
        # Offline puzzles may default to our turn. A live session never can.
        self.state = GameState(match_id=match_id, current_player="unknown")
        self._turn_evidence = "unknown"
        self._turn_entity: int | None = None
        self._flag_ahead = False
        self._observed_state: GameState | None = None
        self._observed_extra: tuple = ()
        self._loaded_ids: tuple[str, ...] = ()
        # An explicitly chosen list is a display aid for this game only.
        # Never pass it to the log adapter, tactical engine or deck-size logic.
        self.manual_reference: tuple[tuple[int, str], ...] = ()
        self.reference_catalog_revision = 0
        self.active_analysis = None
        self.completed_steps: list[str] = []
        self.events: list[dict[str, Any]] = []
        self.match_id = match_id
        self.last_gated_summary: dict[str, Any] | None = None
        self._last_reviewed_match = None
        self._hslog_parser: LogParser | None = None
        self._awaiting_create = False
        self.live_evidence = LiveEvidence()
        self.matchup = MatchupEvidence()
        self._spectating = spectating
        self.parse_error = False
        self.instances = CardInstances()
        self.draw_epoch += 1
        self._pending_draws: set[int] = set()
        self._recent_draws: deque[tuple[int, str]] = deque(maxlen=10)
        self._deck_draws: set[int] = set()
        self._concealed_ids: set[int] = set()
        self._non_original: set[int] = set()
        # Control can change before the first usable local action. A snapshot
        # of just the final zones loses which deck paid for each exchanged card.
        self._unbound_slots: dict[int, _UnboundSlot] = {}
        # A transformation may precede the first local option, or be reported
        # in trailing tags of a SHOW/FULL_ENTITY that already names the result.
        self._pending_transforms: dict[int, tuple[int, str] | None] = {}
        self._before_packet: tuple[int, str] | None = None
        self._scope_reveals: dict[int, tuple[int, str] | None] = {}
        self._before_loss: dict[int, tuple[int, str] | None] = {}
        self._identified_changes: dict[int, int] = {}
        self._opponent_plays: dict[int, str] = {}
        self._hand_play: _HandPlay | None = None
        self._action_probe: _ActionProbe | None = None
        self._rewind_checkpoint: dict[str, Any] | None = None
        self._last_active_turn_key: tuple[int | None, str] | None = None
        self._created_deck_shuffles: set[int] = set()
        self._pending_revealed_deck: dict[int, tuple[int, str]] = {}
        self._staged_deck_reveals: dict[int, tuple[int, str]] = {}
        self._prepare_saved_hand: dict[int, tuple[int, int | str | None, str | None, int | None, str, tuple[list[tuple[int | None, str]], list[tuple[int | None, str]]] | None]] = {}
        self._pending_starship_check: set[int] = set()
        self._active_inline_entity: int | None = None
        self._just_entered_play: set[int] = set()
        self._counted_play_dr: set[int] = set()
        self._unassigned_plays: list[_BoardEvent] = []
        self._unassigned_departures: list[tuple[_BoardEvent, str | None]] = []
        self._death_waves: list[_DeathWave] = []
        self.graveyard = GraveyardHistory()
        self._untyped_changes: set[int] = set()
        self._pending_identity: tuple[int, packets.Packet] | None = None
        self._invalid_show: packets.ShowEntity | None = None
        self.counters = TrackerCounters()
        self._starting_size = 30
        self._has_starting_size = False
        self._entered_turn: dict[int, int] = {}
        # A partial entity can have a zone but no owner yet. It cannot
        # establish a CardInstance or the original owner of a starting copy.
        self._unassigned_zones: dict[int, Zone] = {}
        self._pending_zone_packet: packets.Packet | None = None
        self._hand_arrivals: dict[int, str] = {}
        # Unlike the age baseline, these require a witnessed entry or a
        # completed opening hand. A reconnect snapshot supplies neither.
        self._hand_times: dict[int, int | str] = {}
        self._opening_deck_owners: set[int] = set()
        self._opening_deck_entities: set[int] = set()
        self._opening_direct_hand: set[int] = set()
        self._opponent_coin_entity: int | None = None
        self._public_hand_cards: dict[int, str] = {}
        self._public_creators: dict[int, str] = {}
        self._public_creator_dbfs: dict[int, int] = {}
        self._reconnect_hand_turns: dict[int, int] = {}
        self.build_number: int | None = None
        self.game_type: str = "unknown"
        self.format_type: str = "unknown"
        self.turn_timeout: int | None = None
        self._entity_cards: dict[int, str] = {}
        self._entity_tags: dict[int, dict] = {}
        self._visible_cards: dict[int, Card] = {}
        self._game_entity: int | None = None
        self._zone_snapshot_ready = False
        self._compact_snapshot_ready = False
        self._mulligan_offers: dict[int, packets.Choices | None] = {}
        self._mulligan_bound = False
        self._unverified_starter = False
        self._opening_pass_confirmed = False
        self.waiting_first_options = False
        self._player_entities: dict[int, int] = {}
        self._my_player_id: int | None = None
        self._terminal_states: dict[int, set[int]] = {}
        self._players = LivePlayers(self._player_entities)

    @property
    def recent_draws(self) -> list[dict[str, int | str]]:
        """Return confirmed friendly draws in confirmation order, without entity IDs."""
        return [{"seq": seq, "card_id": cid} for seq, cid in self._recent_draws]

    @property
    def tracker_ready(self) -> bool:
        """A verified pass can end the mulligan pause for tracking alone."""
        return (not self.state.game_over and not self.parse_error and not self.awaiting_player
                and (not self.waiting_first_options or self._opening_pass_confirmed))

    def _record_draw(self, card_id: str) -> None:
        if self.tracker_ready:
            seq = self._recent_draws[-1][0] + 1 if self._recent_draws else 1
            self._recent_draws.append((seq, card_id))

    def power_outcome(self) -> str:
        """Read only final player tags, never guess from health or the opponent."""
        if not self.state.game_over or self.parse_error or self._my_player_id is None:
            return "unknown"
        own = [eid for eid, pid in self._player_entities.items() if pid == self._my_player_id]
        if len(own) != 1 or len(self._player_entities) != 2:
            return "unknown"
        results = self._terminal_states.get(own[0], set())
        if len(results) != 1:
            return "unknown"
        result = next(iter(results))
        other = next(eid for eid in self._player_entities if eid != own[0])
        expected = {PlayState.WON: PlayState.LOST, PlayState.LOST: PlayState.WON, PlayState.TIED: PlayState.TIED}
        if self._terminal_states.get(other, set()) - {expected[result]}:
            return "unknown"
        return {PlayState.WON: "win", PlayState.LOST: "loss", PlayState.TIED: "tie"}[result]

    def sync_revision(self) -> int:
        """Observe a batch atomically. Wall time and analysis output are not game changes."""
        self._flush_pending_starships()
        self._flush_staged_deck_reveals()
        if self.log_health == "live" and self.log_valid_until is not None and time.time() >= self.log_valid_until:
            self.log_health = "stale"
        if self.state.game_over or not self.tracker_only:
            self.manual_reference = ()
        extra = (
            self.manual_reference, self.reference_catalog_revision, self.instances.unknown_original,
            self.instances.unknown_transfer, frozenset(self._unassigned_zones.items()),
            # A late origin tag or an ambiguous transition can invalidate the
            # selected list without changing the board or current slot count.
            (self.instances.ambiguous, tuple(
                (c.entity_id, c.original_id, c.origin, c.zone, c.controller, c.card_id)
                for c in self.instances.cards.values() if c.original_owner == "me" or c.controller == "me"
            )) if self.manual_reference else None,
            self.mode_epoch, self.draw_epoch, self.parse_error, self.awaiting_player, self.action_player, self.log_health, self._loaded_ids,
            self.deck_unavailable, self.live_evidence.epoch,
            self._compact_snapshot_ready, self.counters.numbered_turn,
            self._zone_snapshot_ready, self._has_starting_size, self.waiting_first_options, self._opening_pass_confirmed,
            self.counters.enemy_fatigue, len(self.counters.plays), len(self.counters.deaths),
            len(self.counters.returns), len(self.counters.shuffles), len(self.graveyard.rows), self.graveyard.redactions,
            tuple(self.completed_steps[-20:]), self.opponent_evidence(),
            self.counters.secret_revision(),
            self.format_type, self.game_type, self.build_number, self.turn_timeout,
            self._opponent_coin_entity, frozenset(self._public_hand_cards.items()),
            frozenset(self._public_creators.items()), frozenset(self._public_creator_dbfs.items()),
            tuple(sorted(self.matchup._observed_play_classes.items())),
            tuple(sorted((eid, tags.get(T.CORPSES, 0), tags.get(T.CORPSES_SPENT_THIS_GAME, 0),
                          tags.get(T.NUM_CARDS_PLAYED_THIS_TURN, 0), tags.get(T.EXCAVATE_COUNTER, 0),
                          tags.get(T.CURRENT_EXCAVATE_TIER, 0), tags.get(T.JADE_GOLEM, 0),
                          tags.get(T.CTHUN_ATTACK_BUFF, 0), tags.get(T.CTHUN_HEALTH_BUFF, 0),
                          tags.get(T.ELEMENTAL_POWERED_UP, 0),
                          tags.get(T.NUM_TIMES_HERO_POWER_USED_THIS_GAME, 0),
                          tags.get(T.HERALD, 0), tags.get(T.HERALD_COLOSSAL_AMOUNT, 0),
                          tags.get(T.IMBUE, 0), tags.get(T.IMBUE_SUB_COUNTER, 0),
                          tags.get(T.MAXRESOURCES, 0))
                         for eid, tags in self._entity_tags.items() if eid in self._player_entities)),
            tuple(sorted((eid, tags.get(T.CONTROLLER), tags.get(T.CARDTYPE), tags.get(T.ATK, 0),
                          tags.get(T.DURABILITY, 0), tags.get(T.HEALTH, 0), tags.get(T.DAMAGE, 0),
                          tags.get(T.FROZEN, 0), tags.get(T.DORMANT, 0), tags.get(T.CANT_ATTACK, 0),
                          tags.get(T.WINDFURY, 0), tags.get(T.MEGA_WINDFURY, 0),
                          tags.get(T.NUM_ATTACKS_THIS_TURN, 0), tags.get(T.EXHAUSTED, 0),
                          tags.get(T.LOCATION_ACTION_COOLDOWN, 0),
                          tags.get(T.OLD_GOD, 0), tags.get(T.TITAN, 0),
                          tags.get(T.TITAN_ABILITY_USED_1, 0), tags.get(T.TITAN_ABILITY_USED_2, 0),
                          tags.get(T.TITAN_ABILITY_USED_3, 0), tags.get(T.ACTIVATABLE_MINION_ABILITY_USED_4, 0),
                          tags.get(T.TAG_SCRIPT_DATA_NUM_1, 0), tags.get(T.HERALD_COLOSSAL_AMOUNT, 0),
                          tags.get(T.IMBUE, 0), tags.get(T.IMBUE_SUB_COUNTER, 0))
                         for eid, tags in self._entity_tags.items()
                         if tags.get(T.ZONE) == Zone.PLAY
                         and tags.get(T.CARDTYPE) in (CardType.MINION, CardType.HERO, CardType.WEAPON, CardType.LOCATION, CardType.HERO_POWER))),
            tuple(sorted((eid, tags.get(T.HERALD_COLOSSAL_AMOUNT, 0))
                         for eid, tags in self._entity_tags.items()
                         if self._my_player_id is not None and tags.get(T.ZONE) == Zone.HAND
                         and tags.get(T.CONTROLLER) == self._my_player_id
                         and tags.get(T.HERALD_COLOSSAL_AMOUNT, 0))),
            tuple(sorted((eid, tags.get(T.CONTROLLER),
                          self._entity_cards.get(eid) if eid not in self._concealed_ids else None,
                          tags.get(T.QUEST_PROGRESS, 0), tags.get(T.QUEST_PROGRESS_TOTAL, 0),
                          tags.get(T.OBJECTIVE_COUNTDOWN, 0), tags.get(T.TAG_SCRIPT_DATA_NUM_1, 0))
                         for eid, tags in self._entity_tags.items()
                         if tags.get(T.ZONE) == Zone.SECRET
                         and any(tags.get(tag) for tag in _SECRET_ROLES))),
            frozenset(self.counters.opponent_known_deck.items()),
            tuple((s, tuple(self.counters.deck_order[s]["top"]), tuple(self.counters.deck_order[s]["bottom"]))
                  for s in ("me", "opponent")),
            tuple((s, len(self.counters.starship_pieces[s]), len(self.counters.dark_gift_entities[s]),
                   self.counters.minion_mana_spent[s], self.counters.deathrattles_summoned[s],
                   len(self.counters.rafaam_played[s]), self.counters.true_shuffles[s],
                   tuple(sorted(self.counters.last_turn_tribes[s])),
                   tuple(sorted(self.counters.last_turn_schools[s])))
                  for s in ("me", "opponent")),
            tuple((c.entity_id, c.zone, c.controller, c.card_id, c.source, c.entered_turn,
                   self.hand_arrival(c.entity_id) if c.zone == "HAND" else None,
                   self._entity_tags.get(c.entity_id, {}).get(T.ZONE_POSITION) if c.zone == "HAND" else None,
                   bool(self._entity_tags.get(c.entity_id, {}).get(T.PREPARED)
                        or self._entity_tags.get(c.entity_id, {}).get(T.PREPARE_REVEALED)) if c.zone == "HAND" else None,
                   bool(self._entity_tags.get(c.entity_id, {}).get(T.ASSEMBLED_MINION)) if c.zone == "HAND" else None,
                   bool(self._entity_tags.get(c.entity_id, {}).get(T.HAS_DARK_GIFT)) if c.zone == "HAND" else None,
                   bool(self._entity_tags.get(c.entity_id, {}).get(T.SHATTERED)) if c.zone == "HAND" else None)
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
        return self._spectating or self._awaiting_create or (
            self._hslog_parser is not None and self._my_player_id is None
        )

    @property
    def awaiting_perspective(self) -> bool:
        """Only an active GameState can still supply local player evidence."""
        return (self._hslog_parser is not None and self._my_player_id is None
                and not self._spectating and not self._awaiting_create
                and not self.state.game_over and not self.parse_error)

    @property
    def action_player(self) -> str:
        if self.awaiting_player or self.waiting_first_options or self.parse_error or self.state.game_over:
            return "unknown"
        return self._turn_evidence if self.state.current_player == self._turn_evidence else "unknown"

    def apply(self, event: dict[str, Any] | str, log_name: str = "Power.log") -> GameState:
        try:
            if isinstance(event, str) and log_name.lower() == "power.log":
                self._consume_power_line(event, manual=True)
            else:
                self._apply_event(self._parse_line(event) if isinstance(event, str) else event)
        finally:
            # Even a partially applied manual event cannot establish log evidence.
            if self._hslog_parser is not None:
                self.live_evidence.invalidate()
        self.sync_revision()
        return self.state

    def consume_power_line(self, line: str) -> bool:
        """Return whether a game event was consumed, excluding duplicated task-list records."""
        return self._consume_power_line(line, manual=False)

    def _consume_power_line(self, line: str, *, manual: bool) -> bool:
        line = line.lstrip("\ufeff").rstrip("\r\n")
        if (marker := spectator_marker(line)) is not None:
            self.reset(spectating=marker not in SPECTATOR_EXITS)
            self._awaiting_create = True
            return False
        if self._spectating:
            return False
        record = LOG_RECORD.match(line)
        if not record:
            if manual:
                # Keep explicit simulation edits separate from the log cursor.
                event = self._parse_line(line)
                if self._hslog_parser is not None and event.get("type") in _GAME_ENDS:
                    return False
                return self._apply_event(event)
            # Never reinterpret noise, JSON or compact replay events as a
            # second game inside a native log, even between games or resets.
            if self._hslog_parser is not None or self._awaiting_create or tokens.TIMESTAMP_RE.match(line.lstrip()):
                return False
            return self._apply_event(self._parse_line(line))
        if record["stream"] != "GameState":
            return False
        if record["method"] == "DebugPrintPower" and record["body"].strip() == "CREATE_GAME":
            self._game_number += 1
            self.reset(str(self._game_number))
            self._hslog_parser = LogParser()
            self._hslog_parser._parsing_state.manager = self._players
        if self._hslog_parser is None:
            self._awaiting_create = True
            return False
        if self.parse_error:
            return False
        try:
            # hslog strips outer whitespace before matching opcodes. Our
            # explicit block boundaries must use the same spelling.
            body = record["body"].rstrip()
            if record["method"] == "DebugPrintPower":
                check_power_fields(body)
            return self._apply_power_line(line.rstrip(), body, record["method"])
        except PARSE_ERRORS:
            # A damaged game cannot provide reliable recommendations. Never log the raw line.
            self.parse_error = True
            self.last_gated_summary = None
            return False

    def sync_deck_size(self, initial: list[str] | None = None, *, expected_size: int | None = None) -> None:
        if initial is not None:
            self._loaded_ids = tuple(initial)
            self._starting_size = len(initial) or expected_size or 30
            self._has_starting_size = bool(initial or expected_size)
        if self._own_snapshot:
            # A reconnect may have omitted all earlier draw transitions. After
            # the opening entity dump only count current friendly deck slots.
            self.state.deck_size = sum(c.controller == "me" and c.zone == "DECK"
                                       for c in self.instances.cards.values())
            self.counters.trim_deck_order("me", self.state.deck_size)
        else:
            self.state.deck_size = max(0, self._starting_size + self.instances.deck_delta("me"))
        if self._opponent_snapshot:
            self.state.opponent_deck_size = sum(c.controller == "opponent" and c.zone == "DECK"
                                                for c in self.instances.cards.values())
            self.counters.trim_deck_order("opponent", self.state.opponent_deck_size)
        else:
            # Compact fixtures assume 30. Do not publish that assumption for Power.log.
            self.state.opponent_deck_size = max(0, 30 + self.instances.deck_delta("opponent"))

    @property
    def _own_snapshot(self) -> bool:
        return self._zone_snapshot_ready and self._my_player_id in self._opening_deck_owners

    @property
    def reference_ready(self) -> bool:
        return (self.tracker_only and self._own_snapshot and self.tracker_ready
                and self.log_health == "live" and not self.deck_unavailable)

    @property
    def _opponent_snapshot(self) -> bool:
        return self._zone_snapshot_ready and any(
            pid != self._my_player_id and pid in self._opening_deck_owners
            for pid in self._player_entities.values()
        )

    def _unassigned(self, zone: Zone) -> bool:
        return zone in self._unassigned_zones.values() or self.instances.unassigned(zone.name)

    @property
    def public_deck_size(self) -> int | None:
        if self.parse_error or self.awaiting_player or self._unassigned(Zone.DECK):
            return None
        # A starting list is not a current count after a partial reconnect.
        if self._hslog_parser is not None and not self._own_snapshot:
            return None
        return self.state.deck_size

    @property
    def public_opponent_deck_size(self) -> int | None:
        if (self.parse_error or self.awaiting_player or self._unassigned(Zone.DECK)
                or (self._hslog_parser is not None and not self._opponent_snapshot)):
            return None
        return self.state.opponent_deck_size

    @property
    def has_zone_snapshot(self) -> bool:
        return not (self.awaiting_player or self.parse_error) and (
            self._zone_snapshot_ready if self._hslog_parser is not None else self._compact_snapshot_ready
        )

    def zone_counts(self) -> dict[str, int | None]:
        """Count anonymous slots too. Partial opening dumps cannot establish an empty zone."""
        ready = self.has_zone_snapshot
        hands_ready = ready and not self._unassigned(Zone.HAND)
        return {
            "own_hand": sum(c.zone == "HAND" and c.controller == "me"
                            for c in self.instances.cards.values()) if hands_ready else None,
            "opponent_hand": sum(c.zone == "HAND" and c.controller == "opponent"
                                 for c in self.instances.cards.values()) if hands_ready else None,
            "own_deck": self.public_deck_size if ready and (self._own_snapshot or self._has_starting_size) else None,
            "opponent_deck": self.public_opponent_deck_size if ready and self._opponent_snapshot else None,
        }

    def hand_arrival(self, eid: int) -> int | str | None:
        arrival = self._hand_times.get(eid)
        if arrival == "opening" and not self._mulligan_bound:
            return None
        return arrival

    def hand_turns(self, card: CardInstance) -> int:
        base = self._reconnect_hand_turns.get(card.entity_id, 0)
        return max(0, base + max(0, self.state.turn - card.entered_turn))

    def public_creator(self, eid: int) -> tuple[str | None, int | None]:
        """Return (card_id, dbf_id) of a strictly public creator frozen at creation, never reading hidden zones."""
        dbf = self._public_creator_dbfs.get(eid)
        if dbf is not None:
            return None, dbf
        cid = self._public_creators.get(eid)
        if cid:
            return cid, None
        return None, None

    @property
    def opening_deck_count(self) -> int:
        """Count original starting-deck instances belonging to the local player."""
        if self._my_player_id is None:
            return 0
        count = sum(1 for c in self.instances.cards.values() if c.original_owner == "me" and c.origin == "deck")
        if count > 0:
            return count
        return sum(
            1 for eid in self._opening_deck_entities
            if self._entity_tags.get(eid, {}).get(T.CONTROLLER) == self._my_player_id
        )

    def _active_block_of_type(self, block_type: BlockType) -> packets.Block | None:
        if self._hslog_parser is None:
            return None
        cur = self._hslog_parser._parsing_state.current_block
        while isinstance(cur, (packets.Block, packets.SubSpell)):
            if isinstance(cur, packets.Block) and cur.type == block_type:
                return cur
            cur = getattr(cur, "parent", None)
        return None

    def _in_block_type(self, block_type: BlockType) -> bool:
        return self._active_block_of_type(block_type) is not None

    def _in_prepare_action(self, eid: int) -> bool:
        tags = self._entity_tags.get(eid, {})
        if tags.get(T.IS_USING_PREPARE_OPTION):
            return True
        block = self._active_block_of_type(BlockType.DECK_ACTION)
        if block is None or block.entity != eid:
            return False
        if tags.get(T.IS_USING_TRADE_OPTION) or tags.get(T.IS_USING_FORGE_OPTION):
            return False
        return bool(tags.get(T.PREPARE) or tags.get(T.PREPARED) or tags.get(T.PREPARE_REVEALED))

    def _flush_pending_starships(self) -> None:
        if not self._pending_starship_check or self._my_player_id is None:
            return
        for eid in list(self._pending_starship_check):
            if eid == self._active_inline_entity:
                continue
            self._pending_starship_check.discard(eid)
            tags = self._entity_tags.get(eid, {})
            if (tags.get(T.ZONE) == Zone.PLAY and tags.get(T.CARDTYPE) == CardType.MINION
                    and tags.get(T.STARSHIP) and not tags.get(T.LAUNCHPAD)
                    and not tags.get(T.IS_RELAUNCHED_STARSHIP)
                    and tags.get(T.CONTROLLER) in self._player_entities.values()):
                side = "me" if tags[T.CONTROLLER] == self._my_player_id else "opponent"
                self.counters.launch_starship(side, eid)

    def _flush_staged_deck_reveals(self) -> None:
        if not self._staged_deck_reveals:
            return
        for eid, (ctrl, cid) in list(self._staged_deck_reveals.items()):
            if eid == self._active_inline_entity:
                continue
            self._staged_deck_reveals.pop(eid, None)
            tags = self._entity_tags.get(eid, {})
            if (tags.get(T.ZONE) == Zone.DECK and tags.get(T.CONTROLLER) == ctrl
                    and not tags.get(T.SUPPRESS_MILL_ANIMATION)):
                if self._my_player_id is None:
                    self._pending_revealed_deck[eid] = (ctrl, cid)
                elif ctrl != self._my_player_id:
                    self.counters.opponent_known_deck[eid] = cid

    def _capture_rewind_checkpoint(self, entity_id: int | None, *, confirmed_rewind: bool = False) -> None:
        self._rewind_checkpoint = {
            "entity": entity_id,
            "confirmed_rewind": confirmed_rewind,
            "counters": self.counters.checkpoint(),
            "own_played_cards": list(self.state.own_played_cards),
            "opponent_played_cards": list(self.state.opponent_played_cards),
            "played_cards": list(self.state.played_cards),
            "own_drawn_cards": list(self.state.own_drawn_cards),
            "completed_steps": list(self.completed_steps),
            "recent_draws": list(self._recent_draws),
            "graveyard_rows": [row.copy() for row in self.graveyard.rows],
            "opponent_plays": self._opponent_plays.copy(),
            "counted_play_dr": set(self._counted_play_dr),
        }

    def _restore_rewind_checkpoint(self) -> None:
        saved = self._rewind_checkpoint
        if not saved:
            return
        self.counters.restore(saved["counters"])
        self.state.own_played_cards = list(saved["own_played_cards"])
        self.state.opponent_played_cards = list(saved["opponent_played_cards"])
        self.state.played_cards = list(saved["played_cards"])
        self.state.own_drawn_cards = list(saved["own_drawn_cards"])
        self.completed_steps = list(saved["completed_steps"])
        self._recent_draws = deque(saved["recent_draws"], maxlen=10)
        self.draw_epoch += 1
        self.graveyard.rows = [row.copy() for row in saved["graveyard_rows"]]
        self._opponent_plays = saved["opponent_plays"].copy()
        self._counted_play_dr = set(saved.get("counted_play_dr", ()))
        self._just_entered_play.clear()
        self._hand_play = None
        self._action_probe = None

    def _current_insert_source(self, eid: int, *, created_into_deck: bool) -> str | None:
        """Identify the card causing the current deck insertion rather than stale creation provenance."""
        if self._hslog_parser is not None:
            cur = self._hslog_parser._parsing_state.current_block
            while isinstance(cur, (packets.Block, packets.SubSpell)):
                if isinstance(cur, packets.Block) and cur.type in (BlockType.POWER, BlockType.TRIGGER, BlockType.PLAY):
                    effect_cid = getattr(cur, "effect_card_id", None)
                    if isinstance(effect_cid, str) and effect_cid.strip():
                        return effect_cid.strip()
                    if isinstance(cur.entity, int):
                        ent_tags = self._entity_tags.get(cur.entity, {})
                        is_public = (
                            cur.entity not in self._concealed_ids
                            or (self._my_player_id is not None and ent_tags.get(T.CONTROLLER) == self._my_player_id)
                        )
                        if is_public:
                            cid = self._entity_cards.get(cur.entity)
                            if cid and cid.strip().upper() not in {"", "?", "UNKNOWN", "UNKNOWN_CARD"}:
                                return cid
                cur = getattr(cur, "parent", None)
        if created_into_deck:
            creator_cid, _ = self.public_creator(eid)
            return creator_cid
        return None

    def _record_created_deck_entry(self, eid: int, packet, tags: dict, *, was_concealed: bool = False) -> None:
        """Record a created-into-deck shuffle/placement regardless of ZONE vs CREATOR tag order."""
        if (eid in self._created_deck_shuffles or eid in self._opening_deck_entities
                or not self._zone_snapshot_ready or self.state.game_over
                or self._my_player_id is None or not tags.get(T.CREATOR)
                or tags.get(T.SUPPRESS_MILL_ANIMATION)
                or self._in_block_type(BlockType.GAME_RESET)
                or tags.get(T.CONTROLLER) not in self._player_entities.values()):
            return
        if any(self._entity_tags.get(pe, {}).get(T.MULLIGAN_STATE) not in (None, Mulligan.DONE)
               for pe in self._player_entities):
            return
        if self._in_prepare_action(eid) or bool(tags.get(T.PREPARED)):
            return
        self._created_deck_shuffles.add(eid)
        own_dest = tags[T.CONTROLLER] == self._my_player_id
        side_label = "me" if own_dest else "opponent"
        insert_source = self._current_insert_source(eid, created_into_deck=True)
        if own_dest:
            if isinstance(packet, (packets.ShowEntity, packets.FullEntity)) and packet.card_id:
                pub_cid = packet.card_id
            elif not was_concealed:
                pub_cid = self._entity_cards.get(eid) or None
            else:
                pub_cid = None
        else:
            pub_cid = None
        if pub_cid and pub_cid.strip().upper() in {"", "?", "UNKNOWN", "UNKNOWN_CARD"}:
            pub_cid = None
        self.counters.shuffles.append((self.counters.numbered_turn, side_label, pub_cid, "CREATED"))
        if not self._update_deck_order_on_insert(side_label, pub_cid, insert_source, is_shuffle=True, entity_id=eid):
            self.counters.true_shuffles[side_label] += 1

    def _invalidate_deck_order_for_entity(self, eid: int) -> None:
        tags = self._entity_tags.get(eid, {})
        if tags.get(T.ZONE) != Zone.DECK:
            return
        ctrl = tags.get(T.CONTROLLER)
        if self._my_player_id is not None and ctrl in self._player_entities.values():
            self.counters.clear_deck_order("me" if ctrl == self._my_player_id else "opponent")
        else:
            self.counters.clear_deck_order("me")
            self.counters.clear_deck_order("opponent")

    def _update_deck_order_on_insert(
        self, side: str, card_id: str | None, creator_cid: str | None, *, is_shuffle: bool,
        entity_id: int | None = None,
    ) -> bool:
        """Update known top/bottom deck order. Return True if this was a fixed top/bottom placement."""
        if creator_cid in TOP_DECK_CREATORS:
            if card_id:
                self.counters.push_deck_order(side, "top", card_id, entity_id=entity_id)
            else:
                self.counters.deck_order[side]["top"].clear()
            return True
        if creator_cid in BOTTOM_DECK_CREATORS:
            if card_id:
                self.counters.push_deck_order(side, "bottom", card_id, entity_id=entity_id)
            else:
                self.counters.deck_order[side]["bottom"].clear()
            return True
        if is_shuffle:
            self.counters.clear_deck_order(side)
        return False

    def opponent_hand_slots(self) -> tuple[list[CardInstance], bool]:
        cards = [c for c in self.instances.cards.values()
                 if c.zone == "HAND" and c.controller == "opponent"]
        positions = {c.entity_id: self._entity_tags.get(c.entity_id, {}).get(T.ZONE_POSITION) for c in cards}
        ordered = bool(cards) and set(positions.values()) == set(range(1, len(cards) + 1))
        if ordered:
            cards.sort(key=lambda c: positions[c.entity_id])
        return cards, ordered

    def _order_visible(self, cards: list[Card]) -> None:
        if not cards:
            return
        # A partial packet can temporarily give two entities the same slot.
        # Keep their identities but never report the fallback order as observed.
        positions = {card.instance_id: self._entity_tags.get(int(card.instance_id), {}).get(T.ZONE_POSITION)
                     for card in cards if card.instance_id is not None}
        confirmed = set(positions.values()) == set(range(1, len(cards) + 1))
        for card in cards:
            card.position_known = confirmed
        if confirmed:
            cards.sort(key=lambda card: positions[card.instance_id])

    def _place_visible(self, eid: int, card_id: str | None, destination: list[Card] | None) -> Card | None:
        card = self._visible_cards.get(eid)
        if card is not None:
            for cards in (self.state.hand, self.state.board, self.state.opponent_board):
                if cards is not destination and any(item is card for item in cards):
                    cards[:] = [item for item in cards if item is not card]
                    self._order_visible(cards)
        if destination is None or not card_id:
            self._visible_cards.pop(eid, None)
            return None
        if card is None:
            card = self._visible_cards[eid] = Card(card_id, card_id, instance_id=str(eid),
                                                   coverage=CardCoverage.OPAQUE)
        if not any(item is card for item in destination):
            destination.append(card)
        card.name = card.card_id = card_id
        self._order_visible(destination)
        return card

    def _move_event(self, event: dict[str, Any], zone: str, source: str | None = None) -> None:
        owner = "me" if event.get("player", event.get("controller")) in {None, "me", "self", 1, "1"} else "opponent"
        cid = str(event.get("card_id") or event.get("cardId") or "")
        origin_hint = "generated" if event.get("generated") else event.get("origin")
        if origin_hint not in ("deck", "generated"):
            origin_hint = None
        if event.get("entity_id") is None and source in {"HAND", "PLAY"} and cid:
            copies = [replace(self._visible_cards[item.entity_id], instance_id=None)
                      for item in self.instances.cards.values()
                      if item.zone == source and item.controller == owner and item.card_id == cid
                      and (origin_hint is None or item.origin == origin_hint)
                      and item.entity_id in self._visible_cards]
            if any(copy != copies[0] for copy in copies[1:]):
                # Removing an arbitrary copy would invalidate later explicit actions.
                self.parse_error = True
                return
        transformed = event.get("transformed", False) not in (False, "false", "0")
        # A replacement name is no evidence of which original left the deck.
        source_card = None if transformed and source == "DECK" else cid
        eid = self.instances.event_id(event.get("entity_id"), owner, source_card, source, origin_hint)
        origin = origin_hint or "deck"
        previous = self.instances.cards.get(eid)
        was_in_hand = previous is not None and previous.zone == "HAND"
        # Never identify evidence by matching a missing ID against a hidden slot.
        raw_id = event.get("entity_id")
        explicit = eid > 0 and (type(raw_id) is int or (isinstance(raw_id, str) and raw_id.isdecimal()))
        if (raw_id is None and previous is None and owner == "me" and source == "HAND"
                and origin_hint is None and cid):
            # Some legacy offline fixtures initialize the hand directly. Only
            # untracked, interchangeable cards may be consumed by definition.
            legacy = [c for c in self.state.hand if c.card_id == cid]
            if legacy:
                if any(c.instance_id is not None or c != legacy[0] for c in legacy):
                    self.parse_error = True
                    return
                self.state.hand.remove(legacy[0])
        if explicit:
            if (origin_hint == "generated" or event.get("creator") or event.get("copied_from_entity_id")
                    or transformed or event.get("origin") not in (None, "deck")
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
        # Compact replays can omit the initial deck, but an observed prior zone
        # must agree with the DRAW. Never infer a draw from current hand contents.
        self._pending_draws.discard(eid)
        from_deck = (previous.controller == "me" and previous.zone == "DECK" if previous
                     else origin_hint != "generated" and event.get("origin") in (None, "deck")
                     and not event.get("creator") and not event.get("copied_from_entity_id"))
        drawn = (self._hslog_parser is None and source == "DECK" and from_deck and owner == "me"
                 and event.get("visible", True) in (True, "true", "1")
                 and event.get("controller") in (None, "me", "self", 1, "1") and not transformed)
        item = self.instances.move(eid, cid, owner, zone, self.state.turn, origin=origin, transformed=transformed)
        if drawn and cid and item.card_id == cid:
            self._record_draw(cid)
        self.sync_deck_size()
        if zone == "PLAY":
            public_id = item.card_id if owner == "me" or item.card_id == cid else None
            eligible = (explicit and ((was_in_hand and eid in self._deck_draws) or origin_hint == "deck")
                        and item.original_owner == "opponent" and owner == "opponent")
            self._record_play(public_id or "", owner == "me", item.origin == "deck",
                              turn=self.counters.numbered_turn, evidence_id=eid if eligible else None)
        previous_card = self._visible_cards.get(eid)
        kind = str(event.get("card_type", previous_card.card_type if previous_card else "")).upper()
        destination = None
        if owner == "me" and zone == "HAND" and item.card_id:
            destination = self.state.hand
            if not was_in_hand and source == "DECK" and item.origin == "deck":
                self.state.own_drawn_cards.append(item.card_id)
        elif zone == "PLAY" and kind == "MINION" and item.card_id and event.get("zone", "PLAY") == "PLAY":
            destination = self.state.board if owner == "me" else self.state.opponent_board
        # Arrival order does not establish a position, even in compact logs.
        tags = self._entity_tags.setdefault(eid, {})
        position = event.get("zone_position", event.get("position"))
        if str(position).isdecimal() and 0 < int(position) <= 10:
            tags[T.ZONE_POSITION] = int(position)
        else:
            tags.pop(T.ZONE_POSITION, None)
        card = self._place_visible(eid, item.card_id, destination)
        if card is not None:
            card.card_type = kind
            card.is_spell = kind == "SPELL"
            for key in ("cost", "attack", "health"):
                if key in event:
                    setattr(card, key, int(event[key]))
            if "exhausted" in event:
                card.can_attack = event["exhausted"] in (False, "0", "false")
            if "attack" in event and "health" in event and (zone == "PLAY" or "cost" in event):
                card.coverage = CardCoverage.PARTIAL_PROXY
        if owner == "me" and zone == "DECK" and was_in_hand and item.origin == "deck":
            _remove_one_value(self.state.own_drawn_cards, item.card_id or "")

    def _apply_event(self, event: dict[str, Any]) -> bool:
        kind = str(event.get("type", event.get("event", ""))).upper()
        if kind in {"TURN_START", "BEGIN_TURN", "TURN_BEGIN"}:
            if self._hslog_parser is not None:
                return False
            self.state.turn = int(event.get("turn", self.state.turn + 1))
            self.counters.start_turn(self.state.turn, numbered=str(event.get("turn")).isdecimal())
            self.state.mana = min(self.state.turn, 10)
            player = str(event.get("player", ""))
            self._turn_evidence = {"me": "me", "self": "me", "opponent": "opponent"}.get(player, "unknown")
            self.state.current_player = self._turn_evidence
        elif kind in {"PLAY_CARD", "CARD_PLAYED"}:
            # A compact replay may omit both sides (legacy local play), but it
            # cannot supply an alternative identity during a Power.log block.
            if self._hslog_parser is not None or self.state.game_over or not _public_compact_play(event, self.instances):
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
        elif kind in _GAME_STARTS:
            match_id = _boundary_id(event)
            self.reset(match_id)
            if match_id is None:
                event = {"type": kind}
        elif kind in _GAME_ENDS:
            # Check identity before changing the live board or redacting an
            # opponent result. A delayed end cannot close the next game.
            if "match_id" in event or "matchId" in event:
                match_id = _boundary_id(event)
                if not match_id or match_id != self.match_id:
                    return False
            if any(key in event and (type(event[key]) not in (str, int) or event[key] not in ("me", "self", 1, "1"))
                   for key in ("player", "controller")):
                event = {"type": kind, "player": "opponent"}
            self.completed_steps.append("game_over")
            self.state.game_over = True
        else:
            return False
        if (event.get("player", event.get("controller")) not in {None, "me", "self", 1, "1"}
                and kind not in {"PLAY_CARD", "CARD_PLAYED"}):
            event = {"type": kind, "player": "opponent"}
        # A boundary alone cannot establish empty zones. Preserve real counts on settlement.
        if self._hslog_parser is None and kind not in _GAME_STARTS and not self.state.game_over:
            self._compact_snapshot_ready = True
        self.events.append(event)
        return True

    def _unresolved_tag(self) -> bool:
        # The unknown target could be a player or the slot under test.
        if self._hand_play:
            self._hand_play.secret = None
            self._hand_play.stable_secrets = frozenset()
        self._action_probe = None
        self.live_evidence.invalidate()
        return False

    def _apply_power_line(self, line: str, body: str, method: str) -> bool:
        parser = self._hslog_parser
        assert parser is not None
        ps = parser._parsing_state
        previous_input, self._players.next_input = self._players.next_input, None
        chosen_row = method == "DebugPrintEntitiesChosen" and body.startswith("Entities[")
        if (ps.chosen_packet and not chosen_row
                and len(ps.chosen_packet.choices) != ps.chosen_packet_count):
            self._players.input_offers = None
        if (ps.choice_packet and ps.choice_packet.type == ChoiceType.MULLIGAN
                and method != "DebugPrintGame" and not (
                    method in ("DebugPrintEntityChoices", "DebugPrintChoices")
                    and body.startswith(("Source=", "Entities[")))):
            # Finish exactly once. hslog.flush otherwise mutates the offer
            # from a single card, then assumes every later receipt is named.
            self._players.finish_offer(self._entity_tags)
            ps.choice_packet = None
        if method == "DebugPrintGame":
            if self._players.metadata(body):
                return False
            if meta := _GAME_META_RE.fullmatch(body.strip()):
                key, value = meta[1], meta[2]
                if key == "BuildNumber" and value.isdecimal():
                    self.build_number = int(value)
                elif key == "GameType":
                    self.game_type = _GAME_TYPE_NAMES.get(value, "unknown")
                elif key == "FormatType":
                    self.format_type = _FORMAT_NAMES.get(value, "unknown")
        if method == "DebugPrintPower" and body.startswith("TAG_CHANGE "):
            change = tokens.TAG_CHANGE_RE.match(body)
            if change and change[2] in _STARTER_TAGS and (
                    not tokens.TAG_CHANGE_RE.fullmatch(body.strip())
                    or self._players.explicit(change[1]) is None):
                # A display name may become ambiguous before SendChoices.
                # Never use such a starter to authorize the five-card shortcut.
                self._unverified_starter = True
            if (change and change[2] in _REQUIRE_ENTITY
                    and parser.parse_entity_id(change[1]) is None and self._players.resolve(change[1]) is None):
                # hslog coerces these two tags to numeric IDs before returning
                # a packet. Missing player data must not abort the whole game.
                return self._unresolved_tag()
        # hslog 1.20 mutates the current packet for each tag= line. Consume the
        # delta, never mark a whole packet done or walk the growing tree again.
        previous_block = ps.current_block
        # hslog requires a nonempty ID for CHANGE_ENTITY. Preserve the
        # notification for an anonymous replacement without logging its line.
        unnamed = method == "DebugPrintPower" and body.startswith("CHANGE_ENTITY ") and body.endswith(" CardID=")
        packet = parser.read_line(line + "UNKNOWN" if unnamed else line)
        if method == "DebugPrintChoices" and body.startswith("id="):
            # Old hslog headers update choice_packet without returning it.
            self._players.input_offers = None
            if ps.choice_packet and ps.choice_packet.id in self._mulligan_offers:
                self._mulligan_offers[ps.choice_packet.id] = None
        if chosen_row and self._players.input_offers is not None:
            receipt = ps.chosen_packet
            offer = self._mulligan_offers.get(receipt.id)
            if (not offer or packet not in offer.choices or not self._players.valid_slot(
                    body, receipt.choices, self._entity_tags, self._hand_arrivals)):
                self._players.input_offers = None
        if (self._players.pending and method in ("DebugPrintEntityChoices", "DebugPrintChoices")
                and body.startswith("Entities[") and not self._players.valid_slot(
                    body, self._players.pending.choices, self._entity_tags, self._hand_arrivals)):
            self._players.pending = None
        if previous_input and not isinstance(packet, packets.Choices):
            self._players.input_offers = None
        if isinstance(packet, packets.Choices):
            self._players.begin_offer(packet, previous_input)
        elif isinstance(packet, packets.ChosenEntities):
            self._players.receipt(packet)
        if unnamed and isinstance(packet, packets.ChangeEntity):
            packet.card_id = None
        # Only a direct move is evidence of a return. Entity snapshots can
        # initialize a hidden zone without showing how the card got there.
        destination = None
        if isinstance(packet, packets.TagChange) and packet.tag == T.ZONE:
            destination = packet.value
        elif isinstance(packet, packets.HideEntity):
            destination = packet.zone
        hidden_ref = packet.entity if destination in (Zone.HAND, Zone.DECK, Zone.SECRET) else None
        if method == "DebugPrintPower" and not body.startswith("tag="):
            self._active_inline_entity = None
            self._just_entered_play.clear()
            if self._pending_starship_check:
                self._flush_pending_starships()
            if self._staged_deck_reveals:
                self._flush_staged_deck_reveals()
        if self._pending_identity and method == "DebugPrintPower" and not body.startswith("tag="):
            eid, pending = self._pending_identity
            self._pending_identity = None
            # Never promote an identity immediately followed by concealment.
            if hidden_ref != eid:
                self._apply_identity(eid, pending, previous_block)
                self._project_entity(eid)
        if isinstance(hidden_ref, int) and destination in (Zone.HAND, Zone.DECK) and not self._in_block_type(BlockType.GAME_RESET):
            if row := self._board_departure(hidden_ref):
                self._record_departure(row, Zone(destination).name)
                if (destination == Zone.DECK and row.name and self._my_player_id is not None
                        and self._entity_tags.get(hidden_ref, {}).get(T.CONTROLLER) != self._my_player_id
                        and hidden_ref not in self._concealed_ids):
                    self.counters.opponent_known_deck[hidden_ref] = row.name
                if (destination == Zone.HAND and row.name and self._my_player_id is not None
                        and hidden_ref not in self._concealed_ids
                        and not isinstance(packet, packets.HideEntity)):
                    self._public_hand_cards[hidden_ref] = row.name
        explicit_end = (ps.current_block is not previous_block and method == "DebugPrintPower"
                        and body in {"BLOCK_END", "ACTION_END"})
        if ps.current_block is not previous_block:
            self._scope_reveals.clear()
            self._death_boundary(previous_block, ps.current_block, explicit_end)
            closed = (method == "DebugPrintPower" and body == "SUB_SPELL_END"
                      if isinstance(previous_block, packets.SubSpell) else explicit_end)
            self.graveyard.boundary(previous_block, closed, self._my_player_id)
        if method == "DebugPrintPower" and body.startswith("Info["):
            self.graveyard.info(previous_block, ps.metadata_node, body)
        self.live_evidence.observe(method, body, packet, isinstance(previous_block, packets.Block))
        if isinstance(packet, packets.ResetGame) or body.strip() == "RESET_GAME":
            # RESET_GAME can replace all entity IDs. Wait for a fresh CREATE_GAME
            # rather than letting old options establish the perspective again.
            self.reset(self.match_id)
            self._awaiting_create = True
            self.live_evidence.invalidate()
        elif body.startswith("GameEntity EntityID="):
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
            self._active_inline_entity = eid
            tag, value = entity.tags[-1]
            if isinstance(entity, packets.ShowEntity):
                old = self._entity_tags[eid]
                disguised_play_show = (
                    tag == T.CONTROLLER and self._hand_play is not None
                    and self._hand_play.block.entity == eid
                    and old.get(T.ZONE) == Zone.HAND
                    and old.get(T.CONTROLLER) == self._hand_play.controller
                    and old.get(T.CONTROLLER) not in (None, 0, value)
                )
                if disguised_play_show:
                    self._hand_play.controller_flipped = True
                # Conflicting zone evidence or a hidden controller transfer
                # invalidates this reveal, even if another tag follows it.
                if ((tag == T.ZONE and any(t == T.ZONE for t, _ in entity.tags[:-1]))
                        or (tag == T.CONTROLLER and not disguised_play_show
                            and old.get(T.CONTROLLER) not in (None, 0, value)
                            and old.get(T.ZONE) in (Zone.HAND, Zone.DECK, Zone.SECRET, Zone.GRAVEYARD))):
                    self._invalid_show = entity
                    self._conceal_identity(eid)
                    # The SHOW header may already have supplied a first name.
                    # Restore the evidence from before this invalid packet.
                    self._restore_original(eid, self._before_packet)
                    self.graveyard.suppress(eid, disputed=True)
                    if self._hand_play and self._hand_play.block.entity == eid:
                        self._hand_play = None
                if tag == T.ZONE and value == Zone.GRAVEYARD:
                    self.graveyard.observe(self, previous_block, eid,
                                           entity.card_id if entity is not self._invalid_show else None)
            if tag == T.ZONE and self._pending_identity and self._pending_identity[0] == eid:
                _, pending = self._pending_identity
                self._pending_identity = None
                if value in (Zone.PLAY, Zone.GRAVEYARD):
                    self._apply_identity(eid, pending, previous_block)
            if (tag == T.ZONE and value in (Zone.PLAY, Zone.GRAVEYARD)
                    and isinstance(entity, packets.ShowEntity) and entity.card_id and entity is not self._invalid_show):
                # A recruit can be revealed inside another card's POWER.
                # Only its own SHOW_ENTITY tags may authorize this transition.
                self._concealed_ids.discard(eid)
            self._update_tag(eid, tag, value, inline=True, disputed=entity is self._invalid_show)
        elif isinstance(packet, (packets.FullEntity, packets.ShowEntity, packets.ChangeEntity)):
            eid = coerce_to_entity_id(packet.entity)
            self._active_inline_entity = eid
            self._before_packet = self._original_identity(eid)
            if (isinstance(packet, packets.ShowEntity)
                    and self._entity_tags.get(eid, {}).get(T.ZONE) in (Zone.HAND, Zone.DECK)):
                # The header may be the first name for this copy. A trailing
                # mill-suppression tag can still withdraw it after BLOCK_END.
                self._scope_reveals.setdefault(eid, self._before_packet)
            # A CHANGE may arrive either side of its count tag. A later SHOW
            # supplies the missing result without counting a second change.
            identified = self._identified_changes.get(eid, 0)
            if isinstance(packet, packets.ChangeEntity):
                identified += 1
                self._reset_secret(eid)
            changes = max(identified, self._entity_tags.get(eid, {}).get(T.TIMES_BEEN_TRANSFORMED, 0))
            if changes and packet.card_id:
                self._identified_changes[eid] = changes
            # Tracker tags survive reveals. Never use a previous identity's
            # stats as evidence for a newly revealed instance.
            if self._entity_tags.get(eid):
                self.live_evidence.stale_instances.add(eid)
            if isinstance(packet, packets.ChangeEntity):
                # CARDTYPE can still describe the pre-transform identity.
                self._pending_transforms.setdefault(eid, self._before_packet)
                self._untyped_changes.add(eid)
                self._pending_draws.discard(eid)
                self._non_original.add(eid)
                self._public_hand_cards.pop(eid, None)
                self._public_creators.pop(eid, None)
                self._public_creator_dbfs.pop(eid, None)
                self.counters.opponent_known_deck.pop(eid, None)
                self._pending_revealed_deck.pop(eid, None)
                self._staged_deck_reveals.pop(eid, None)
                self._invalidate_deck_order_for_entity(eid)
                if eid == self._opponent_coin_entity:
                    self._opponent_coin_entity = None
                self.live_evidence.stale_instances.add(eid)
            self._entity_tags.setdefault(eid, {}).update(initial_tags(packet))
            if (packet.card_id and self._entity_tags[eid].get(T.ZONE) in (Zone.PLAY, Zone.GRAVEYARD)
                    and self._entity_tags[eid].get(T.CONTROLLER) != self._my_player_id):
                # This may be a return to hand. Do not publish a new ID
                # against the previous packet's zone between log polls.
                self._pending_identity = eid, packet
                return True
            self._apply_identity(eid, packet, previous_block)
            self._project_entity(eid)
        elif isinstance(packet, packets.TagChange):
            ref = packet.entity
            if packet.tag == T.PLAYSTATE:
                match = tokens.TAG_CHANGE_RE.fullmatch(body.strip())
                if not match:
                    return False
                if isinstance(ref, PlayerReference):
                    if packet.value in (PlayState.WON, PlayState.LOST, PlayState.TIED):
                        self._players.finals.add((match[1], packet.value))
                        return True
                elif self._players.explicit(match[1]) != ref:
                    return False
            if isinstance(ref, PlayerReference):
                # Named player tags carry a lazy reference. Never guess whose
                # resources or turn an unresolved name represents.
                if ref.entity_id not in self._player_entities:
                    if (packet.tag in _ACTOR_OWNER_TAGS and ref.name and "#" in ref.name
                            and isinstance(previous_block, packets.Block)
                            and isinstance(previous_block.parent, packets.PacketTree)
                            and previous_block.type in (BlockType.PLAY, BlockType.ATTACK)
                            and isinstance(previous_block.entity, int)):
                        actor_ctrl = self._entity_tags.get(previous_block.entity, {}).get(T.CONTROLLER)
                        if actor_ctrl in self._player_entities.values():
                            self._players.action_claim(actor_ctrl, ref.name)
                            resolved = self._players.resolve(ref.name)
                            if resolved in self._player_entities:
                                ref = resolved
                    if isinstance(ref, PlayerReference) and ref.entity_id not in self._player_entities:
                        if packet.tag == T.MULLIGAN_STATE:
                            match = tokens.TAG_CHANGE_RE.fullmatch(body)
                            pair = self._players.input_offers
                            if (pair is not None and len(pair) < 2 and self.matchup.opening_turn
                                    and packet.value == Mulligan.INPUT
                                    and match and match[1] == ref.name):
                                self._players.next_input = ref.name
                            else:
                                self._players.input_offers = None
                        return self._unresolved_tag()
                if isinstance(ref, PlayerReference):
                    ref = coerce_to_entity_id(ref)
            if not isinstance(ref, int):
                return self._unresolved_tag()
            if packet.tag == T.ZONE and packet.value == Zone.GRAVEYARD:
                self.graveyard.observe(self, previous_block, ref)
                if self._death_waves and previous_block is self._death_waves[-1].block:
                    if row := self._board_departure(ref):
                        self._death_waves[-1].rows.append(row)
            self._update_tag(ref, packet.tag, packet.value)
        elif isinstance(packet, packets.HideEntity):
            self.live_evidence.stale_instances.add(packet.entity)
            self._entity_cards.pop(packet.entity, None)
            self._public_hand_cards.pop(packet.entity, None)
            if self._hand_play and self._hand_play.block.entity == packet.entity:
                self._hand_play.revealed = None
            self._update_tag(packet.entity, T.ZONE, packet.zone)
        elif isinstance(packet, packets.Choices) and packet.type == ChoiceType.MULLIGAN:
            self.matchup.mulligan(self)
            # Both players' offers may appear, in either order. hslog populates
            # choices on subsequent lines. A repeated ID cannot identify a side.
            if not self._zone_snapshot_ready:
                offers = self._mulligan_offers
                offers[packet.id] = packet if packet.id not in offers else None
            return False
        elif isinstance(packet, packets.SendChoices) and packet.type == ChoiceType.MULLIGAN:
            offer = self._mulligan_offers.get(packet.id)
            if offer is None or not self._bind_mulligan(offer):
                # Discard packet contents but keep invalidated IDs ambiguous.
                self._players.input_offers = None
                self._mulligan_offers = dict.fromkeys(self._mulligan_offers)
                return False
            self._mulligan_offers.clear()
            self._mulligan_bound = True
        elif isinstance(packet, packets.Option) and packet.type == OptionType.END_TURN:
            if not self._confirmed_opening_pass(packet, previous_block):
                return False
            self._opening_pass_confirmed = True
        elif isinstance(packet, packets.Option) and packet.optype == "option" and packet.type == OptionType.POWER:
            # Opposing hero powers are also listed with error=REQ_YOUR_TURN.
            # A disabled option is never evidence of the local perspective.
            if packet.error is not None:
                return False
            # A local action's source identifies our controller. Targets, the
            # first player and arbitrary revealed cards are not ownership signals.
            tags = self._entity_tags.get(packet.entity, {}) if isinstance(packet.entity, int) else {}
            local_source = tags.get(T.ZONE) == Zone.HAND or (
                tags.get(T.ZONE) == Zone.PLAY and tags.get(T.CARDTYPE) == CardType.HERO_POWER
            )
            if local_source:
                self._bind_player(tags.get(T.CONTROLLER))
            if self._my_player_id is not None and not self._zone_snapshot_ready:
                self._mulligan_offers.clear()
                self._zone_snapshot_ready = True
                self.sync_deck_size()
            if self.waiting_first_options and local_source and tags.get(T.CONTROLLER) == self._my_player_id:
                if any(pid == self._my_player_id
                       and self._entity_tags.get(eid, {}).get(T.MULLIGAN_STATE) == Mulligan.DONE
                       for eid, pid in self._player_entities.items()):
                    self.waiting_first_options = False
        elif explicit_end and isinstance(previous_block, packets.Block):
            self._finish_block(previous_block)
        elif (ps.current_block is not previous_block and isinstance(ps.current_block, packets.Block)
              and ps.current_block.parent is previous_block
              and ps.current_block.type in (BlockType.PLAY, BlockType.ATTACK)):
            # hslog 1.20.0 updates current_block and returns None for BLOCK_START.
            packet = ps.current_block
            if isinstance(previous_block, packets.PacketTree):
                tags = self._entity_tags.get(packet.entity, {}) if isinstance(packet.entity, int) else {}
                self._hand_play = None
                self._action_probe = None
                if (packet.type == BlockType.PLAY and tags.get(T.ZONE) == Zone.HAND
                        and tags.get(T.CONTROLLER) in self._player_entities.values()
                        and not self.state.game_over and tags.get(T.CARDTYPE) != CardType.HERO_POWER
                        and not tags.get(T.IS_USING_PREPARE_OPTION)):
                    if not tags.get(T.USED_REWIND):
                        self._capture_rewind_checkpoint(packet.entity, confirmed_rewind=bool(tags.get(T.REWIND)))
                    else:
                        self._rewind_checkpoint = None
                    self._hand_play = _HandPlay(
                        packet, tags[T.CONTROLLER], self.counters.numbered_turn,
                        cost=tags.get(T.COST),
                    )
                    if self._hand_play.controller == self._my_player_id:
                        self._hand_play.secret = self.counters.single_secret()
                        self._hand_play.stable_secrets = self.counters.active_secret_ids()
                        self._hand_play.kind = tags.get(T.CARDTYPE)
                        self._validate_probe(self._hand_play)
                    slot = self._unbound_slots.get(packet.entity)
                    if slot and slot.zone == Zone.DECK and packet.entity in self._deck_draws:
                        # Freeze what was known before the play's SHOW. A
                        # played name alone does not establish a deck copy.
                        self._hand_play.drawn_original = slot.original_id
                        self._hand_play.local_draw = slot.hand_shown
                elif (packet.type == BlockType.PLAY and self._my_player_id is not None
                        and tags.get(T.ZONE) == Zone.PLAY and tags.get(T.CARDTYPE) == CardType.HERO_POWER
                        and tags.get(T.CONTROLLER) == self._my_player_id
                        and packet.entity not in self._untyped_changes
                        and not self.state.game_over and self.counters.active_secret_ids()):
                    self._rewind_checkpoint = None
                    self._action_probe = _ActionProbe(
                        packet, "hero_power", self.counters.numbered_turn,
                        self.counters.active_secret_ids(),
                        opp_board_space=not self._secret_interference(True),
                        own_has_minion=self._has_active_minion(self.state.board),
                    )
                    self._validate_action_probe(self._action_probe)
                elif (packet.type == BlockType.ATTACK and self._my_player_id is not None
                        and tags.get(T.CONTROLLER) == self._my_player_id
                        and packet.entity not in self._untyped_changes
                        and not self.state.game_over and self.counters.active_secret_ids()):
                    self._rewind_checkpoint = None
                    target_id = getattr(packet, "target", None)
                    ttags = (self._entity_tags.get(target_id, {})
                             if isinstance(target_id, int)
                             and target_id not in self._untyped_changes
                             and target_id not in self._concealed_ids else {})
                    tkind = ttags.get(T.CARDTYPE)
                    tctrl = ttags.get(T.CONTROLLER)
                    akind = tags.get(T.CARDTYPE)
                    if tctrl in self._player_entities.values() and tctrl != self._my_player_id:
                        action = None
                        if tkind == CardType.HERO and akind == CardType.MINION:
                            action = "attack_hero_minion"
                        elif tkind == CardType.HERO and akind == CardType.HERO:
                            action = "attack_hero_hero"
                        elif tkind == CardType.MINION and akind in (CardType.MINION, CardType.HERO):
                            action = "attack_minion"
                        if action:
                            self._action_probe = _ActionProbe(
                                packet, action, self.counters.numbered_turn,
                                self.counters.active_secret_ids(),
                                attacker_is_minion=akind == CardType.MINION,
                                opp_board_space=not self._secret_interference(True),
                                own_has_minion=self._has_active_minion(self.state.board),
                                any_minion_on_board=self._has_active_minion((*self.state.board, *self.state.opponent_board)),
                            )
                            self._validate_action_probe(self._action_probe)
        else:
            return body == "CREATE_GAME"
        return True

    def _confirmed_opening_pass(self, packet: packets.Option, block) -> bool:
        # END_TURN has no source. It cannot identify our side or release
        # action_player. Only accept the first option of a fresh root group.
        if (not self.waiting_first_options or not self._mulligan_bound
                or self._turn_evidence != "me" or self.state.current_player != "me"
                or not self.live_evidence.accepting or not isinstance(block, packets.PacketTree)):
            return False
        group = block.packets[-1] if block.packets else None
        return (isinstance(group, packets.Options) and group.options == [packet]
                and packet.optype == "option" and packet.id == 0
                and packet.entity is None and packet.error is None
                and len(self._player_entities) == 2
                and all(self._entity_tags.get(eid, {}).get(T.MULLIGAN_STATE) == Mulligan.DONE
                        for eid in self._player_entities))

    def _paired_opening_inputs(self) -> bool:
        """Validate both adjacent INPUTs again at the local SendChoices."""
        offers = self._mulligan_offers
        if (self._unverified_starter or len(offers) != 2
                or offers.keys() != self._players.input_offers):
            return False
        sizes = {}
        for candidate in offers.values():
            if candidate is None:
                return False
            player = self._players.offer_player(candidate)
            if (player is None or player in sizes
                    or T.MULLIGAN_STATE in self._entity_tags.get(player, {})):
                return False
            controller = self._player_entities[player]
            hand = {eid for eid, tags in self._entity_tags.items()
                    if tags.get(T.CONTROLLER) == controller and tags.get(T.ZONE) == Zone.HAND}
            if hand != set(candidate.choices):
                return False
            sizes[player] = candidate.max
        return (sorted(sizes.values()) in ([3, 4], [3, 5])
                and any(size == 3 and self.matchup.confirms_opening_starter(player)
                        for player, size in sizes.items()))

    def _bind_mulligan(self, offer: packets.Choices) -> bool:
        """A local SendChoices plus a unique complete offer can identify our hand."""
        if (self._zone_snapshot_ready or self.state.game_over or self.state.turn != 1
                or len(self._player_entities) != 2 or len(set(self._player_entities.values())) != 2
                or offer.min != 0 or offer.max not in (3, 4, 5) or len(offer.choices) != offer.max
                or not all(isinstance(eid, int) for eid in offer.choices)
                or len(set(offer.choices)) != offer.max):
            return False
        player = self._players.offer_player(offer)
        if not isinstance(player, int) or player not in self._player_entities:
            return False
        if self._entity_tags.get(player, {}).get(T.MULLIGAN_STATE) != Mulligan.INPUT:
            if not self._paired_opening_inputs():
                return False
            for participant in self._player_entities:
                self._entity_tags.setdefault(participant, {})[T.MULLIGAN_STATE] = Mulligan.INPUT
        controller = self._player_entities[player]
        if offer.max == 5:
            # Some second-player offers include the coin. Verify the complete
            # hand and starting order without inspecting any card identities.
            other = next(eid for eid in self._player_entities if eid != player)
            if self._unverified_starter or not self.matchup.confirms_opening_starter(other):
                return False
            hand = {eid for eid, tags in self._entity_tags.items()
                    if tags.get(T.CONTROLLER) == controller and tags.get(T.ZONE) == Zone.HAND}
            if hand != set(offer.choices):
                return False
        for eid in offer.choices:
            tags = self._entity_tags.get(eid, {})
            if tags.get(T.CONTROLLER) != controller or tags.get(T.ZONE) != Zone.HAND:
                return False
        self._bind_player(controller)
        if self._my_player_id is None:
            return False
        self._zone_snapshot_ready = True
        self.sync_deck_size()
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
        departures = self.graveyard.bind(controller)
        # The final zone dump omits losses. Only restore a friendly copy
        # with a confirmed departure and a known original. Never replay a
        # draw or borrow an opponent's card name.
        for eid, slot in self._unbound_slots.items():
            own = slot.controller == controller
            original = slot.original_id if own else None
            if not slot.transferred:
                if not original or eid not in departures or self._entity_tags[eid].get(T.ZONE) != Zone.GRAVEYARD:
                    continue
                if eid in self._pending_transforms:
                    if self._pending_transforms[eid] != (controller, original):
                        continue
                elif departures[eid] is None:
                    # Suppression already withdrew the SHOW header. Only
                    # an independently known original can remain here.
                    if not self._entity_tags[eid].get(T.SUPPRESS_MILL_ANIMATION):
                        continue
                elif departures[eid] != original or self._entity_cards.get(eid) != original:
                    continue
            generated = slot.generated or slot.zone == Zone.PLAY or is_coin_card_id(original)
            item = self.instances.move(eid, None, "me" if own else "opponent",
                                       Zone(slot.zone).name, self._entered_turn.get(eid, self.state.turn),
                                       origin="generated" if generated else "deck",
                                       allow_origin_upgrade=eid not in self._opening_deck_entities)
            item.transferred = slot.transferred
            item.original_id = original
            if eid in self._pending_transforms:
                # A later change under the new controller has no authority
                # to replace the pre-transfer original.
                self._pending_transforms[eid] = (controller, original) if original else None
        # A spent spell may already be gone, and a board snapshot alone
        # would classify a played minion as generated. Seed each proven
        # friendly draw once before projecting its current zone.
        for eid, slot in self._unbound_slots.items():
            if (slot.played_draw and slot.controller == controller and not slot.transferred
                    and not slot.generated and self._entity_tags[eid].get(T.ZONE) != Zone.DECK):
                item = self.instances.move(eid, None, "me", "DECK", self.state.turn)
                item.original_id = slot.original_id
        for eid in self._entity_tags:
            self._project_entity(eid)
        # A public play is not proof that the card started in either deck.
        # Do not replay draw mutations, secret probes or archetype evidence.
        for event in self._unassigned_plays:
            if name := self._event_name(event):
                self._record_play(name, event.controller == controller, original=False, turn=event.turn)
        self._unassigned_plays.clear()
        for row, destination in self._unassigned_departures:
            self._record_departure(row, destination)
        self._unassigned_departures.clear()
        for rev_eid, (rev_ctrl, rev_cid) in self._pending_revealed_deck.items():
            if rev_ctrl != controller and self._entity_tags.get(rev_eid, {}).get(T.ZONE) == Zone.DECK:
                self.counters.opponent_known_deck[rev_eid] = rev_cid
        self._pending_revealed_deck.clear()
        self._unbound_slots.clear()

    def _restore_original(self, eid: int, prior: tuple[int, str] | None) -> None:
        if slot := self._unbound_slots.get(eid):
            slot.original_id = prior[1] if prior and prior[0] == slot.controller else None
        if item := self.instances.cards.get(eid):
            item.original_id = prior[1] if prior and prior[0] == self._my_player_id else None

    def _original_identity(self, eid: int) -> tuple[int, str] | None:
        if item := self.instances.cards.get(eid):
            if item.original_owner == "me" and item.original_id and self._my_player_id:
                return self._my_player_id, item.original_id
            return None
        # Before perspective binding, keep the controller with the evidence.
        # Only the same confirmed local player can use it in the projection.
        if slot := self._unbound_slots.get(eid):
            return (slot.controller, slot.original_id) if slot.original_id else None
        controller = self._entity_tags.get(eid, {}).get(T.CONTROLLER)
        cid = self._entity_cards.get(eid)
        if (controller and self._my_player_id in (None, controller) and cid
                and cid.upper() not in {"?", "UNKNOWN", "UNKNOWN_CARD"}):
            return controller, cid
        return None

    def _finish_opening_hand(self, player: int) -> None:
        # DONE can precede the local acknowledgement. Freeze the final
        # anonymous hand now, including replacements, never the offer list.
        # INPUT often has a placeholder name. A resolved replacement phase
        # followed by DONE also witnesses the end of this player's mulligan.
        phase = self._entity_tags[player].get(T.MULLIGAN_STATE)
        if not self.matchup.opening_turn or phase not in (Mulligan.INPUT, Mulligan.DEALING, Mulligan.WAITING):
            return
        owner = self._player_entities[player]
        for eid, tags in self._entity_tags.items():
            if (tags.get(T.CONTROLLER) == owner and tags.get(T.ZONE) == Zone.HAND
                    and eid not in self._non_original and self._hand_arrivals.get(eid) in ("unknown", "deck")):
                self._hand_times[eid] = "opening"

    def _record_hand_time(self, eid: int, controller: int | None) -> None:
        turn = self.counters.numbered_turn
        if turn is None or controller not in self._player_entities.values():
            return
        phases = [self._entity_tags.get(player, {}).get(T.MULLIGAN_STATE) for player in self._player_entities]
        if any(phase and phase != Mulligan.DONE for phase in phases):
            return
        # Opening draws, swaps and the first regular draw may all use TURN=1.
        if turn == 1 and (not self.matchup.opening_turn or phases != [Mulligan.DONE, Mulligan.DONE]):
            return
        self._hand_times[eid] = turn

    def _update_tag(self, eid: int, tag: T, value: int, *, inline: bool = False, disputed: bool = False) -> None:
        tags = self._entity_tags.setdefault(eid, {})
        if tag == T.FIRST_PLAYER and eid in self._player_entities:
            self.matchup.first_player(eid, value)
        if tag == T.CARDTYPE:
            self._untyped_changes.discard(eid)
        if tag == T.SUPPRESS_MILL_ANIMATION and value:
            self.graveyard.suppress(eid)
            self.counters.opponent_known_deck.pop(eid, None)
            self._pending_revealed_deck.pop(eid, None)
            self._staged_deck_reveals.pop(eid, None)
        if tag == T.PLAYSTATE and eid in self._player_entities and value in (PlayState.WON, PlayState.LOST, PlayState.TIED):
            self._terminal_states.setdefault(eid, set()).add(value)
        previous_zone = tags.get(T.ZONE)
        if (tag == T.ZONE and previous_zone != value and value in (Zone.PLAY, Zone.SECRET)
                and previous_zone != Zone.PLAY and not tags.keys().isdisjoint(_SECRET_TAGS)):
            # A public effect may move directly from PLAY to SECRET. Clear
            # private evidence before either zone, including a bare move.
            self._clear_secret_tags(tags, inline=inline and not disputed)
        if (value and tags.get(tag) != value and tag in (
                T.TRANSFORM, T.TIMES_BEEN_TRANSFORMED, T.REAL_TIME_TRANSFORM,
                T.TRANSFORMED_FROM_CARD, T.PENDING_TRANSFORM_TO_CARD)):
            self._reset_secret(eid, inline=inline and not disputed)
        if previous_zone == Zone.PLAY and tag == T.ZONE and value != Zone.PLAY:
            self._end_early_stay(eid)
        if tag == T.ZONE and previous_zone != value and (slot := self._unbound_slots.get(eid)):
            # In native logs our draw is often shown only once, in the
            # SHOW_ENTITY packet carrying the move from DECK to HAND.
            slot.hand_shown = bool(previous_zone == Zone.DECK and value == Zone.HAND
                                   and inline and not disputed
                                   and isinstance(self._hslog_parser._parsing_state.entity_packet, packets.ShowEntity)
                                   and self._entity_cards.get(eid))
        if (self._players.input_offers and tag in (T.CONTROLLER, T.ZONE, T.MULLIGAN_STATE)
                and tags.get(tag) != value):
            # Even a move that is later reversed breaks this pair of offers.
            self._players.input_offers = None
        if (tag == T.ZONE and value == Zone.HAND and self._my_player_id is None
                and self._hand_play and self._hand_play.block.entity == eid):
            # Before binding, don't carry a hand-only reveal into a later
            # bare move. A known player's live SHOW can include a hand snapshot.
            self._hand_play.revealed = None
            self._hand_play.local_draw = False
        if tag == T.ZONE and previous_zone == Zone.PLAY and value in (Zone.HAND, Zone.DECK):
            self.live_evidence.stale_instances.add(eid)
        packet = self._hslog_parser._parsing_state.entity_packet if inline else None
        if tag in (T.ZONE, T.CONTROLLER) and tags.get(tag) and tags[tag] != value:
            self._pending_draws.discard(eid)
            # A native entity packet can report the new position first.
            if not packet or disputed or T.ZONE_POSITION not in initial_tags(packet):
                tags.pop(T.ZONE_POSITION, None)
        was_concealed = eid in self._concealed_ids
        if tag == T.ZONE and previous_zone != value and value in (Zone.HAND, Zone.DECK, Zone.SECRET):
            # This can precede perspective binding. Moving to PLAY alone does
            # not establish that the cached identity was publicly revealed.
            keep_public_secret = (
                value == Zone.SECRET and previous_zone == Zone.PLAY and not was_concealed
                and any(tags.get(role) for role in _SECRET_ROLES)
            )
            if not keep_public_secret:
                self._concealed_ids.add(eid)
        if tag == T.ZONE and previous_zone == Zone.DECK and value == Zone.HAND:
            is_prepare_return = (
                self._in_prepare_action(eid)
                or (eid in self._prepare_saved_hand and bool(tags.get(T.PREPARED) or tags.get(T.PREPARE_REVEALED)))
            )
            if not is_prepare_return and not self._in_block_type(BlockType.GAME_RESET):
                self._deck_draws.add(eid)
                # A SHOW_ENTITY can follow the zone change in a later poll. Only
                # bind a pending draw if we knew the perspective at the transition.
                if (self._zone_snapshot_ready and self.tracker_ready
                        and self._my_player_id is not None and tags.get(T.CONTROLLER) == self._my_player_id):
                    self._pending_draws.add(eid)
        if tag == T.ZONE and previous_zone != value and value in (Zone.HAND, Zone.DECK):
            self._pending_zone_packet = packet
        if eid in self._unassigned_zones and tag in (T.CONTROLLER, T.ZONE) and tags.get(tag) != value:
            # A new packet cannot retroactively associate a private name,
            # position or age with the new controller. In the original
            # packet ZONE and ZONE_POSITION can precede CONTROLLER.
            same_packet = (tag == T.CONTROLLER and packet is not None and packet is self._pending_zone_packet
                           and not tags.get(tag) and not disputed
                           and sum(key == T.CONTROLLER for key, _ in packet.tags) == 1)
            if same_packet:
                if previous_zone == Zone.HAND and self._hand_arrivals.get(eid) in ("deck", "returned"):
                    self._record_hand_time(eid, value)
            else:
                if not (isinstance(packet, packets.ShowEntity) and packet.card_id and not disputed):
                    self._conceal_identity(eid)
                if not packet or disputed or T.ZONE_POSITION not in initial_tags(packet):
                    tags.pop(T.ZONE_POSITION, None)
                self._hand_arrivals.pop(eid, None)
                self._hand_times.pop(eid, None)
                if previous_zone == Zone.HAND:
                    self._entered_turn[eid] = self.state.turn
        if tag == T.CONTROLLER and tag in tags and tags[tag] != value and (
                tags[tag] or eid in self.instances.cards or eid in self._unbound_slots):
            if (slot := self._unbound_slots.get(eid)) and not slot.transferred:
                slot.transferred = True
                if eid in self._pending_transforms:
                    prior = self._pending_transforms[eid]
                    slot.original_id = prior[1] if prior and prior[0] == slot.controller else None
            self._hand_arrivals.pop(eid, None)
            self._hand_times.pop(eid, None)
            if previous_zone == Zone.HAND:
                self._entered_turn[eid] = self.state.turn
            self._non_original.add(eid)
            self._public_hand_cards.pop(eid, None)
            self._public_creators.pop(eid, None)
            self._public_creator_dbfs.pop(eid, None)
            self.counters.opponent_known_deck.pop(eid, None)
            self._pending_revealed_deck.pop(eid, None)
            self._staged_deck_reveals.pop(eid, None)
            if eid == self._opponent_coin_entity:
                self._opponent_coin_entity = None
            self.live_evidence.stale_instances.add(eid)
            disguised_play_transfer = (
                self._hand_play is not None and self._hand_play.block.entity == eid
                and (
                    (self._hand_play.controller == self._my_player_id
                     and bool(tags.get(T.DISGUISED) or tags.get(T.IS_USING_DISGUISED_OPTION)))
                    or (inline and isinstance(packet, packets.ShowEntity) and packet.card_id
                        and not disputed and previous_zone == Zone.HAND)
                )
            )
            if not disguised_play_transfer and (
                eid in self._concealed_ids or previous_zone in (Zone.HAND, Zone.DECK, Zone.SECRET)
            ):
                # Control alone cannot reveal an identity from a private packet.
                self._entity_cards.pop(eid, None)
                self._concealed_ids.add(eid)
        if tag == T.CREATOR and tags.get(tag) and tags[tag] != value:
            self.live_evidence.stale_instances.add(eid)
        if value and tag in (T.CREATOR, T.COPIED_FROM_ENTITY_ID, T.TRANSFORMED_FROM_CARD,
                             T.PENDING_TRANSFORM_TO_CARD, T.TRANSFORM, T.TIMES_BEEN_TRANSFORMED,
                             T.REAL_TIME_TRANSFORM):
            if tag == T.CREATOR and inline and isinstance(packet, packets.FullEntity):
                self._opening_deck_entities.discard(eid)
                self._opening_direct_hand.discard(eid)
            if tag != T.CREATOR or eid not in self._opening_deck_entities:
                self._non_original.add(eid)
            if tag != T.CREATOR:
                self._pending_draws.discard(eid)
                self._public_hand_cards.pop(eid, None)
                self.counters.opponent_known_deck.pop(eid, None)
                self._pending_revealed_deck.pop(eid, None)
                self._staged_deck_reveals.pop(eid, None)
                self._invalidate_deck_order_for_entity(eid)
                self.live_evidence.stale_instances.add(eid)
                previous = self._before_packet if inline else self._original_identity(eid)
                if tag == T.TIMES_BEEN_TRANSFORMED:
                    if inline and self._entity_cards.get(eid):
                        self._identified_changes[eid] = max(value, self._identified_changes.get(eid, 0))
                    elif value > self._identified_changes.get(eid, 0):
                        self._entity_cards.pop(eid, None)
                self._pending_transforms.setdefault(eid, previous)
            if tag == T.CREATOR and eid not in self._opening_deck_entities:
                self._opponent_plays.pop(eid, None)
                if self._hand_times.get(eid) == "opening":
                    self._hand_times.pop(eid)
            elif tag == T.COPIED_FROM_ENTITY_ID:
                self._opponent_plays.pop(eid, None)
                if self._hand_times.get(eid) == "opening":
                    self._hand_times.pop(eid)
        if tag == T.CURRENT_PLAYER and eid in self._player_entities and value == 1:
            if self._turn_entity is not None and eid != self._turn_entity:
                self._flag_ahead = True
            self._turn_entity = eid
        if tag == T.MULLIGAN_STATE and eid in self._player_entities and value == Mulligan.DONE:
            self._finish_opening_hand(eid)
        elif (tag == T.MULLIGAN_STATE and eid in self._player_entities
                and tags.get(tag) == Mulligan.DONE and value != Mulligan.DONE):
            # A delayed acknowledgement for an earlier round must not bind
            # a player, even if the new round reuses its choice ID.
            self._mulligan_offers = dict.fromkeys(self._mulligan_offers)
            self.matchup.reenter_mulligan()
            self._hand_times.clear()
            self._mulligan_bound = self._opening_pass_confirmed = False
            self._pending_draws.clear()
            self._recent_draws.clear()
            self.draw_epoch += 1
        prev_launchpad = tags.get(T.LAUNCHPAD)
        tags[tag] = value
        if tag == T.COST and not disputed and self._hand_play is not None and self._hand_play.block.entity == eid and self._hand_play.cost is None:
            self._hand_play.cost = value
        if tag == T.REWIND and value and not disputed:
            if self._rewind_checkpoint and self._rewind_checkpoint.get("entity") == eid:
                self._rewind_checkpoint["confirmed_rewind"] = True
        if tag == T.STARSHIP and value and not disputed:
            self._pending_starship_check.add(eid)
        elif (tag == T.ZONE and value == Zone.PLAY and not inline and not disputed
                and tags.get(T.STARSHIP) and not tags.get(T.LAUNCHPAD)
                and not tags.get(T.IS_RELAUNCHED_STARSHIP)):
            self._pending_starship_check.add(eid)
        if (tag == T.LAUNCHPAD and prev_launchpad and not value and not disputed
                and tags.get(T.STARSHIP) and not tags.get(T.IS_RELAUNCHED_STARSHIP)
                and self._my_player_id is not None
                and tags.get(T.CONTROLLER) in self._player_entities.values()):
            side = "me" if tags[T.CONTROLLER] == self._my_player_id else "opponent"
            self.counters.launch_starship(side, eid)
        if (inline and not disputed and isinstance(packet, packets.ShowEntity)
                and packet.card_id and tags.get(T.ZONE) == Zone.SECRET
                and any(tags.get(role) for role in _SECRET_ROLES)):
            # Quests, Sidequests, Auras, Sigils, Objectives and Rituals revealed via SHOW_ENTITY are public.
            self._concealed_ids.discard(eid)
        if not disputed:
            if tag == T.DISPLAYED_CREATOR and isinstance(value, int) and 0 < value < 2**31:
                self._public_creator_dbfs[eid] = int(value)
            elif tag == T.CREATOR and isinstance(value, int) and value > 0 and eid not in self._public_creators:
                if value not in self._concealed_ids:
                    ctags = self._entity_tags.get(value, {})
                    czone = ctags.get(T.ZONE)
                    cctrl = ctags.get(T.CONTROLLER)
                    if czone in (Zone.PLAY, Zone.GRAVEYARD) or (
                            self._my_player_id is not None and cctrl == self._my_player_id and czone is not None):
                        creator_cid = self._entity_cards.get(value)
                        if creator_cid and creator_cid.strip().upper() not in {"", "?", "UNKNOWN", "UNKNOWN_CARD"}:
                            self._public_creators[eid] = creator_cid
                if inline and tags.get(T.ZONE) == Zone.DECK:
                    self._record_created_deck_entry(eid, packet, tags, was_concealed=was_concealed)
            elif (tag == T.CONTROLLER and inline and tags.get(T.ZONE) == Zone.DECK
                    and tags.get(T.CREATOR) and eid not in self._opening_deck_entities):
                self._record_created_deck_entry(eid, packet, tags, was_concealed=was_concealed)
        if tag in (T.ZONE, T.CONTROLLER, T.DISGUISED, T.IS_USING_DISGUISED_OPTION):
            self._observe_play(eid, self._hslog_parser._parsing_state.current_block)
        if (not self._zone_snapshot_ready and tags.get(T.ZONE) == Zone.DECK
                and tags.get(T.CONTROLLER) in self._player_entities.values()):
            self._opening_deck_owners.add(tags[T.CONTROLLER])
            if (inline and isinstance(packet, packets.FullEntity)
                    and self.state.turn <= 1 and not self.matchup._closed
                    and not tags.get(T.CREATOR)):
                self._opening_deck_entities.add(eid)
        if (inline and isinstance(packet, packets.FullEntity)
                and self.state.turn <= 1 and not self.matchup._closed
                and not self.counters.plays
                and tags.get(T.ZONE) == Zone.HAND and not tags.get(T.CREATOR)
                and eid not in self._opening_deck_entities and previous_zone is None):
            self._opening_direct_hand.add(eid)
        if (inline and isinstance(packet, packets.FullEntity)
                and tag == T.NUM_TURNS_IN_HAND and value > 0
                and tags.get(T.ZONE) == Zone.HAND and self.state.turn > 1
                and eid not in self._hand_times):
            self._reconnect_hand_turns[eid] = int(value)
        if (tag in (T.HAS_DARK_GIFT, T.DARK_GIFT) and value and not disputed
                and self._my_player_id is not None
                and tags.get(T.CONTROLLER) in self._player_entities.values()):
            dg_side = "me" if tags[T.CONTROLLER] == self._my_player_id else "opponent"
            if tags.get(T.ZONE) in (Zone.PLAY, Zone.HAND) and (dg_side == "me" or tag == T.HAS_DARK_GIFT):
                self.counters.dark_gift_entities[dg_side].add(eid)
        if (inline and isinstance(packet, packets.ShowEntity) and not disputed
                and packet.card_id and not tags.get(T.SUPPRESS_MILL_ANIMATION)
                and any(t == T.ZONE and v == Zone.DECK for t, v in packet.tags)
                and tags.get(T.ZONE) == Zone.DECK
                and tags.get(T.CONTROLLER) in self._player_entities.values()
                and (self._in_block_type(BlockType.REVEAL_CARD)
                     or tags.get(T.START_OF_GAME_KEYWORD)
                     or tags.get(T.REVEALED))):
            cid = packet.card_id
            if cid.strip().upper() not in {"", "?", "UNKNOWN", "UNKNOWN_CARD"}:
                self._staged_deck_reveals[eid] = (tags[T.CONTROLLER], cid)
        if (inline and isinstance(packet, packets.ShowEntity) and not disputed
                and tags.get(T.ZONE) == Zone.HAND and tag == T.REVEALED and value
                and self._entity_cards.get(eid)):
            cid = self._entity_cards[eid]
            if cid.strip().upper() not in {"", "?", "UNKNOWN", "UNKNOWN_CARD"}:
                self._public_hand_cards[eid] = cid
        is_prepare_move = False
        if tag == T.ZONE and previous_zone != value:
            if value == Zone.PLAY:
                if not self._in_block_type(BlockType.GAME_RESET):
                    self._just_entered_play.add(eid)
            elif previous_zone == Zone.PLAY:
                self._just_entered_play.discard(eid)
                self._counted_play_dr.discard(eid)
            in_game_reset = self._in_block_type(BlockType.GAME_RESET)
            deck_action_block = self._active_block_of_type(BlockType.DECK_ACTION)
            is_prepare_leave = (
                previous_zone == Zone.HAND and value == Zone.DECK
                and (self._in_prepare_action(eid)
                     or (deck_action_block is not None and deck_action_block.entity == eid
                         and not tags.get(T.IS_USING_TRADE_OPTION) and not tags.get(T.IS_USING_FORGE_OPTION)
                         and not tags.get(T.TRADEABLE) and not tags.get(T.FORGE)))
            )
            is_prepare_return = (
                previous_zone == Zone.DECK and value == Zone.HAND
                and (self._in_prepare_action(eid)
                     or (eid in self._prepare_saved_hand
                         and bool(tags.get(T.PREPARED) or tags.get(T.PREPARE_REVEALED))))
            )
            is_prepare_move = self._in_prepare_action(eid) or is_prepare_return
            if previous_zone == Zone.DECK:
                self.counters.opponent_known_deck.pop(eid, None)
                self._pending_revealed_deck.pop(eid, None)
                self._staged_deck_reveals.pop(eid, None)
                if (value in (Zone.HAND, Zone.GRAVEYARD, Zone.PLAY, Zone.REMOVEDFROMGAME)
                        and self._my_player_id is not None and not in_game_reset
                        and tags.get(T.CONTROLLER) in self._player_entities.values()
                        and not is_prepare_return):
                    draw_side = "me" if tags[T.CONTROLLER] == self._my_player_id else "opponent"
                    left_cid = (
                        (self._entity_cards.get(eid) or None)
                        if (draw_side == "me" or eid not in self._concealed_ids)
                        else None
                    )
                    self.counters.consume_deck_leave(draw_side, entity_id=eid, card_id=left_cid)
            if (value == Zone.DECK and self._zone_snapshot_ready and not self.state.game_over
                    and self._my_player_id is not None and not disputed and not in_game_reset
                    and tags.get(T.CONTROLLER) in self._player_entities.values()):
                mulligan_active = any(
                    self._entity_tags.get(pe, {}).get(T.MULLIGAN_STATE) not in (None, Mulligan.DONE)
                    for pe in self._player_entities
                )
                own_dest = tags[T.CONTROLLER] == self._my_player_id
                side_label = "me" if own_dest else "opponent"
                if is_prepare_leave and previous_zone == Zone.HAND:
                    saved_idx: int | None = None
                    saved_order: tuple[list[tuple[int | None, str]], list[tuple[int | None, str]]] | None = None
                    if not self._in_prepare_action(eid) and not mulligan_active and not tags.get(T.SUPPRESS_MILL_ANIMATION):
                        saved_idx = len(self.counters.shuffles)
                        saved_order = (
                            list(self.counters.deck_order[side_label]["top"]),
                            list(self.counters.deck_order[side_label]["bottom"]),
                        )
                    self._prepare_saved_hand[eid] = (
                        self._entered_turn.get(eid, self.state.turn),
                        self._hand_times.get(eid),
                        self._hand_arrivals.get(eid),
                        saved_idx,
                        side_label,
                        saved_order,
                    )
                if not mulligan_active and not tags.get(T.SUPPRESS_MILL_ANIMATION) and not self._in_prepare_action(eid):
                    insert_source = self._current_insert_source(eid, created_into_deck=False)
                    # Only attach a card_id from already-public evidence; never leak private deck IDs.
                    if previous_zone == Zone.HAND:
                        pub_cid = self._entity_cards.get(eid) if own_dest else self._public_hand_cards.get(eid)
                        if pub_cid and pub_cid.strip().upper() in {"", "?", "UNKNOWN", "UNKNOWN_CARD"}:
                            pub_cid = None
                        self.counters.shuffles.append((self.counters.numbered_turn, side_label, pub_cid, "HAND"))
                        if not own_dest and pub_cid:
                            self.counters.opponent_known_deck[eid] = pub_cid
                        if not self._update_deck_order_on_insert(side_label, pub_cid, insert_source, is_shuffle=True, entity_id=eid):
                            self.counters.true_shuffles[side_label] += 1
                    elif previous_zone == Zone.PLAY:
                        pub_cid = None if was_concealed else self._entity_cards.get(eid)
                        if pub_cid and pub_cid.strip().upper() in {"", "?", "UNKNOWN", "UNKNOWN_CARD"}:
                            pub_cid = None
                        if not own_dest and pub_cid:
                            self.counters.opponent_known_deck[eid] = pub_cid
                        if not self._update_deck_order_on_insert(side_label, pub_cid, insert_source, is_shuffle=True, entity_id=eid):
                            self.counters.true_shuffles[side_label] += 1
                    elif (previous_zone in (None, Zone.SETASIDE) and tags.get(T.CREATOR)
                            and eid not in self._opening_deck_entities):
                        self._record_created_deck_entry(eid, packet, tags, was_concealed=was_concealed)
            if value != Zone.HAND and not (previous_zone == Zone.HAND and value == Zone.DECK and self._in_prepare_action(eid)):
                self._public_hand_cards.pop(eid, None)
                self._reconnect_hand_turns.pop(eid, None)
                if eid == self._opponent_coin_entity:
                    self._opponent_coin_entity = None
                self._opening_direct_hand.discard(eid)
            # Only a SHOW associated with this departure may be withdrawn.
            # Earlier turns and other effects provide independent evidence.
            if value == Zone.GRAVEYARD and eid in self._scope_reveals:
                self._before_loss[eid] = self._scope_reveals.pop(eid)
            else:
                self._scope_reveals.pop(eid, None)
            if previous_zone == Zone.GRAVEYARD:
                self._before_loss.pop(eid, None)
                self.graveyard.leave(eid)
            if is_prepare_return and eid in self._prepare_saved_hand:
                saved_turn, saved_time, saved_arr, saved_idx, saved_side, saved_order = self._prepare_saved_hand.pop(eid)
                self._entered_turn[eid] = saved_turn
                if saved_time is not None:
                    self._hand_times[eid] = saved_time
                if saved_arr is not None:
                    self._hand_arrivals[eid] = saved_arr
                if saved_idx is not None and 0 <= saved_idx < len(self.counters.shuffles):
                    self.counters.shuffles.pop(saved_idx)
                    self.counters.true_shuffles[saved_side] = max(0, self.counters.true_shuffles[saved_side] - 1)
                    if saved_order is not None:
                        self.counters.deck_order[saved_side]["top"] = list(saved_order[0])
                        self.counters.deck_order[saved_side]["bottom"] = list(saved_order[1])
            elif previous_zone == Zone.HAND and value == Zone.DECK and self._in_prepare_action(eid):
                pass  # Keep entered_turn / hand_times / hand_arrivals intact across Prepare.
            else:
                self._entered_turn[eid] = self.state.turn
                if not is_prepare_return:
                    self._hand_times.pop(eid, None)
                if value == Zone.HAND and not disputed:
                    if not is_prepare_return:
                        self._hand_arrivals[eid] = {Zone.DECK: "deck", Zone.PLAY: "returned"}.get(previous_zone, "unknown")
                        if previous_zone in (Zone.DECK, Zone.PLAY):
                            self._record_hand_time(eid, tags.get(T.CONTROLLER))
                else:
                    self._hand_arrivals.pop(eid, None)
        if tag == T.TURN and eid == self._game_entity:
            if self.counters.numbered_turn is None or value < self.counters.numbered_turn:
                # No elapsed turns can be proved across an unnumbered
                # interval or rollback, even for a hand seen before binding.
                for card, info in self._entity_tags.items():
                    if info.get(T.ZONE) == Zone.HAND:
                        self._entered_turn[card] = max(1, value)
                        if item := self.instances.cards.get(card):
                            item.entered_turn = self._entered_turn[card]
            if self.counters.numbered_turn is not None and value < self.counters.numbered_turn:
                self._hand_times.clear()
            self.matchup.turn(value, mulligan_bound=self._mulligan_bound)
            # TURN and the two CURRENT_PLAYER updates may cross poll boundaries.
            # A completed switch can precede TURN. Otherwise wait for fresh proof.
            if value != self.state.turn:
                self._scope_reveals.clear()
                if not self._flag_ahead or value != self.state.turn + 1:
                    self._turn_entity = None
                    self.state.current_player = self._turn_evidence = "unknown"
                self._flag_ahead = False
            self.state.turn = max(1, int(value))
            self.counters.start_turn(self.state.turn, numbered=int(value) > 0)
        elif tag == T.STATE and eid == self._game_entity and value == State.COMPLETE:
            # Recheck names at COMPLETE: a late mapping may resolve or invalidate
            # a short name. Keep numeric evidence independent of display names.
            if not self.state.game_over:
                for name, result in self._players.finals:
                    player = self._players.resolve(name)
                    if player is not None:
                        self._terminal_states.setdefault(player, set()).add(result)
            self._apply_event({"type": "GAME_OVER"})
        if (tag == T.ZONE and previous_zone == Zone.DECK and value == Zone.HAND
                and not is_prepare_move and not self._in_block_type(BlockType.GAME_RESET)
                and self._my_player_id is not None and tags.get(T.CONTROLLER) == self._my_player_id
                and self._entity_cards.get(eid)):
            self.state.own_drawn_cards.append(self._entity_cards[eid])
        self._project_entity(eid)
        if self._hand_play and (self._hand_play.secret is not None or self._hand_play.stable_secrets) and tag in _PROBE_TAGS:
            self._validate_probe(self._hand_play)
        if self._action_probe and tag in _PROBE_TAGS:
            self._validate_action_probe(self._action_probe)

    def _project_entity(self, eid: int) -> None:
        tags = self._entity_tags.get(eid, {})
        if (tags.get(T.ZONE) in (Zone.HAND, Zone.DECK)
                and tags.get(T.CONTROLLER) not in self._player_entities.values()):
            self._unassigned_zones[eid] = tags[T.ZONE]
        else:
            self._unassigned_zones.pop(eid, None)
        if tags.get(T.ZONE) == Zone.GRAVEYARD and tags.get(T.SUPPRESS_MILL_ANIMATION):
            # This must run before perspective binding too. A later bare
            # zone change cannot make a suppressed reveal public.
            self._conceal_identity(eid)
            if eid in self._before_loss:
                self._restore_original(eid, self._before_loss.pop(eid))
        if self._my_player_id is None:
            zone = tags.get(T.ZONE)
            if (slot := self._unbound_slots.get(eid)) and tags.get(T.CREATOR) and eid not in self._opening_deck_entities:
                slot.generated = True
            if (tags.get(T.CONTROLLER) in self._player_entities.values()
                    and (zone in (Zone.HAND, Zone.DECK)
                         or (zone == Zone.PLAY and tags.get(T.CARDTYPE) == CardType.MINION))):
                slot = self._unbound_slots.get(eid)
                if slot is None:
                    is_gen = bool(tags.get(T.CREATOR)) and eid not in self._opening_deck_entities
                    slot = self._unbound_slots[eid] = _UnboundSlot(tags[T.CONTROLLER], zone, generated=is_gen)
                if not slot.transferred and not slot.original_id and eid not in self._pending_transforms:
                    cid = self._entity_cards.get(eid)
                    if cid and cid.upper() not in {"?", "UNKNOWN", "UNKNOWN_CARD"}:
                        slot.original_id = cid
            return
        if eid in self._player_entities:
            own = self._player_entities[eid] == self._my_player_id
            # Only a usable local POWER after DONE can release the action gate.
            if own and T.MULLIGAN_STATE in tags and tags[T.MULLIGAN_STATE] != Mulligan.DONE:
                self.waiting_first_options = True
            # The two flags can change in either order, even across polls.
            active = [entity for entity in self._player_entities
                      if self._entity_tags.get(entity, {}).get(T.CURRENT_PLAYER) == 1]
            self._turn_evidence = "unknown"
            if active == [self._turn_entity]:
                self._turn_evidence = "me" if self._player_entities[active[0]] == self._my_player_id else "opponent"
                effective_turn = (
                    self.counters.numbered_turn + 1
                    if self._flag_ahead and self.counters.numbered_turn is not None
                    else self.counters.numbered_turn
                )
                turn_key = (effective_turn, self._turn_evidence)
                if turn_key != self._last_active_turn_key:
                    self._last_active_turn_key = turn_key
                    self.counters.begin_side_turn(self._turn_evidence)
            self.state.current_player = self._turn_evidence
            if T.TIMEOUT in tags:
                raw_timeout = int(tags[T.TIMEOUT])
                if 1 <= raw_timeout <= 180:
                    if not active or eid == active[0] or self.turn_timeout is None:
                        self.turn_timeout = raw_timeout
                elif not active or eid == active[0]:
                    self.turn_timeout = None
            if T.HERO_ENTITY in tags:
                self.matchup.observe_hero(self, self._player_entities[eid])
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
        own = controller == self._my_player_id
        card_id = self._entity_cards.get(eid)
        unconfirmed_flipped_play = (
            self._hand_play is not None and self._hand_play.block.entity == eid
            and self._hand_play.controller_flipped
            and not (tags.get(T.DISGUISED) or tags.get(T.IS_USING_DISGUISED_OPTION))
        )
        if unconfirmed_flipped_play:
            card_id = None
        elif own and card_id and zone in (Zone.PLAY, Zone.GRAVEYARD):
            # A friendly play is already visible without SHOW_ENTITY. It stays
            # public through a control change until it enters a hidden zone.
            self._concealed_ids.discard(eid)
        elif not own and eid in self._concealed_ids:
            card_id = None
        self.counters.secret(eid, bool(
            not own and controller in self._player_entities.values() and zone == Zone.SECRET
            and not any(tags.get(tag) for tag in _QUEST_TAGS)
        ), other_effect=zone == Zone.SECRET and any(tags.get(tag) for tag in _OTHER_SECRET_ZONE_EFFECTS))
        existing = self.instances.cards.get(eid)
        valid_controller = controller in self._player_entities.values()
        if zone is not None and (existing or (valid_controller and (
                zone in {Zone.HAND, Zone.DECK} or (zone == Zone.PLAY and kind == CardType.MINION)))):
            is_created = (bool(tags.get(T.CREATOR)) and eid not in self._opening_deck_entities) or (own and is_coin_card_id(card_id))
            origin = "generated" if is_created else "deck"
            early = self._unbound_slots.get(eid)
            if (not existing and zone == Zone.PLAY) or (early and early.generated):
                origin = "generated"
            before = (existing.zone, existing.controller, existing.origin) if existing else None
            side = ("me" if own else "opponent") if valid_controller else "unknown"
            item = self.instances.move(eid, card_id, side,
                                       Zone(zone).name, self._entered_turn.get(eid, self.state.turn), origin=origin,
                                       transformed=eid in self._pending_transforms,
                                       allow_origin_upgrade=eid not in self._opening_deck_entities)
            if eid in self._pending_transforms:
                prior = self._pending_transforms.pop(eid)
                item.original_id = (prior[1] if prior and prior[0] == self._my_player_id
                                    and item.original_owner == "me" else None)
            if own and zone == Zone.HAND and eid in self._pending_draws and card_id and item.card_id == card_id:
                self._pending_draws.remove(eid)
                self._record_draw(card_id)
            if not own and zone == Zone.HAND:
                # A zone move may precede identification of the local player.
                # CREATOR describes origin, not necessarily the most recent draw.
                arrival = self._hand_arrivals.get(eid, "unknown")
                if self._is_public_opponent_coin(eid):
                    item.source = "coin"
                else:
                    item.source = "generated" if arrival == "unknown" and origin == "generated" else arrival
            if before != (item.zone, item.controller, item.origin):
                self.sync_deck_size()
        if zone == Zone.PLAY and kind == CardType.MINION and controller in self._player_entities.values():
            side = "me" if own else "opponent"
            if (tags.get(T.DEATHRATTLE) and eid in self._just_entered_play
                    and eid not in self._counted_play_dr):
                self._counted_play_dr.add(eid)
                self.counters.deathrattles_summoned[side] += 1
        if zone == Zone.PLAY and kind == CardType.HERO and controller in self._player_entities.values():
            self.matchup.observe_hero(self, controller)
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

        card = self._place_visible(eid, card_id, destination)
        if card is None:
            return
        card.card_type = getattr(kind, "name", "")
        card.is_spell = kind == CardType.SPELL
        card.cost = tags.get(T.COST, 0)
        card.attack = tags.get(T.ATK, 0)
        card.health = tags.get(T.HEALTH, 0) - tags.get(T.DAMAGE, 0)
        card.tags = {name for key, name in POWER_KEYWORDS.items() if tags.get(key)}
        card.can_attack = not tags.get(T.EXHAUSTED, 0)
        known_body = kind == CardType.MINION and T.ATK in tags and T.HEALTH in tags
        card.coverage = (CardCoverage.PARTIAL_PROXY if known_body and (zone == Zone.PLAY or T.COST in tags)
                         else CardCoverage.OPAQUE)

    def _is_public_opponent_coin(self, eid: int) -> bool:
        """Identify the second player's opening Coin from strictly public zone/turn order."""
        if eid in self._non_original:
            return False
        if eid == self._opponent_coin_entity:
            return True
        if (eid not in self._opening_direct_hand or self._my_player_id is None
                or self._hand_arrivals.get(eid, "unknown") != "unknown"):
            return False
        own_entities = [pe for pe, pid in self._player_entities.items() if pid == self._my_player_id]
        if len(own_entities) != 1 or not self.matchup.confirmed_first_player(own_entities[0]):
            return False
        opp_pid = next((pid for pid in self._player_entities.values() if pid != self._my_player_id), None)
        if opp_pid is None or self._entity_tags.get(eid, {}).get(T.CONTROLLER) != opp_pid:
            return False
        direct = [e for e in self._opening_direct_hand
                  if self._entity_tags.get(e, {}).get(T.CONTROLLER) == opp_pid
                  and self._entity_tags.get(e, {}).get(T.ZONE) == Zone.HAND
                  and e not in self._non_original]
        deck_drawn = [e for e, t in self._entity_tags.items()
                      if t.get(T.CONTROLLER) == opp_pid and t.get(T.ZONE) == Zone.HAND
                      and self._hand_arrivals.get(e) == "deck"]
        if len(direct) == 1 and direct[0] == eid and len(deck_drawn) >= 3:
            self._opponent_coin_entity = eid
            return True
        return False

    def _conceal_identity(self, eid: int) -> None:
        self._concealed_ids.add(eid)
        self._public_hand_cards.pop(eid, None)
        self.counters.opponent_known_deck.pop(eid, None)
        self._pending_revealed_deck.pop(eid, None)
        self._staged_deck_reveals.pop(eid, None)
        invalid = self._entity_cards.pop(eid, None)
        self._place_visible(eid, None, None)
        if item := self.instances.cards.get(eid):
            item.card_id = None
            item.visible = False
        if self._hand_play and self._hand_play.block.entity == eid:
            self._hand_play.revealed = None
            if (self._hand_play.controller != self._my_player_id and self._hand_play.confirmed == invalid
                    and self._entity_tags[eid].get(T.ZONE) == Zone.GRAVEYARD):
                self._hand_play.confirmed = None

    def _apply_identity(self, eid: int, packet: packets.Packet, block) -> None:
        # A pending reveal can finish on a zone tag or on the next opcode.
        if packet is self._invalid_show:
            return
        self._entity_cards[eid] = packet.card_id or ""
        reveal = isinstance(packet, packets.ShowEntity) and packet.card_id
        play = self._hand_play
        if slot := self._unbound_slots.get(eid):
            zone = self._entity_tags[eid].get(T.ZONE)
            if zone == Zone.HAND and self._hand_arrivals.get(eid) == "deck":
                slot.hand_shown = bool(reveal)
            if zone == Zone.PLAY and slot.board_name:
                # Pending names immediately followed by HIDE never reach
                # this point. A new name also invalidates the assumption
                # that a later hidden return put the original back.
                if slot.played_draw and packet.card_id != slot.board_name:
                    self._pending_transforms.setdefault(eid, self._original_identity(eid))
                slot.board_name = packet.card_id or None
            if play and play.block.entity == eid:
                play.local_draw = False
        if play and play.block.entity == eid and not play.confirmed:
            play.revealed = packet.card_id if reveal and block is play.block else None
            if reveal:
                self._observe_play(eid, block)
        if reveal and self._entity_tags[eid].get(T.ZONE) in (Zone.PLAY, Zone.GRAVEYARD):
            self._concealed_ids.discard(eid)

    def _death_boundary(self, previous, current, explicit_end: bool) -> None:
        # hslog may implicitly close one block at DEALING or many at OPTIONS.
        # Only an explicit close can transfer a wave to its parent or the UI.
        while self._death_waves and self._death_waves[-1].block.ended:
            wave = self._death_waves.pop()
            if explicit_end and previous is wave.block:
                if self._death_waves:
                    self._death_waves[-1].rows.extend(wave.rows)
                else:
                    for row in wave.rows:
                        self._record_departure(row, None)
        if (isinstance(current, packets.Block) and current.parent is previous
                and current.type == BlockType.DEATHS):
            self._death_waves.append(_DeathWave(current))

    def _end_early_stay(self, eid: int) -> None:
        if slot := self._unbound_slots.get(eid):
            slot.board_name = None
            slot.local_minion = False
            if self._hand_play and self._hand_play.block.entity == eid:
                self._hand_play.on_board = False

    def _event_name(self, event: _BoardEvent) -> str | None:
        if event.local_copy is None:
            return event.name
        slot = self._unbound_slots.get(event.local_copy)
        if slot and slot.controller == self._my_player_id and slot.played_draw:
            return event.name or slot.original_id
        return None

    def _record_departure(self, row: _BoardEvent, destination: str | None) -> None:
        if self._my_player_id is None:
            self._unassigned_departures.append((row, destination))
            return
        name = self._event_name(row)
        if row.local_copy is not None and not name:
            return
        side = "me" if row.controller == self._my_player_id else "opponent"
        if destination is None:
            self.counters.deaths.append((row.turn, side, name))
            if row.entity_id is not None and row.starship_stats is not None:
                atk, hp = row.starship_stats
                self.counters.record_starship_piece_death(side, row.entity_id, name, atk, hp)
        else:
            self.counters.returns.append((row.turn, side, name, destination))

    def _board_departure(self, eid: int) -> _BoardEvent | None:
        """Freeze only the public board immediately before leaving PLAY."""
        tags = self._entity_tags.get(eid, {})
        controller = tags.get(T.CONTROLLER)
        if (controller not in self._player_entities.values()
                or self.state.game_over or tags.get(T.ZONE) != Zone.PLAY
                or tags.get(T.CARDTYPE) != CardType.MINION or eid in self._untyped_changes
                or tags.get(T.PENDING_TRANSFORM_TO_CARD)):
            return None
        if self._my_player_id is None:
            # Only a resolved play can start this stay. A draw-only reveal
            # still requires proof of local ownership at publication.
            slot = self._unbound_slots.get(eid)
            if (not slot or not slot.board_name or (not slot.local_minion and eid in self._concealed_ids)
                    or slot.board_name != self._entity_cards.get(eid)
                    or slot.board_name.strip().upper() in {"", "?", "UNKNOWN", "UNKNOWN_CARD"}):
                return None
            return _BoardEvent(self.counters.numbered_turn, controller, slot.board_name,
                               eid if slot.local_minion else None)
        own = controller == self._my_player_id
        board = self.state.board if own else self.state.opponent_board
        card = self._visible_cards.get(eid)
        # A move can be public even when the name is missing. Never look
        # back into hand/deck packets or fill it in from a later reveal.
        card_id = None
        if (eid not in self._concealed_ids and card is not None and any(c is card for c in board)
                and card.card_id.strip().upper() not in {"", "?", "UNKNOWN", "UNKNOWN_CARD"}):
            card_id = card.card_id
        ev = _BoardEvent(self.counters.numbered_turn, controller, card_id)
        ev.entity_id = eid
        if tags.get(T.STARSHIP_PIECE):
            ev.starship_stats = (max(0, int(tags.get(T.ATK, 0))), max(0, int(tags.get(T.HEALTH, 0))))
        return ev

    def _observe_play(self, eid: int, block) -> None:
        """Freeze the identity at public resolution, before a bounce or transformation."""
        play = self._hand_play
        if not play or play.block.entity != eid or play.confirmed:
            return
        tags = self._entity_tags[eid]
        own = play.controller == self._my_player_id
        zone = tags.get(T.ZONE)
        destination = zone in (Zone.PLAY, Zone.GRAVEYARD) or (own and zone == Zone.SECRET)
        if tags.get(T.CONTROLLER) != play.controller:
            if zone in (Zone.HAND, Zone.PLAY):
                play.controller_flipped = True
            else:
                self._hand_play = None
                return
        if tags.get(T.CARDTYPE) == CardType.HERO_POWER or (zone != Zone.HAND and not destination):
            self._hand_play = None
        elif destination and block is play.block:
            if play.controller_flipped and not (tags.get(T.DISGUISED) or tags.get(T.IS_USING_DISGUISED_OPTION)):
                return
            # Never take an opposing identity from a cached hand/deck packet.
            play.confirmed = self._entity_cards.get(eid) if own else play.revealed
            play.on_board = zone == Zone.PLAY
            play.resolved = True
            if not own and play.confirmed:
                self._concealed_ids.discard(eid)

    def _finish_block(self, block: packets.Block) -> None:
        if block.type == BlockType.GAME_RESET:
            if self._rewind_checkpoint is not None:
                self._restore_rewind_checkpoint()
                self._rewind_checkpoint = None
            return
        if block.type == BlockType.DECK_ACTION:
            self._prepare_saved_hand.clear()
        if not isinstance(block.entity, int):
            return
        eid = block.entity
        if self._action_probe and self._action_probe.block is block:
            probe, self._action_probe = self._action_probe, None
            self._finish_action_probe(probe)
        if block.type == BlockType.ATTACK and self._my_player_id is not None:
            self.completed_steps.append(f"attack:{eid}")
        elif self._hand_play and self._hand_play.block is block:
            play, self._hand_play = self._hand_play, None
            tags = self._entity_tags.get(eid, {})
            if (self._rewind_checkpoint and self._rewind_checkpoint.get("entity") == eid
                    and not self._rewind_checkpoint.get("confirmed_rewind")):
                self._rewind_checkpoint = None
            own = play.controller == self._my_player_id
            if play.controller_flipped and not (tags.get(T.DISGUISED) or tags.get(T.IS_USING_DISGUISED_OPTION)):
                if not own:
                    self._conceal_identity(eid)
                return
            is_public_secret_effect = (
                tags.get(T.ZONE) == Zone.SECRET and any(tags.get(role) for role in _SECRET_ROLES)
            )
            if not own and tags.get(T.ZONE) in (Zone.HAND, Zone.DECK, Zone.SECRET) and not is_public_secret_effect:
                self._concealed_ids.add(eid)
            if self._my_player_id is None:
                if (tags.get(T.CARDTYPE) != CardType.HERO_POWER and tags.get(T.ZONE) != Zone.SECRET
                        and not tags.get(T.SUPPRESS_MILL_ANIMATION)):
                    self._remember_early_play(eid, play, tags)
                return
            if (not play.confirmed or tags.get(T.CARDTYPE) == CardType.HERO_POWER
                    or (not own and tags.get(T.ZONE) == Zone.SECRET)):
                return
            if own and (play.secret is not None or play.stable_secrets):
                self._check_secret(play, tags)
            side = "me" if own else "opponent"
            if tags.get(T.CARDTYPE) == CardType.SPELL:
                self.counters.record_spell(side, tags.get(T.SPELL_SCHOOL))
            elif tags.get(T.CARDTYPE) == CardType.MINION:
                paid_cost = play.cost if play.cost is not None else tags.get(T.COST)
                self.counters.record_minion_play(
                    side, eid, play.confirmed,
                    paid_cost, tags.get(T.CARDRACE), bool(tags.get(T.DEATHRATTLE)),
                )
            elif play.confirmed in RAFAAM_CARD_IDS:
                self.counters.rafaam_played[side].add(play.confirmed)
            instance = self.instances.cards.get(eid)
            eligible = not own and instance and instance.original_owner == "opponent" and eid in self._deck_draws
            self._record_play(play.confirmed, own, instance is None or instance.origin == "deck",
                              turn=play.turn, evidence_id=eid if eligible else None)

    def _remember_early_play(self, eid: int, play: _HandPlay, tags: dict) -> None:
        slot = self._unbound_slots.get(eid)
        if play.confirmed:
            self._unassigned_plays.append(_BoardEvent(play.turn, play.controller, play.confirmed))
        elif (not play.resolved or not play.local_draw or not slot or slot.transferred
              or eid in self._pending_transforms or not play.drawn_original
              or self._entity_cards.get(eid) != play.drawn_original):
            return
        if not slot:
            return
        minion = play.on_board and tags.get(T.ZONE) == Zone.PLAY and tags.get(T.CARDTYPE) == CardType.MINION
        if minion and play.confirmed and play.confirmed == self._entity_cards.get(eid):
            slot.board_name = play.confirmed
        original = play.drawn_original
        if (not original or is_coin_card_id(original) or slot.original_id != original or slot.generated
                or tags.get(T.COPIED_FROM_ENTITY_ID)):
            return
        if eid in self._pending_transforms:
            if self._pending_transforms[eid] != (slot.controller, original):
                return
        elif play.confirmed and play.confirmed != original:
            return
        slot.played_draw = True
        if not play.confirmed:
            self._unassigned_plays.append(_BoardEvent(play.turn, play.controller, None, eid))
            if minion:
                slot.local_minion = True
                slot.board_name = original

    def _clear_secret_tags(self, tags: dict, *, inline: bool) -> None:
        # A role can precede the zone in this packet. Never classify a new
        # slot using tags left over from a private zone or previous identity.
        current = dict(self._hslog_parser._parsing_state.entity_packet.tags) if inline else {}
        for role in _SECRET_TAGS:
            if role not in current:
                tags.pop(role, None)

    def _reset_secret(self, eid: int, *, inline: bool = False) -> None:
        self.counters.secret(eid, False)
        self._clear_secret_tags(self._entity_tags.get(eid, {}), inline=inline)
        if self._hand_play and self._hand_play.block.entity == eid:
            self._hand_play.secret = None
            self._hand_play.stable_secrets = frozenset()
        if self._action_probe and eid in self._action_probe.stable_secrets:
            self._action_probe = None

    def _action_probe_valid(self, probe: _ActionProbe) -> bool:
        return not (
            self.state.game_over or probe.turn is None or probe.turn != self.counters.numbered_turn
            or self._turn_evidence != "me" or self.state.current_player != "me"
            or self.counters.active_secret_ids() != probe.stable_secrets
            or self._secret_interference(False)
        )

    def _validate_action_probe(self, probe: _ActionProbe) -> None:
        if not self._action_probe_valid(probe):
            self._action_probe = None

    def _has_active_minion(self, board: Iterable[Card]) -> bool:
        return any(
            not self._entity_tags.get(int(c.instance_id), {}).get(T.DORMANT)
            for c in board if c.instance_id is not None
        )

    @staticmethod
    def _block_has_trigger(block: packets.Block) -> bool:
        stack = list(block.packets)
        while stack:
            item = stack.pop()
            if isinstance(item, packets.Block):
                if item.type == BlockType.TRIGGER:
                    return True
                stack.extend(item.packets)
            elif isinstance(item, packets.SubSpell):
                stack.extend(item.packets)
        return False

    def _finish_action_probe(self, probe: _ActionProbe) -> None:
        if (self._action_probe_valid(probe) and probe.turn is not None
                and not self._block_has_trigger(probe.block)):
            payload: dict[str, Any] = {
                "action": probe.action,
                "turn": probe.turn,
                "opp_board_space": probe.opp_board_space and not self._secret_interference(True),
                "own_has_minion": probe.own_has_minion,
                "attacker_is_minion": probe.attacker_is_minion,
            }
            if probe.action == "attack_hero_hero":
                payload["any_minion_on_board"] = probe.any_minion_on_board
            self.counters.record_probe(probe.stable_secrets, payload)

    def _secret_interference(self, minion: bool) -> bool:
        occupied = 0
        for eid, tags in self._entity_tags.items():
            zone = tags.get(T.ZONE)
            if zone == Zone.SECRET and tags.get(T.CONTROLLER) not in self._player_entities.values():
                return True
            if (tags.get(T.SECRET_LOCKED)
                    and (eid == self._game_entity or eid in self._player_entities or zone == Zone.SECRET)):
                return True
            # A bare move out of hand cannot make a cached type public.
            if (minion and zone == Zone.PLAY and tags.get(T.CONTROLLER) != self._my_player_id
                    and (eid in self._concealed_ids or eid in self._untyped_changes
                         or tags.get(T.CARDTYPE) in (CardType.MINION, CardType.LOCATION, None))):
                occupied += 1
                if occupied >= 7:
                    return True
        return False

    def _validate_probe(self, play: _HandPlay) -> None:
        # A lock, extra slot, counter or uncertainty at ANY point in the
        # interaction disqualifies it, even when resolved before BLOCK_END.
        if play.secret is None and not play.stable_secrets:
            return
        tags = self._entity_tags[play.block.entity]
        invalid = (
            self.state.game_over or play.turn is None or play.turn != self.counters.numbered_turn
            or self._turn_evidence != "me" or self.state.current_player != "me"
            or play.block.entity in self._untyped_changes
            or tags.get(T.CONTROLLER) != self._my_player_id or tags.get(T.COUNTER)
            or play.kind not in (CardType.SPELL, CardType.MINION) or tags.get(T.CARDTYPE) != play.kind
            or self._secret_interference(play.kind == CardType.MINION)
        )
        if invalid or play.secret is not self.counters.single_secret():
            play.secret = None
        if invalid or self.counters.active_secret_ids() != play.stable_secrets:
            play.stable_secrets = frozenset()

    def _check_secret(self, play: _HandPlay, tags: dict) -> None:
        self._validate_probe(play)
        if (play.turn is None
                or any(isinstance(p, (packets.Block, packets.SubSpell)) for p in play.block.packets)):
            return
        valid_spell = play.kind == CardType.SPELL and tags.get(T.ZONE) == Zone.GRAVEYARD
        valid_minion = play.kind == CardType.MINION and tags.get(T.ZONE) == Zone.PLAY
        if not (valid_spell or valid_minion):
            return
        if play.secret is not None:
            if valid_spell:
                play.secret.setdefault("spell", play.turn)
            elif valid_minion:
                play.secret.setdefault("minion", play.turn)
        if play.stable_secrets:
            board_space = not self._secret_interference(True)
            own_has_minion = self._has_active_minion(self.state.board)
            self.counters.record_probe(play.stable_secrets, {
                "action": "spell" if valid_spell else "minion",
                "turn": play.turn,
                "opp_board_space": board_space,
                "own_has_minion": own_has_minion,
            })
            # Check if this play completed our exact 3rd card played this turn.
            own_pe = next((pe for pe, pid in self._player_entities.items() if pid == self._my_player_id), None)
            if own_pe is not None and int(self._entity_tags.get(own_pe, {}).get(T.NUM_CARDS_PLAYED_THIS_TURN, 0)) == 3:
                self.counters.record_probe(play.stable_secrets, {
                    "action": "third_card",
                    "turn": play.turn,
                    "opp_board_space": board_space,
                    "own_has_minion": own_has_minion,
                })

    def opponent_evidence(self) -> tuple[str, ...]:
        """Public original-card plays in first-play order, one observation per instance."""
        return tuple(self._opponent_plays.values())

    def _record_play(self, card_id: str, own: bool, original: bool, *, turn: int | None,
                     evidence_id: int | None = None) -> None:
        if card_id.strip().upper() in {"", "?", "UNKNOWN", "UNKNOWN_CARD"}:
            return
        if (not own and original and evidence_id is not None and evidence_id not in self._non_original
                and not is_coin_card_id(card_id)):
            self._opponent_plays.setdefault(evidence_id, card_id)
        self.counters.plays.append((turn, "me" if own else "opponent", card_id))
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
        if text.startswith("{"):
            payload = json.loads(text)
            kind = str(payload.get("type", payload.get("event", ""))).upper()
            if kind not in _GAME_STARTS and kind not in _GAME_ENDS:
                return {"type": ""}
            fields = {key: payload[key] for key in ("match_id", "matchId", "result", "player", "controller")
                      if key in payload}
            if kind in _GAME_STARTS:
                return {"type": kind, "match_id": _boundary_id(fields)}
            if not isinstance(fields.get("result"), str):
                fields.pop("result", None)
            return {"type": kind, **fields}
        match = re.match(r"^(?P<kind>[A-Z_]+)(?::|\s+)?\s*(?P<rest>.*)$", text)
        if not match:
            return {"type": text}
        event: dict[str, Any] = {"type": match.group("kind")}
        for token in match.group("rest").split():
            if "=" in token:
                key, value = token.split("=", 1)
                if key in {"match_id", "matchId"}:
                    event[key] = value.strip("\"'")
                    continue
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


_Choice = tuple[Card, ActionRef, str]


def _can_damage_ally(card: Card, minion_only: bool) -> bool:
    return minion_only or bool(card.deathrattle_enemy_hero_damage or card.deathrattle_draw)


def _damage_targets(enemies: list[_Choice], allies: list[_Choice], *, minion_only: bool = False) -> Iterable[_Choice]:
    yield from enemies
    # Preserve the existing face-spell/power action space except for friendly deathrattles.
    for choice in allies:
        if _can_damage_ally(choice[0], minion_only):
            yield choice


def _board_full_for(state: GameState, card: Card) -> bool:
    implicit_minion = not card.card_type and not card.is_spell and card.effects.isdisjoint(EFFECTS)
    return len(state.board) >= 7 and (card.card_type == "MINION" or implicit_minion)


def legal_actions(state: GameState) -> list[Action]:
    from collections import Counter

    actions = [Action("pass", description="结束回合")]
    visible = [*state.hand, *state.board, *state.opponent_board]
    identities = Counter(c.instance_id for c in visible if c.instance_id is not None)
    names = Counter(c.name for c in visible)

    def choices(cards: list[Card], side: str, zone: str, label: str) -> list[_Choice]:
        result = []
        local_names = Counter(c.name for c in cards)
        for index, card in enumerate(cards, 1):
            if card.instance_id is not None and identities[card.instance_id] != 1:
                continue
            if not card.position_known and local_names[card.name] > 1:
                continue
            ref = ActionRef(card.instance_id, side, zone, index, card.position_known)
            name = card.name
            if names[name] > 1:
                position = f"第{index}张" if card.position_known else ""
                name = f"{name}（{label}{position}）"
            result.append((card, ref, name))
        return result

    allies = choices(state.board, "me", "PLAY", "我方")
    enemies = choices(state.opponent_board, "opponent", "PLAY", "对方")
    # Unaddressable taunts still block other attacks.
    taunted = any(c.taunt for c in state.opponent_board)
    defenders = [choice for choice in enemies if choice[0].taunt] if taunted else enemies
    for card, source, name in choices(state.hand, "me", "HAND", "手牌"):
        if card.cost > state.mana or _board_full_for(state, card):
            continue
        play = Action("play", card.card_id, description=f"使用 {name}", source_ref=source)
        if "aoe" in card.effects:
            play.target = "enemy_board"
            actions.append(play)
            continue
        if "single_removal" in card.effects:
            targets = enemies
        elif "direct_damage" in card.effects:
            minion_only = "minion_only" in card.effects
            if not minion_only:
                actions.append(replace(play, target="enemy_hero", description=f"使用 {name} → 敌方英雄"))
            targets = _damage_targets(enemies, allies, minion_only=minion_only)
        elif "buff" in card.effects:
            targets = allies
        else:
            actions.append(play)
            continue
        for target, ref, label in targets:
            actions.append(Action("play", card.card_id, target.card_id, description=f"使用 {name} → {label}",
                                  source_ref=source, target_ref=ref))
    if state.hero_power_available and state.hero_power_damage > 0 and state.mana >= state.hero_power_cost:
        actions.append(Action("hero_power", target="enemy_hero", attack=state.hero_power_damage,
                              description="使用英雄技能 → 敌方英雄"))
        for target, ref, label in _damage_targets(enemies, allies):
            actions.append(Action("hero_power", target=target.card_id, attack=state.hero_power_damage,
                                  description=f"使用英雄技能 → {label}", target_ref=ref))
    if _armed(state):
        for target, ref, label in defenders:
            actions.append(Action("hero_attack", target=target.card_id, attack=state.hero_weapon_attack,
                                  description=f"英雄攻击 → {label}", target_ref=ref))
        if not taunted:
            actions.append(Action("hero_attack", target="enemy_hero", attack=state.hero_weapon_attack,
                                  description="英雄攻击 → 敌方英雄"))
    for card, source, name in allies:
        if card.attack > 0 and card.can_attack and card.attacks_remaining > 0:
            for target, ref, label in defenders:
                actions.append(Action("attack", card.card_id, target.card_id, card.attack,
                                      f"{name} 攻击 {label}", source, ref))
            if card.can_attack_face and not taunted:
                actions.append(Action("attack", card.card_id, "enemy_hero", card.attack,
                                      f"{name} 攻击 英雄", source))
    return actions


def _action_key(action: Action) -> tuple[Any, ...]:
    return action.kind, action.card_id, action.target, action.source_ref, action.target_ref


def _equivalent(cards: Iterable[Card], card_id: str) -> bool:
    """Legacy IDs may collapse copies only when every gameplay field agrees."""
    copies = (c for c in cards if c.card_id == card_id)
    first = next(copies, None)
    return first is not None and all(replace(c, instance_id=first.instance_id) == first for c in copies)


def resolve_action(state: GameState, action: Action) -> Action | None:
    """Bind a caller's action to this exact step, ignoring only display and attack previews."""
    if not isinstance(action, Action):
        return None
    for ref in (action.source_ref, action.target_ref):
        if ref is not None and (not isinstance(ref, ActionRef) or type(ref.position) is not int
                                or type(ref.position_known) is not bool):
            return None
    if action.source_ref is None and action.card_id is not None:
        cards = state.hand if action.kind == "play" else state.board
        if not _equivalent(cards, action.card_id):
            return None
    matches = []
    for candidate in legal_actions(state):
        if candidate.kind != action.kind or candidate.card_id != action.card_id:
            continue
        if action.source_ref is not None and action.source_ref != candidate.source_ref:
            continue
        if action.target_ref is not None and action.target_ref != candidate.target_ref:
            continue
        if candidate.target != action.target:
            # Legacy all-enemy spells may omit the target or name the enemy hero.
            if not (candidate.kind == "play" and candidate.target == "enemy_board"
                    and candidate.target_ref is None and action.target in (None, "enemy_hero")):
                continue
        matches.append(candidate)
    if not matches:
        return None
    choice = matches[0]
    if action.target_ref is None:
        ref = choice.target_ref
        if ref is None:
            if any(a.target_ref is not None for a in matches):
                return None
        else:
            if any(a.target_ref is None for a in matches):
                return None
            # Check both raw boards. A matching copy with uncertain position or a
            # conflicting ID cannot silently redirect a legacy spell to the other side.
            effects = state.hand[choice.source_ref.position - 1].effects if choice.kind == "play" else set()
            if choice.kind == "hero_power" or "direct_damage" in effects:
                if (any(c.card_id == choice.target for c in state.opponent_board)
                        and any(c.card_id == choice.target and _can_damage_ally(c, "minion_only" in effects)
                                for c in state.board)):
                    return None
            board = state.board if ref.controller == "me" else state.opponent_board
            if not _equivalent(board, choice.target):
                return None
    return choice


def _is_legal_action(state: GameState, action: Action) -> bool:
    return resolve_action(state, action) is not None


def apply_action(state: GameState, action: Action) -> GameState:
    legal = resolve_action(state, action)
    return _apply_resolved(state, legal) if legal is not None else state.copy()


def _apply_resolved(state: GameState, action: Action) -> GameState:
    """Only for actions generated from this state. Positions index the pre-action lists."""
    next_state = state.copy()
    target = None
    if action.target_ref is not None:
        board = next_state.board if action.target_ref.controller == "me" else next_state.opponent_board
        target = board[action.target_ref.position - 1]
    if action.kind == "play":
        card = next_state.hand.pop(action.source_ref.position - 1)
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
        elif "single_removal" in card.effects:
            next_state.opponent_board.pop(action.target_ref.position - 1)
        elif "direct_damage" in card.effects:
            damage = max(card.damage, card.attack, 1) + _spell_damage_bonus(next_state)
            if target is None:
                damage = _deal_hero_damage(next_state, damage)
            else:
                damage = _deal_minion_damage(target, damage, "Poisonous" in card.tags)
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
        next_state.mana -= next_state.hero_power_cost
        next_state.hero_power_available = False
        if target is None:
            _deal_hero_damage(next_state, next_state.hero_power_damage)
        else:
            _deal_minion_damage(target, next_state.hero_power_damage)
    elif action.kind == "hero_attack":
        if target is None:
            _deal_hero_damage(next_state, next_state.hero_weapon_attack)
        else:
            _deal_minion_damage(target, next_state.hero_weapon_attack)
            _deal_hero_damage(next_state, target.attack, friendly=True)
        next_state.hero_weapon_durability -= 1
        if not next_state.hero_weapon_durability:
            next_state.hero_weapon_attack = 0
        next_state.hero_attacks_remaining -= 1
        next_state.hero_can_attack = next_state.hero_attacks_remaining > 0
    elif action.kind == "attack":
        attacker = next_state.board[action.source_ref.position - 1]
        attacker.attacks_remaining -= 1
        attacker.can_attack = attacker.attacks_remaining > 0
        attacker.can_attack_face = attacker.can_attack_face and attacker.can_attack
        if target is None:
            dealt = _deal_hero_damage(next_state, attacker.attack)
        else:
            dealt = _deal_minion_damage(target, attacker.attack, "Poisonous" in attacker.tags)
            _deal_minion_damage(attacker, target.attack, "Poisonous" in target.tags)
        if "Lifesteal" in attacker.tags:
            next_state.hero_health = min(30, next_state.hero_health + dealt)
    _remove_dead_minions(next_state)
    return next_state


def _state_signature(state: GameState) -> tuple[Any, ...]:
    def cards(items: list[Card]) -> tuple[tuple[Any, ...], ...]:
        values = tuple(
            (
                card.card_id,
                card.instance_id,
                card.position_known,
                card.name,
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
        )
        # Old puzzles without duplicate definitions or IDs can still share
        # equivalent search nodes. Otherwise position is part of the action.
        if any(c.instance_id is not None for c in items) or len({c.card_id for c in items}) != len(items):
            return values
        return tuple(sorted(values))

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
    """保留已知实例、同名牌与牌库顺序的残局搜索状态签名。"""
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
    updated = _apply_resolved(state, action)
    return updated if updated != state else None


def _unknown_draw(before: GameState, after: GameState) -> bool:
    return before.deck_size > after.deck_size and not before.deck


def _replay_with_coverage(state: GameState, actions: Iterable[Action]) -> tuple[GameState, CardCoverage] | None:
    """Retain the weakest evidence, even after a drawn proxy leaves the hand."""
    current = state
    coverage = _state_card_coverage(state)
    if state.secrets and coverage is CardCoverage.EXACT:
        coverage = CardCoverage.PARTIAL_PROXY
    previous = None
    for action in actions:
        if previous is not None and previous.kind == "pass":
            return None
        if not can_act(current) or not isinstance(action, Action):
            return None
        legal = resolve_action(current, action)
        if legal is None:
            return None
        updated = _advance_action(current, legal)
        if updated is None:
            return None
        step = _state_card_coverage(updated)
        if _coverage_rank(step) < _coverage_rank(coverage):
            coverage = step
        if coverage is CardCoverage.EXACT and _unknown_draw(current, updated):
            coverage = CardCoverage.PARTIAL_PROXY
        current, previous = updated, legal
    return (current, coverage) if previous is not None else None


def replay_turn(state: GameState, actions: Iterable[Action]) -> GameState | None:
    """Return the final position for an executable nonempty line, or None."""
    outcome = _replay_with_coverage(state, actions)
    return outcome[0] if outcome else None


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
            if updated is not None and not _unknown_draw(current, updated) and _state_signature(updated) != signature:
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


@dataclass(slots=True)
class PlannerTrace:
    """Counts only. The candidate denominator is the final beam plus the DFS line."""
    dfs_nodes: int = 0
    dfs_exhausted: bool = False
    timed_out: bool = False
    generated: int = 0
    illegal: int = 0
    duplicates: int = 0
    truncated: int = 0
    returned: int = 0
    simulated_wins: int = 0
    retained_win: bool = False


def _lethal_first(
    state: GameState,
    strategy: str,
    deadline: float,
    max_nodes: int = 4000,
    trace: PlannerTrace | None = None,
) -> tuple[float, list[Action]]:
    if not can_act(state):
        return 0, []
    best_damage = 0
    best_actions: list[Action] = []
    finished = False
    visited: set[tuple[Any, ...]] = set()
    nodes = 0

    def visit(current: GameState, actions: list[Action]) -> None:
        nonlocal best_damage, best_actions, nodes, finished
        if current.hero_health <= 0:
            return
        if nodes >= max_nodes or time.perf_counter() > deadline:
            finished = True
            if trace is not None:
                trace.dfs_exhausted = nodes >= max_nodes
                trace.timed_out = nodes < max_nodes
            return
        nodes += 1
        damage = state.opponent_health + state.opponent_armor - current.opponent_health - current.opponent_armor
        if current.opponent_health <= 0:
            finished = True
            best_damage = damage
            best_actions = actions
            return
        if damage > best_damage:
            best_damage, best_actions = damage, actions
        if not can_act(current):
            return
        key = _state_signature(current)
        if key in visited:
            return
        visited.add(key)
        options = [action for action in legal_actions(current) if action.kind != "pass"]
        def priority(action: Action) -> tuple[bool, int]:
            direct = action.kind == "attack" and action.target == "enemy_hero"
            if action.kind == "play" and action.source_ref is not None:
                source = current.hand[action.source_ref.position - 1]
                direct = "direct_damage" in source.effects or "Charge" in source.tags
            return not direct, -action.attack

        options.sort(key=priority)
        for action in options:
            if finished:
                break
            updated = _advance_action(current, action)
            if updated is None:
                continue
            # A zero-cost buff or summon may affect only our side. The full
            # signature, including remaining attacks, handles revisits above.
            visit(updated, [*actions, action])

    visit(state, [])
    if trace is not None:
        trace.dfs_nodes = nodes
    return best_damage, best_actions


def plan_routes(
    state: GameState,
    strategy: str = "节奏",
    beam_width: int = 8,
    depth: int = 3,
    max_routes: int = 3,
    *,
    trace: PlannerTrace | None = None,
) -> list[Route]:
    if max_routes < 1:
        raise ValueError("max_routes must be positive")
    if trace is None:
        trace = PlannerTrace()
    else:
        trace.__init__()
    if not can_act(state):
        return []
    max_routes = min(max_routes, 5)
    start = time.perf_counter()
    deadline = start + 0.22
    _, lethal_actions = _lethal_first(state, strategy, deadline, trace=trace)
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
        expanded.sort(key=lambda pair: (pair[0].hero_health > 0, pair[0].opponent_health <= 0,
                                        evaluate_state(pair[0], strategy)), reverse=True)
        candidates = expanded[:max(1, beam_width)]
        if time.perf_counter() > deadline:
            trace.timed_out = True
            break
    routes: list[Route] = []
    wins: list[Route] = []
    seen: set[tuple[Any, ...]] = set()
    for actions in [lethal_actions, *(line for _, line in candidates)]:
        if not actions:
            continue
        trace.generated += 1
        signature = tuple(_action_key(action) for action in actions)
        if signature in seen:
            trace.duplicates += 1
            continue
        seen.add(signature)
        outcome = _replay_with_coverage(state, actions)
        if outcome is None:
            trace.illegal += 1
            continue
        final, coverage = outcome
        # Passing is always legal at the root. Never let a later risk scorer
        # or a model recommend dying to fatigue or a counterattack instead.
        if final.hero_health <= 0:
            trace.illegal += 1
            continue
        won = coverage is CardCoverage.EXACT and final.opponent_health <= 0 < final.hero_health
        terminal = final.game_over or min(final.hero_health, final.opponent_health) <= 0
        damage = state.opponent_health + state.opponent_armor - final.opponent_health - final.opponent_armor
        basis = {CardCoverage.EXACT: "exact", CardCoverage.PARTIAL_PROXY: "estimate",
                 CardCoverage.OPAQUE: "unknown"}[coverage]
        threat = sum(card.attack for card in final.opponent_board)
        life = max(final.hero_health + final.hero_armor, 1)
        die_next = 0.0 if terminal or basis == "unknown" else min(1.0, max(0.0, (threat + 4 - life) / life))
        label = "极限斩杀" if won else "节奏施压"
        value = evaluate_state(final, strategy)
        routes.append(Route(label, actions, value, float(won), die_next,
                            [f"评估分 {value:.2f}", f"coverage={coverage.value}"],
                            ["effect_simulator", "lethal_dfs", "beam_search"], basis,
                            damage if basis != "unknown" else None, terminal, coverage))
        if final.opponent_health <= 0:
            wins.append(routes[-1])
    ranked = sorted(routes, key=lambda r: (r.lethal_probability, r.score), reverse=True)
    selected = ranked[:max_routes]
    # Keep the primary choice unchanged. A simulation under partial coverage
    # can earn a comparison slot but cannot certify lethal or override Gate 1.
    if max_routes > 1 and wins and not any(route in wins for route in selected):
        selected[-1] = max(wins, key=lambda r: r.score)
    trace.returned = len(selected)
    trace.truncated = len(ranked) - len(selected)
    trace.simulated_wins = len(wins)
    trace.retained_win = any(route in wins for route in selected)
    return selected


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
    lines = []
    for line_id, route in enumerate(routes):
        final = state
        for action in route.actions:
            final = apply_action(final, action)
        value = evaluate_state(final, strategy)
        lines.append(CandidateLine(
            line_id=line_id, label=route.display_label(),
            actions=tuple(action.description for action in route.actions),
            j_risk=value, cvar=value - route.die_next_turn_probability,
            mean_value=value, die_next_turn_probability=route.die_next_turn_probability,
            lethal_probability=0.0, card_coverage=route.coverage or CardCoverage.OPAQUE,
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
