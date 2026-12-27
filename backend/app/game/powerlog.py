"""Common hslog 1.x record and tag conventions for live and offline consumers."""

import re

from hearthstone.enums import GameTag as T
from hslog import tokens
from hslog.exceptions import MissingPlayerData, ParsingError

LOG_RECORD = re.compile(r"^[DWE] [\d:.]+ (?P<stream>\w+)\.(?P<method>\w+)\(\) -\s*(?P<body>.*)$")
SPECTATOR_EXITS = (tokens.SPECTATOR_MODE_END_GAME, tokens.SPECTATOR_MODE_END_MODE)
PARSE_ERRORS = (ParsingError, MissingPlayerData, LookupError, ValueError, TypeError,
                AttributeError, AssertionError, NotImplementedError)
KEYWORDS = {
    T.DIVINE_SHIELD: "Divine Shield", T.TAUNT: "Taunt", T.RUSH: "Rush", T.CHARGE: "Charge",
    T.WINDFURY: "Windfury", T.POISONOUS: "Poisonous", T.LIFESTEAL: "Lifesteal",
    T.SPELLPOWER: "Spell Damage", T.REBORN: "Reborn", T.STEALTH: "Stealth",
    T.BATTLECRY: "Battlecry", T.DEATHRATTLE: "Deathrattle",
}


def spectator_marker(line: str) -> str | None:
    """None is ordinary input. Even malformed spectator markers must block projection."""
    if tokens.SPECTATOR_MODE_TOKEN not in line[:48]:
        return None
    prefix, _, body = line.partition(tokens.SPECTATOR_MODE_TOKEN)
    prefix = prefix.lstrip("\ufeff").strip()
    if prefix and not re.fullmatch(r"[DIEW]\s+[\d:.]+", prefix):
        return ""
    return body.strip()


def initial_tags(packet) -> dict:
    """hslog appends (GameTag, value) pairs in place as more lines arrive."""
    return dict(packet.tags)
