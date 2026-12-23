"""Common hslog 1.x record and tag conventions for live and offline consumers."""

import re

from hearthstone.enums import GameTag as T
from hslog.exceptions import MissingPlayerData, ParsingError

LOG_RECORD = re.compile(r"^[DWE] [\d:.]+ (?P<stream>\w+)\.(?P<method>\w+)\(\) -\s*(?P<body>.*)$")
PARSE_ERRORS = (ParsingError, MissingPlayerData, LookupError, ValueError, TypeError,
                AttributeError, AssertionError, NotImplementedError)
KEYWORDS = {
    T.DIVINE_SHIELD: "Divine Shield", T.TAUNT: "Taunt", T.RUSH: "Rush", T.CHARGE: "Charge",
    T.WINDFURY: "Windfury", T.POISONOUS: "Poisonous", T.LIFESTEAL: "Lifesteal",
    T.SPELLPOWER: "Spell Damage", T.REBORN: "Reborn", T.STEALTH: "Stealth",
    T.BATTLECRY: "Battlecry", T.DEATHRATTLE: "Deathrattle",
}


def initial_tags(packet) -> dict:
    """hslog appends (GameTag, value) pairs in place as more lines arrive."""
    return dict(packet.tags)
