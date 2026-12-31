"""Public, local-catalog named secret candidates and traceable probe elimination.

Never inspects a hidden secret entity's card ID or private tags. All candidate
lists derive strictly from the local card catalog, public opponent hero class,
public format/set scope, public creator uncertainty, and clean public probes.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

SECRET_CLASSES = frozenset({"MAGE", "HUNTER", "PALADIN", "ROGUE"})
EXCLUDED_SETS = frozenset({
    "VANILLA", "CORE_HIDDEN", "BATTLEGROUNDS", "LETTUCE", "TB", "HERO_SKINS",
    "MISSIONS", "CREDITS", "TUTORIAL", "EVENT", "TAVERNS_OF_TIME",
})

# Standard rotation sets in Hearthstone (2025-2026+ cycles, plus CORE).
# When a format is "standard", only sets intersecting the local catalog's known
# Standard pool are shown; if none match (e.g. custom/minimal test catalog),
# fall back transparently to class_all so the UI never hides valid candidates.
STANDARD_SETS = frozenset({
    "CORE",
    "EMERALD_DREAM",
    "THE_LOST_CITY",
    "TIME_TRAVEL",
    "CATACLYSM",
    "ESCAPEFROM_VIOLET_HOLD",
    "BE",
})

# Creators known to generate secrets from outside the opponent's hero class or from past sets.
OFF_CLASS_SECRET_CREATORS = frozenset({
    "MAW_018", "CORE_MAW_018",  # Perjury
    "BT_188",                   # Shadowjeweler Hanar
    "REV_945",                  # Sketchy Stranger
    "ULD_003",                  # Zephrys the Great
    "TOY_520",                  # Observer of Mysteries (random secrets from any class)
    "WON_040",                  # Disco at the End of Time (5 secrets from the past)
})

# Creators that always cast a specific class's secret regardless of the player's hero class.
FIXED_CLASS_SECRET_CREATORS: dict[str, str] = {
    "JAIL_321": "MAGE",         # 机灵的即兴舞者 (casts 2 Mage secrets)
    "WW_432": "MAGE",           # 神圣遗物学会研究员 (casts 2 Mage secrets)
    "DAL_141": "PALADIN",       # 孤注一掷 (casts a Paladin secret)
}

# Trigger rule keys:
# - play_spell: unconditional on opponent casting a spell
# - play_spell_space: opponent casting a spell with opponent board < 7
# - play_spell_enemy_minion: opponent casting a spell while we control a minion
# - play_minion: unconditional on opponent playing a minion
# - play_minion_space: opponent playing a minion with opponent board < 7
# - attack_hero_any: any enemy (hero or minion) attacking opponent hero
# - attack_hero_redirect: enemy attacking hero when another valid character exists (Misdirection)
# - attack_hero_minion: enemy minion attacking opponent hero
# - attack_hero_minion_space: enemy minion attacking opponent hero with opp board < 7
# - attack_hero_space: enemy attacking opponent hero with opponent board < 7
# - attack_minion: any enemy attacking opponent minion
# - attack_minion_space: enemy attacking opponent minion with opponent board < 7
# - attack_any_minion: enemy minion attacking anything (hero or minion)
# - attack_any_space: any enemy attacking anything with opponent board < 7
# - hero_power: opponent using Hero Power
# - third_card: opponent playing exact 3rd card in a turn
# - third_card_space: opponent playing exact 3rd card in a turn with opp board < 7
# - other: conditional/death/damage/turn-start/draw triggers (never falsely eliminated)
_CANONICAL_TRIGGERS: dict[str, str] = {
    # Mage
    "EX1_287": "play_spell",               # Counterspell
    "UNG_024": "play_spell",               # Mana Bind
    "BT_003": "play_spell_space",          # Netherwind Portal
    "LOOT_101": "play_minion",             # Explosive Runes
    "MAW_006": "play_minion",              # Objection!
    "CFM_620": "play_minion",              # Potion of Polymorph
    "ICC_082": "play_minion",              # Frozen Clone
    "EX1_294": "play_minion_space",        # Mirror Entity
    "EX1_289": "attack_hero_any",          # Ice Barrier
    "ULD_239": "attack_hero_minion",       # Flame Ward
    "EX1_594": "attack_hero_minion",       # Vaporize
    "REV_516": "attack_hero_minion_space", # Vengeful Visage
    "BAR_812": "attack_minion_space",      # Oasis Ally
    "TRL_400": "attack_minion_space",      # Splitting Image
    "JAIL_315": "attack_any_minion",       # Arcane Misdirection / 秘法误导
    "EX1_295": "other",                    # Ice Block
    "tt_010": "other",                     # Spellbender (targeted minion only)
    "FP1_018": "other",                    # Duplicate
    "AT_002": "other",                     # Effigy
    "DMF_107": "other",                    # Rigged Faire Game
    "END_024": "other",                    # Endless Flame (turn end)
    "DEEP_000": "other",                   # Summoning Ward (start of turn)
    "WW_422": "other",                     # Azerite Vein (topdecked play)
    # Hunter
    "AV_226": "play_spell",                # Ice Trap
    "KAR_004": "play_spell_space",         # Cat Trick
    "ULD_152": "play_spell_enemy_minion",  # Pressure Plate
    "EX1_609": "play_minion",              # Snipe
    "WON_018": "play_minion",              # Snipe (Caverns of Time reprint)
    "CFM_026": "other",                    # Hidden Cache (requires minion in opp hand)
    "EX1_610": "attack_hero_any",          # Explosive Trap
    "LOOT_079": "attack_hero_space",       # Wandering Monster
    "EX1_533": "attack_hero_redirect",     # Misdirection
    "EX1_611": "attack_any_minion",        # Freezing Trap
    "EX1_554": "attack_minion_space",      # Snake Trap
    "ICC_200": "attack_minion_space",      # Venomstrike Trap
    "BT_203": "attack_minion_space",       # Pack Tactics
    "LOE_021": "hero_power",               # Dart Trap
    "GIL_577": "third_card_space",         # Rat Trap
    "MAW_010": "third_card",               # Motion Denied
    "JAM_003": "other",                    # Hidden Meaning (turn end with 0 mana)
    "DMF_123": "other",                    # Open the Cages
    "NX2_013": "play_minion_space",        # Zombees!
    "TTN_504": "attack_minion",            # Bait and Switch
    "MIS_105": "other",                    # Bargain Bin
    "TIME_620": "other",                   # Lost in Time / 失时往生
    # Paladin
    "DMF_236": "play_spell",               # Oh My Yogg!
    "DAL_570": "other",                    # Never Surrender! (requires opp minion)
    "EX1_379": "play_minion",              # Repentance
    "LOE_027": "other",                    # Sacred Trial (requires >=3 minions)
    "EX1_130": "attack_any_space",         # Noble Sacrifice
    "WC_033": "attack_any_minion",         # Judgment of Justice
    "BOT_908": "attack_minion",            # Autodefense Matrix
    "GIL_903": "third_card",               # Hidden Wisdom
    "BAR_550": "third_card_space",         # Galloping Savior
    "EX1_132": "other",                    # Eye for an Eye
    "EX1_136": "other",                    # Redemption
    "FP1_020": "other",                    # Avenge
    "AT_073": "other",                     # Competitive Spirit
    "CFM_800": "other",                    # Getaway Kodo
    "CS3_016": "other",                    # Reckoning
    # Rogue
    "BT_709": "play_spell",                # Dirty Tricks
    "REV_827": "play_spell_space",         # Sticky Situation
    "BT_707": "play_minion_space",         # Ambush
    "REV_828": "play_minion_space",        # Kidnap
    "BT_042": "attack_minion",             # Bamboozle
    "DMF_513": "attack_hero_minion_space", # Shadow Clone
    "LOOT_210": "other",                   # Sudden Betrayal (needs adjacent minion)
    "LOOT_214": "other",                   # Evasion
    "LOOT_204": "other",                   # Cheat Death
    "SCH_706": "other",                    # Plagiarize
    "MAW_018": "other",                    # Perjury
    "REV_825": "other",                    # Double Cross
    "YOP_017": "other",                    # Shenanigans
}

PROBE_LABELS: dict[str, str] = {
    "spell": "施法未触发",
    "minion": "下怪未触发",
    "attack_hero_minion": "随从攻脸未触发",
    "attack_hero_hero": "英雄攻脸未触发",
    "attack_minion": "攻击随从未触发",
    "hero_power": "英雄技能未触发",
    "third_card": "本回第3张牌未触发",
}

TRIGGER_FAMILY: dict[str, str] = {
    "play_spell": "spell",
    "play_spell_space": "spell",
    "play_spell_enemy_minion": "spell",
    "play_minion": "minion",
    "play_minion_space": "minion",
    "attack_hero_any": "attack",
    "attack_hero_redirect": "attack",
    "attack_hero_minion": "attack",
    "attack_hero_minion_space": "attack",
    "attack_hero_space": "attack",
    "attack_minion": "attack",
    "attack_minion_space": "attack",
    "attack_any_minion": "attack",
    "attack_any_space": "attack",
    "hero_power": "other",
    "third_card": "other",
    "third_card_space": "other",
    "other": "other",
}


@dataclass(frozen=True, slots=True)
class SecretCard:
    card_id: str
    name: str
    card_class: str
    card_set: str
    cost: int | None
    trigger: str


def _canonical_id(card_id: str) -> str:
    return card_id[5:] if card_id.startswith("CORE_") else card_id


def classify_secret_trigger(card_id: str, text: str = "") -> str:
    """Classify a secret's elimination trigger; default to 'other' when uncertain."""
    base = _canonical_id(card_id)
    if base in _CANONICAL_TRIGGERS:
        return _CANONICAL_TRIGGERS[base]
    clean = re.sub(r"<[^>]+>|\[x\]", "", text or "").strip()
    lower = clean.lower()
    if "三张牌" in clean or "three cards" in lower:
        return "third_card_space" if ("召唤" in clean or "summon" in lower) else "third_card"
    if "英雄技能" in clean or "hero power" in lower:
        return "hero_power"
    if ("施放一个法术" in clean or "casts a spell" in lower) and "目标" not in clean and "target" not in lower:
        if "召唤" in clean or "summon" in lower:
            return "play_spell_space"
        return "play_spell"
    if ("使用一张随从牌" in clean or "plays a minion" in lower) and "如果" not in clean and "if " not in lower:
        if "召唤" in clean or "summon" in lower:
            return "play_minion_space"
        return "play_minion"
    if "敌方随从攻击时" in clean or "enemy minion attacks" in lower:
        return "attack_any_minion"
    if "英雄受到攻击" in clean or "hero is attacked" in lower or "attacks your hero" in lower:
        if "随从攻击你的英雄" in clean or "minion attacks your hero" in lower:
            return "attack_hero_minion_space" if ("召唤" in clean or "summon" in lower) else "attack_hero_minion"
        return "attack_hero_space" if ("召唤" in clean or "summon" in lower) else "attack_hero_any"
    if "随从受到攻击" in clean or "minion is attacked" in lower or "attacks one of your minions" in lower:
        return "attack_minion_space" if ("召唤" in clean or "summon" in lower) else "attack_minion"
    return "other"


