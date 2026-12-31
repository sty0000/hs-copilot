"""Minimal, public opening evidence for local match history."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from hearthstone.enums import CardClass, CardType, GameTag as T, Mulligan, Zone
from hearthstone.utils import CARDCLASS_HERO_MAP

if TYPE_CHECKING:
    from .engine import StreamingStateAdapter


_HEROES = {hero: cls.name for cls, hero in CARDCLASS_HERO_MAP.items() if cls != CardClass.WHIZBANG}
PLAYABLE_CLASSES = frozenset(_HEROES.values())


@dataclass(frozen=True, slots=True)
class OpeningMatchup:
    own: str | None
    opponent: str | None
    first: bool | None


def _hero_class(adapter: StreamingStateAdapter, hero: int, owner: int) -> str | None:
    tags = adapter._entity_tags.get(hero, {})
    # SHOW_ENTITY can restore visibility without replacing CLASS. In that case
    # the cached class could still describe a private hand or deck identity.
    if (tags.get(T.ZONE) != Zone.PLAY or tags.get(T.CONTROLLER) != owner
            or tags.get(T.CARDTYPE) != CardType.HERO or hero in adapter._concealed_ids
            or hero in adapter._untyped_changes or hero in adapter.live_evidence.stale_instances):
        return None
    # Only inspect the active public hero. Never infer a class from deck,
    # hand, hero power, skin prefix or a card observed later in the game.
    base = _HEROES.get(adapter._entity_cards.get(hero))
    if T.CLASS not in tags:
        return base
    try:
        name = CardClass(tags[T.CLASS]).name
    except ValueError:
        return None
    return name if name in PLAYABLE_CLASSES and base in (None, name) else None


class MatchupEvidence:
    def __init__(self) -> None:
        self._classes: dict[int, str | None] | None = None
        self._observed_play_classes: dict[int, str] = {}
        self._turn_one = False
        self._closed = False
        self._early_offer = False
        self._first: set[int] = set()
        self._conflict = False

    def turn(self, value: int, *, mulligan_bound: bool) -> None:
        # The adapter's playable turn defaults to 1, even during setup.
        # A skipped first turn or a rollback cannot reopen the capture window.
        if self._closed:
            return
        if value == 1:
            self._turn_one = True
        elif value != 0 or self._turn_one:
            self._closed = True
            if self._early_offer and not mulligan_bound:
                self._classes = {}

    def reenter_mulligan(self) -> None:
        self._closed = True
        if self._early_offer:
            self._classes = {}

    @property
    def opening_turn(self) -> bool:
        return self._turn_one and not self._closed

    def first_player(self, entity: int, value: int) -> None:
        if value == 1:
            self._first.add(entity)
        elif value != 0 or entity in self._first:
            self._conflict = True

    def confirms_opening_starter(self, entity: int) -> bool:
        """Require an explicit first turn and an unrevoked first-player tag."""
        return self.opening_turn and not self._conflict and self._first == {entity}

    def confirmed_first_player(self, entity: int) -> bool:
        """Unrevoked FIRST_PLAYER evidence for the game (even after turn 1 closes)."""
        return not self._conflict and self._first == {entity}

    def observe_hero(self, adapter: StreamingStateAdapter, player_id: int) -> str | None:
        """Record a player's currently public active hero class in Zone.PLAY without mutating opening matchup."""
        entities = [eid for eid, pid in adapter._player_entities.items() if pid == player_id]
        if len(entities) != 1:
            return None
        peid = entities[0]
        hero = adapter._entity_tags.get(peid, {}).get(T.HERO_ENTITY)
        if hero:
            cls = _hero_class(adapter, hero, player_id)
            if cls:
                self._observed_play_classes[peid] = cls
                return cls
        return None

    def public_class(self, adapter: StreamingStateAdapter, player_id: int) -> str | None:
        """Read a player's currently public active hero class in Zone.PLAY without guessing."""
        cls = self.observe_hero(adapter, player_id)
        if cls:
            return cls
        entities = [eid for eid, pid in adapter._player_entities.items() if pid == player_id]
        if len(entities) != 1:
            return None
        peid = entities[0]
        if peid in self._observed_play_classes:
            return self._observed_play_classes[peid]
        if self._classes:
            return self._classes.get(peid)
        return None

    def mulligan(self, adapter: StreamingStateAdapter) -> None:
        # Freeze before local perspective is necessarily known. Hero swaps,
        # transformations and deaths after the offer must not rewrite history.
        if self._classes is not None:
            return
        self._classes = {}
        players = adapter._player_entities
        if (len(players) != 2 or self._closed or adapter._zone_snapshot_ready
                or all(adapter._entity_tags.get(eid, {}).get(T.MULLIGAN_STATE) == Mulligan.DONE
                       for eid in players)):
            return
        self._early_offer = not self._turn_one
        heroes = {eid: adapter._entity_tags.get(eid, {}).get(T.HERO_ENTITY) for eid in players}
        for eid, hero in heroes.items():
            if hero and list(heroes.values()).count(hero) == 1:
                self._classes[eid] = _hero_class(adapter, hero, players[eid])

    def result(self, adapter: StreamingStateAdapter) -> OpeningMatchup | None:
        players = adapter._player_entities
        if (adapter._hslog_parser is None or not adapter.state.game_over or adapter.parse_error
                or adapter.awaiting_player or len(players) != 2 or len(set(players.values())) != 2
                or adapter._my_player_id not in players.values()):
            return None
        me = next(eid for eid, pid in players.items() if pid == adapter._my_player_id)
        other = next(eid for eid in players if eid != me)
        first = None
        if not self._conflict and len(self._first) == 1 and self._first <= players.keys():
            first = me in self._first
        # An early offer needs both a real first turn and the adapter's
        # validated local SendChoices. A later action alone cannot confirm it.
        classes = self._classes or {}
        if not self._turn_one or (self._early_offer and not adapter._mulligan_bound):
            classes = {}
        return OpeningMatchup(classes.get(me), classes.get(other), first)
