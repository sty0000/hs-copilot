"""Public hand/deck departures. A zone transition alone does not prove its cause."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

from hearthstone.enums import BlockType, GameTag as T, MetaDataType, Zone
from hslog import packets

if TYPE_CHECKING:
    from .engine import StreamingStateAdapter

_Scope = packets.Block | packets.SubSpell

# Direct, unconditional discard effects only. DISCARD_CARDS describes a card,
# not the outcome of a particular action. Never read it from a hidden entity.
_DISCARD_LIMITS = {
    "EX1_306": 1,  # Felstalker
    "EX1_308": 1,  # Soulfire
    "EX1_310": 2, "CORE_EX1_310": 2,  # Doomguard
    "NEW1_030": None,  # Deathwing (entire hand)
}


@dataclass(slots=True)
class _Move:
    block: _Scope
    entity: int
    turn: int | None
    side: str
    source: str
    card_id: str | None
    discard_source: str | None = None
    cause: str | None = None


class GraveyardHistory:
    def __init__(self) -> None:
        self.rows: list[dict] = []
        self._pending: dict[_Scope, list[_Move]] = {}
        self._burns: dict[_Scope, list[packets.MetaData]] = {}

    def info(self, block, node, body: str) -> None:
        if not isinstance(block, _Scope) or not node or node.meta != MetaDataType.BURNED_CARD:
            return
        # hslog appends to info in place but discards the printed index.
        index = len(node.info) - 1
        if not body.startswith(f"Info[{index}]"):
            markers = self._burns.get(block, [])
            if markers and markers[-1] is node:
                markers.pop()
        elif index == 0:
            self._burns.setdefault(block, []).append(node)

    def observe(self, adapter: StreamingStateAdapter, block, eid: int, shown: str | None = None) -> None:
        action = block
        while isinstance(action, packets.SubSpell):
            action = action.parent
        if (not isinstance(action, packets.Block) or action.type not in
                (BlockType.PLAY, BlockType.POWER, BlockType.TRIGGER, BlockType.DECK_ACTION)):
            return
        tags = adapter._entity_tags.get(eid, {})
        zone, controller = tags.get(T.ZONE), tags.get(T.CONTROLLER)
        if (zone not in (Zone.HAND, Zone.DECK) or adapter._my_player_id is None
                or controller not in adapter._player_entities.values() or adapter.state.game_over):
            return
        ancestor = action
        while isinstance(ancestor, _Scope):
            if isinstance(ancestor, packets.Block) and ancestor.type == BlockType.PLAY and ancestor.entity == eid:
                return  # A spell can resolve straight from hand to the graveyard.
            ancestor = ancestor.parent
        own = controller == adapter._my_player_id
        if own and zone == Zone.HAND and not shown:
            card = adapter._visible_cards.get(eid)
            if card is not None and any(c is card for c in adapter.state.hand):
                shown = card.card_id
        if not shown or shown.strip().upper() in {"", "?", "UNKNOWN", "UNKNOWN_CARD"}:
            shown = None
        if tags.get(T.SUPPRESS_MILL_ANIMATION):
            shown = None
        row = _Move(block, eid, adapter.counters.numbered_turn, "me" if own else "opponent",
                    Zone(zone).name, shown)
        play = adapter._hand_play
        if (zone == Zone.HAND and isinstance(block, packets.Block) and play and play.confirmed in _DISCARD_LIMITS
                and block.type == BlockType.POWER and block.parent is play.block
                and block.entity == play.block.entity and controller == play.controller
                and adapter._entity_cards.get(block.entity) == play.confirmed
                and adapter._entity_tags[block.entity].get(T.CONTROLLER) == controller
                and block.entity not in adapter._untyped_changes):
            row.discard_source = play.confirmed
        self._pending.setdefault(block, []).append(row)

    def suppress(self, eid: int) -> None:
        # A suppression flag can follow the zone tag in the same reveal.
        for rows in self._pending.values():
            for row in rows:
                if row.entity == eid:
                    row.card_id = None

    def boundary(self, previous, explicit_end: bool) -> None:
        # DEALING and OPTIONS may implicitly close several nested blocks.
        for block in self._pending.keys() | self._burns.keys():
            if not block.ended:
                continue
            rows = self._pending.pop(block, [])
            markers = self._burns.pop(block, [])
            if not rows or not explicit_end or block is not previous:
                continue
            burned = Counter(eid for marker in markers
                             if len(marker.info) == marker.count
                             and all(type(i) is int and i > 0 for i in marker.info)
                             and len(set(marker.info)) == marker.count
                             for eid in marker.info)
            direct = [row for row in rows if row.block is block]
            copies = Counter(row.entity for row in direct)
            discards = sum(row.discard_source is not None for row in direct)
            for row in direct:
                if row.source == "DECK" and copies[row.entity] == burned[row.entity] == 1:
                    row.cause = "burned"
                elif row.discard_source:
                    limit = _DISCARD_LIMITS[row.discard_source]
                    if limit is None or discards <= limit:
                        row.cause = "discard"
            if isinstance(block.parent, _Scope):
                self._pending.setdefault(block.parent, []).extend(rows)
            elif isinstance(block.parent, packets.PacketTree):
                self.rows.extend(dict(turn=r.turn, side=r.side, source=r.source, card_id=r.card_id,
                                      cause=r.cause) for r in rows)