def trigger_eliminated_by(trigger: str, probe: dict[str, Any]) -> bool:
    """Return True only when a clean public probe proves this secret would have triggered."""
    action = probe.get("action")
    board_ok = probe.get("opp_board_space", True) is True
    has_own_minion = probe.get("own_has_minion", False) is True
    if action == "spell":
        if trigger == "play_spell":
            return True
        if trigger == "play_spell_space":
            return board_ok
        if trigger == "play_spell_enemy_minion":
            return has_own_minion
    elif action == "minion":
        if trigger == "play_minion":
            return True
        if trigger == "play_minion_space":
            return board_ok
    elif action == "attack_hero_minion":
        if trigger in ("attack_hero_any", "attack_hero_redirect", "attack_hero_minion", "attack_any_minion"):
            return True
        if trigger in ("attack_hero_space", "attack_hero_minion_space", "attack_any_space"):
            return board_ok
    elif action == "attack_hero_hero":
        if trigger == "attack_hero_any":
            return True
        if trigger == "attack_hero_redirect":
            return probe.get("any_minion_on_board", False) is True
        if trigger in ("attack_hero_space", "attack_any_space"):
            return board_ok
    elif action == "attack_minion":
        if trigger == "attack_minion":
            return True
        if trigger in ("attack_minion_space", "attack_any_space"):
            return board_ok
        if trigger == "attack_any_minion" and probe.get("attacker_is_minion", True):
            return True
    elif action == "hero_power":
        return trigger == "hero_power"
    elif action == "third_card":
        if trigger == "third_card":
            return True
        if trigger == "third_card_space":
            return board_ok
    return False


