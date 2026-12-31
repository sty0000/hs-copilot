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

_ZONE_TAG = re.compile(rf"(?:^|\s)tag=(?:ZONE|CONTROLLER|{int(T.ZONE)}|{int(T.CONTROLLER)})(?:\s|$)")


def check_power_fields(body: str, *, strict: bool = False) -> None:
    """Reject truncated zone changes live, and damaged tag records in audits."""
    if not body or not body.startswith(("TAG_CHANGE", "HIDE_ENTITY", "tag=")):
        return
    opcode = body.split(maxsplit=1)[0]
    if opcode == "HIDE_ENTITY":
        pattern = tokens.HIDE_ENTITY_RE
    elif opcode == "TAG_CHANGE":
        pattern = tokens.TAG_CHANGE_RE
    elif body.startswith("tag="):
        pattern = tokens.TAG_VALUE_RE
    else:
        return
    # hslog uses the first match and may silently ignore a broken packet.
    # fullmatch can backtrack and swallow extra tags into the entity name.
    match = pattern.match(body)
    if (not match or match.end() != len(body) or body.count(" tag=") > 1) and (
            strict or opcode == "HIDE_ENTITY" or _ZONE_TAG.search(body)):
        raise ValueError("incomplete tag record")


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
