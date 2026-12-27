"""Minimal, public opening evidence for local match history."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from hearthstone.enums import CardClass, CardType, GameTag as T, Zone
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
        self._first: set[int] = set()
        self._conflict = False

    def first_player(self, entity: int, value: int) -> None:
        if value == 1:
            self._first.add(entity)
        elif value != 0 or entity in self._first:
            self._conflict = True

    def mulligan(self, adapter: StreamingStateAdapter) -> None:
        # Freeze before local perspective is necessarily known. Hero swaps,
        # transformations and deaths after the offer must not rewrite history.
        if self._classes is not None:
            return
        self._classes = {}
        players = adapter._player_entities
        if len(players) != 2 or adapter._entity_tags.get(adapter._game_entity, {}).get(T.TURN) != 1:
            return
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
        classes = self._classes or {}
        return OpeningMatchup(classes.get(me), classes.get(other), first)