def load_secret_catalog(store) -> list[SecretCard]:
    """Load collectible constructed secrets from the local SQLite catalog."""
    rows = store.connection.execute(
        "SELECT card_id, name, card_class, card_set, cost, text "
        "FROM cards WHERE collectible = 1 AND card_type = 'SPELL' AND mechanics LIKE '%SECRET%'"
    ).fetchall()
    cards: list[SecretCard] = []
    for row in rows:
        card_set = (row["card_set"] or "").upper()
        card_class = (row["card_class"] or "").upper()
        if card_set in EXCLUDED_SETS or card_class not in SECRET_CLASSES:
            continue
        cards.append(SecretCard(
            card_id=row["card_id"],
            name=row["name"] or row["card_id"],
            card_class=card_class,
            card_set=card_set,
            cost=row["cost"],
            trigger=classify_secret_trigger(row["card_id"], row["text"] or ""),
        ))
    return cards


def resolve_secret_slot(
    catalog: list[SecretCard],
    *,
    opponent_class: str | None,
    format_type: str = "unknown",
    creator_card_id: str | None = None,
    probes: list[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Compute named candidates and traceable eliminations without hidden info."""
    if not catalog:
        return {"pool_scope": "no_catalog", "secret_class": opponent_class, "named_candidates": [], "eliminated_cards": []}
    if creator_card_id and _canonical_id(creator_card_id) in {_canonical_id(c) for c in OFF_CLASS_SECRET_CREATORS}:
        return {"pool_scope": "unknown_pool", "secret_class": None, "named_candidates": [], "eliminated_cards": []}
    target_class = opponent_class
    if creator_card_id:
        fixed = FIXED_CLASS_SECRET_CREATORS.get(_canonical_id(creator_card_id))
        if fixed:
            target_class = fixed
    if target_class not in SECRET_CLASSES:
        return {"pool_scope": "unknown_pool", "secret_class": target_class, "named_candidates": [], "eliminated_cards": []}

    class_cards = [c for c in catalog if c.card_class == target_class]
    if format_type == "standard":
        catalog_has_standard = any(c.card_set in STANDARD_SETS for c in catalog)
        pool = [c for c in class_cards if c.card_set in STANDARD_SETS]
        if pool:
            scope = "class_format"
        elif catalog_has_standard:
            # In a real Standard catalog where this class has 0 Standard secrets
            # (e.g. Paladin / Rogue in 2026 Standard), do not fall back to Wild secrets.
            return {"pool_scope": "unknown_pool", "secret_class": target_class, "named_candidates": [], "eliminated_cards": []}
        else:
            scope = "class_all"
            pool = class_cards
    elif format_type == "wild":
        pool = class_cards
        scope = "class_format"
    else:
        pool = class_cards
        scope = "class_all"

    # Deduplicate CORE and Caverns of Time (WONDERS) reprints vs original printings.
    dedup: dict[str, SecretCard] = {}
    for card in pool:
        key = _canonical_id(card.card_id)
        existing = dedup.get(key)
        if existing is None:
            dedup[key] = card
        elif format_type == "standard" and card.card_set == "CORE":
            dedup[key] = card
        elif format_type != "standard" and existing.card_set == "CORE" and card.card_set != "CORE":
            dedup[key] = card

    # Collapse same-class same-name reprints (e.g. WON_018 vs EX1_609 Snipe), preferring non-WONDERS originals.
    by_name: dict[tuple[str, str], SecretCard] = {}
    for card in dedup.values():
        nkey = (card.card_class, card.name.strip().casefold())
        existing = by_name.get(nkey)
        if existing is None:
            by_name[nkey] = card
        elif existing.card_set == "WONDERS" and card.card_set != "WONDERS":
            by_name[nkey] = card
        elif format_type == "standard" and card.card_set == "CORE" and existing.card_set != "CORE":
            by_name[nkey] = card

    candidates = []
    eliminated = []
    for card in sorted(by_name.values(), key=lambda c: (c.cost if c.cost is not None else 99, c.name, c.card_id)):
        proof = None
        for probe in probes:
            if trigger_eliminated_by(card.trigger, probe):
                proof = probe
                break
        item = {
            "card_id": card.card_id,
            "trigger": TRIGGER_FAMILY.get(card.trigger, "other"),
        }
        if proof is not None:
            eliminated.append({
                **item,
                "turn": proof.get("turn"),
                "action": proof.get("action"),
                "reason": PROBE_LABELS.get(str(proof.get("action")), "试探未触发"),
            })
        else:
            candidates.append(item)

    return {
        "pool_scope": scope,
        "secret_class": target_class,
        "named_candidates": candidates,
        "eliminated_cards": eliminated,
    }
