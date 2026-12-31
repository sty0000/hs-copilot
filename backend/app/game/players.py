"""Per-game player references for the live hslog parser."""
from __future__ import annotations

import re

from hearthstone.enums import ChoiceType, GameTag as T, Zone
from hslog import packets, tokens
from hslog.player import PlayerManager, PlayerReference


_METADATA = re.compile(r"PlayerID=(\d+),\s*PlayerName=(.*)")
_DESCRIPTOR_ID = re.compile(r"(?:^|\s)id=(\d+)(?=\s|$)")
_DESCRIPTOR_PLAYER = re.compile(r"(?:^|\s)player=(\d+)(?=\s|$)")
_SLOT_FIELDS = re.compile(r"(?:^|\s)(id|player|zone)=(\S*)")


_SELF_PLACEHOLDERS = frozenset({
    "你", "you", "あなた", "당신", "вы", "vous", "du", "tú", "você", "tu", "ty",
})


class LivePlayers(PlayerManager):
    """Keep hslog's numeric registry, without its two-player name guesses."""

    def __init__(self, players: dict[int, int]):
        super().__init__()
        self.players = players
        self.names: dict[int, set[str]] = {}
        self.offers: dict[int, tuple[int, set[str]] | None] = {}
        self.pending: packets.Choices | None = None
        self.finals: set[tuple[str, int]] = set()
        # Some older logs put an unresolved INPUT immediately before the
        # named offer that can identify it. Never replay arbitrary name tags.
        self.next_input: str | None = None
        self.input_offers: set[int] | None = set()

    @staticmethod
    def _remember(names: set[str], name: str) -> None:
        name = name.strip().casefold()
        # Localized bare self-placeholders (e.g. zhCN "你" or enUS "You" on reconnect)
        # carry no BattleTag discriminator and must not poison a later verified BattleTag.
        if "#" not in name and name in _SELF_PLACEHOLDERS:
            return
        if name.partition("#")[0] not in ("", tokens.UNKNOWN_HUMAN_PLAYER.casefold(), "unknown", "player"):
            names.add(name)

    def action_claim(self, player_id: int, name: str) -> None:
        """Bind a full BattleTag proven by a root PLAY/ATTACK actor-owned tag."""
        raw = name.strip()
        if "#" not in raw or player_id not in self.players.values():
            return
        self._remember(self.names.setdefault(player_id, set()), raw)

    def metadata(self, body: str) -> bool:
        match = _METADATA.fullmatch(body.strip())
        if not match:
            return False
        self._remember(self.names.setdefault(int(match[1]), set()), match[2])
        return True

    def resolve(self, name: str) -> int | None:
        # The short form is only useful if it identifies one unambiguous player.
        name = name.strip().casefold()
        claims = {pid: names.copy() for pid, names in self.names.items()}
        for offer in self.offers.values():
            if offer:
                claims.setdefault(offer[0], set()).update(offer[1])
        matches = [pid for pid, names in claims.items()
                   if any(n == name or n.partition("#")[0] == name for n in names)]
        if len(matches) != 1:
            return None
        names = claims[matches[0]]
        if len({n.partition("#")[0] for n in names}) != 1 or sum("#" in n for n in names) > 1:
            return None
        entities = [eid for eid, pid in self.players.items() if pid == matches[0]]
        return entities[0] if len(entities) == 1 else None

    def create_or_update_player(self, name=None, entity_id=None, player_id=None, is_ai=False):
        if name is None:
            return super().create_or_update_player(None, entity_id, player_id, is_ai)
        # A lone player_id can come from hslog inspecting a *single* offered
        # card or the last card played. Neither proves the whole mapping.
        if entity_id in self.players and player_id in (None, self.players[entity_id]):
            # Explicit ENTITY_ID tags also occur in older Power.logs.
            self._remember(self.names.setdefault(self.players[entity_id], set()), name)
        eid = self.resolve(name)
        return PlayerReference(entity_id=eid, player_id=self.players.get(eid), name=name)

    def begin_offer(self, offer: packets.Choices, previous_input: str | None = None) -> None:
        if offer.id in self.offers or offer.type == ChoiceType.MULLIGAN:
            self.pending = offer if offer.id not in self.offers else None
            self.offers[offer.id] = None
            if (self.input_offers is not None and previous_input and self.pending
                    and isinstance(offer.entity, PlayerReference)
                    and offer.entity.name == previous_input):
                self.input_offers.add(offer.id)

    @staticmethod
    def valid_slot(body: str, choices: list, tags: dict[int, dict], arrivals: dict[int, str]) -> bool:
        # hslog keeps the card but discards the slot number and descriptor.
        match = tokens.ENTITIES_CHOSEN_ENTITIES_RE.fullmatch(body)
        if not match or not choices or match[1] != str(len(choices) - 1):
            return False
        eid = choices[-1]
        if not isinstance(eid, int) or eid in choices[:-1]:
            return False
        if match[2] == str(eid):
            return True
        if not (match[2].startswith("[") and match[2].endswith("]")):
            return False
        fields = _SLOT_FIELDS.findall(match[2][1:-1])
        values = dict(fields)
        if len(values) != len(fields) or values.get("id") != str(eid):
            return False
        if "player" in values and values["player"] != str(tags.get(eid, {}).get(T.CONTROLLER)):
            return False
        # Older offers can describe the previous zone. Only allow DECK
        # after an observed draw. finish_offer still requires current HAND.
        zone = values.get("zone", "HAND")
        return zone == "HAND" or (zone == "DECK" and arrivals.get(eid) == "deck")

    def finish_offer(self, tags: dict[int, dict]) -> None:
        offer, self.pending = self.pending, None
        # Name evidence alone cannot establish the local perspective.
        if (offer is None or offer.min != 0 or offer.max not in (3, 4, 5) or len(offer.choices) != offer.max
                or not all(isinstance(e, int) for e in offer.choices)
                or len(set(offer.choices)) != offer.max):
            return
        cards = [tags.get(e, {}) for e in offer.choices]
        owners = {card.get(T.CONTROLLER) for card in cards}
        if len(owners) != 1 or any(card.get(T.ZONE) != Zone.HAND for card in cards):
            return
        pid = owners.pop()
        if pid not in self.players.values():
            return
        names: set[str] = set()
        if isinstance(offer.entity, PlayerReference):
            self._remember(names, offer.entity.name or "")
        elif self.players.get(offer.entity) != pid:
            return
        self.offers[offer.id] = pid, names

    def receipt(self, chosen: packets.ChosenEntities) -> None:
        offer = self.offers.get(chosen.id)
        if not offer:
            self.input_offers = None
        elif isinstance(chosen.entity, PlayerReference):
            self._remember(offer[1], chosen.entity.name or "")
        elif self.players.get(chosen.entity) != offer[0]:
            self.offers[chosen.id] = None

    def offer_player(self, offer: packets.Choices) -> int | None:
        # Revalidate *both* forms against every receipt and any metadata
        # that arrived between the original offer and SendChoices.
        confirmed = self.offers.get(offer.id)
        if not confirmed:
            return None
        pid, names = confirmed
        eid = offer.entity
        if isinstance(eid, PlayerReference):
            eid = self.resolve(eid.name or "")
        if self.players.get(eid) != pid or any(self.resolve(name) != eid for name in names):
            return None
        return eid

    def explicit(self, reference: str) -> int | None:
        if reference.isdecimal():
            eid = int(reference)
        elif reference.startswith("[") and reference.endswith("]"):
            descriptor = reference[1:-1]
            ids = _DESCRIPTOR_ID.findall(descriptor)
            owners = _DESCRIPTOR_PLAYER.findall(descriptor)
            if len(ids) != 1 or len(owners) > 1:
                return None
            eid = int(ids[0])
            if owners and int(owners[0]) != self.players.get(eid):
                return None
        else:
            return None
        return eid if eid in self.players else None
