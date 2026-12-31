"""Instance-level projection of public zone transitions. Never infer a deck order."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass


@dataclass(slots=True)
class CardInstance:
    entity_id: int
    card_id: str | None
    controller: str
    zone: str
    origin: str
    entered_turn: int
    visible: bool
    original_owner: str
    original_id: str | None = None
    source: str = "unknown"
    transformed: bool = False
    transferred: bool = False


class CardInstances:
    def __init__(self) -> None:
        self.cards: dict[int, CardInstance] = {}
        self._synthetic_id = 0
        self.ambiguous = False

    def event_id(self, raw_id, owner: str, card_id: str | None, source_zone: str | None,
                 origin: str | None = None) -> int:
        if raw_id is not None:
            eid = int(raw_id)
            if eid <= 0:
                raise ValueError("entity_id must be positive")
            return eid
        # Compact replays may omit IDs. Match at most one copy in the source zone.
        if source_zone:
            candidates = [item for item in self.cards.values()
                          if item.controller == owner and item.zone == source_zone
                          and (origin is None or item.origin == origin)]
            # A hidden draw occupies a slot even though it has no matchable ID.
            named = [item for item in candidates if item.card_id and item.card_id == card_id]
            matches = named or [item for item in candidates if item.card_id is None]
            if matches:
                if owner == "me" and (not named or len({item.origin for item in matches}) > 1):
                    self.ambiguous = True
                # Prefer a synthetic slot so a later explicit ID still resolves.
                return min(matches, key=lambda item: item.entity_id > 0).entity_id
        self._synthetic_id -= 1
        return self._synthetic_id

    def move(self, eid: int, card_id: str | None, owner: str, zone: str, turn: int,
             *, origin: str = "deck", transformed: bool = False,
             allow_origin_upgrade: bool = True) -> CardInstance:
        item = self.cards.get(eid)
        visible = owner == "me" or (owner == "opponent" and zone in {"PLAY", "GRAVEYARD"})
        known = card_id if visible and card_id and card_id.upper() not in {"?", "UNKNOWN", "UNKNOWN_CARD"} else None
        if item is None:
            item = self.cards[eid] = CardInstance(eid, known, owner, zone, origin, turn, bool(known), owner,
                                                  source=origin)
        elif (item.zone, item.controller) != (zone, owner):
            item.transferred |= item.controller != owner
            item.source = {"PLAY": "returned", "DECK": "deck"}.get(item.zone, item.origin)
            item.entered_turn = turn
            item.zone, item.controller = zone, owner
        # CREATOR may arrive after ZONE in the same FULL_ENTITY packet or on a hand
        # entity, but must not reclassify an opening starting-deck card on a later draw.
        if origin == "generated" and item.origin != "generated" and allow_origin_upgrade:
            item.origin = item.source = "generated"
        if not visible or (transformed and not known):
            item.card_id = None
        elif known:
            item.card_id = known
        item.visible = bool(item.card_id)
        item.transformed |= transformed
        if item.original_owner == "me" and item.original_id is None and not item.transformed:
            item.original_id = item.card_id
        return item

    @property
    def unknown_original(self) -> bool:
        # Even while still in DECK, the replacement may be a second copy
        # of a different starting card. No per-name subtraction is justified.
        return any(c.transformed and not c.original_id and c.original_owner == "me" and c.origin == "deck"
                   for c in self.cards.values())

    @property
    def unknown_transfer(self) -> bool:
        # Equal numbers exchanged can leave the total unchanged even when
        # neither the outgoing original nor the incoming copy is identified.
        for card in self.cards.values():
            if not card.transferred:
                continue
            original = card.original_owner == "me" and card.origin == "deck"
            in_deck = card.controller == "me" and card.zone == "DECK"
            if card.controller == "unknown" and card.zone == "DECK":
                return True
            if original and not in_deck and not card.original_id:
                return True
            if in_deck and not card.card_id and (not original or card.transformed):
                return True
        return False

    def unassigned(self, zone: str) -> bool:
        return any(c.controller == "unknown" and c.zone == zone for c in self.cards.values())

    def deck_delta(self, owner: str) -> int:
        # Each original copy occupies a slot in the starting list. Each copy in
        # DECK occupies a slot now. Repeated tags and hand -> play cost nothing.
        return sum(int(c.controller == owner and c.zone == "DECK")
                   - int(c.original_owner == owner and c.origin == "deck")
                   for c in self.cards.values())

    def remaining_detailed(self, initial: list[str]) -> tuple[Counter[str], list[int], bool]:
        """Compute exact remaining known deck counts while isolating hidden generated additions.

        When a generated card (e.g. Deathwing's 5 random Legendary Dragons or Azalina's
        20 enemy-deck copies) is created into our own DECK without a public CardID,
        the original starting deck counts remain mathematically exact as long as no
        original card has an unknown identity or unresolved control transfer.
        """
        if self.unknown_original or self.unknown_transfer:
            return Counter(), [], False
        counts = Counter(initial)
        reliable = not self.ambiguous and bool(initial) and all(
            cid and cid.upper() not in {"UNKNOWN", "?", "UNKNOWN_CARD"} for cid in initial
        )
        known_originals = Counter(
            c.original_id for c in self.cards.values()
            if c.original_owner == "me" and c.origin == "deck" and c.original_id
        )
        reliable &= known_originals <= counts
        additions: Counter[str] = Counter()
        unknown_generated: list[int] = []
        for item in self.cards.values():
            original = item.original_owner == "me" and item.origin == "deck"
            in_deck = item.controller == "me" and item.zone == "DECK"
            # Control can return (or Rewind can hide an original back into deck)
            # without a fresh reveal. An unchanged original is still in the list.
            if original and in_deck and (item.original_id == item.card_id or (
                    not item.transformed and not item.card_id)):
                continue
            if original:
                if item.original_id:
                    counts[item.original_id] -= 1
                else:
                    reliable = False
            if in_deck:
                if item.card_id:
                    additions[item.card_id] += 1
                elif not original and not item.transferred and item.original_owner == "me" and item.origin == "generated":
                    unknown_generated.append(item.entity_id)
                else:
                    reliable = False
        reliable &= all(n >= 0 for n in counts.values())
        return counts + additions, unknown_generated, reliable

    def remaining(self, initial: list[str]) -> tuple[Counter[str], bool]:
        counts, unknown_generated, reliable = self.remaining_detailed(initial)
        return counts, reliable and not unknown_generated
