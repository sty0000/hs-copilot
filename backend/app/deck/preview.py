"""Read-only constructed deckstring preview, independent of the active match."""
from __future__ import annotations

import base64
import hashlib
import json
from collections import Counter

from hearthstone import deckstrings
from hearthstone.enums import FormatType

from app.game.mechanics import AZALINA_DBF_ID


_FORMATS = {FormatType.FT_STANDARD: "standard", FormatType.FT_WILD: "wild"}


def _parse(code: str):
    if not isinstance(code, str) or not 0 < len(code) <= 1024:
        raise ValueError("请提供一个不超过 1024 字符的套牌码")
    try:
        raw = base64.b64decode(code, validate=True)
        if base64.b64encode(raw).decode("ascii") != code:
            raise ValueError
        # Keep counts compressed. The library parser may stop before trailing bytes.
        cards, heroes, fmt, sideboards = deckstrings.parse_deckstring(code)
    except (TypeError, ValueError, EOFError, OverflowError):
        raise ValueError("套牌码格式错误或内容不完整") from None
    if fmt not in _FORMATS:
        raise ValueError("仅支持标准和狂野套牌")
    if len(heroes) != 1 or not 0 < heroes[0] < 2**31:
        raise ValueError("套牌需要一名有效的英雄")

    main = Counter()
    for dbf, count in cards:
        main[dbf] += count
        if not 0 < dbf < 2**31 or count < 1 or main[dbf] > 2:
            raise ValueError("主牌编号或副本数无效，每种牌仅支持一至两张")
    total = sum(main.values())
    if total not in (30, 40) and not (total == 20 and AZALINA_DBF_ID in main):
        raise ValueError("主牌必须有 30 或 40 张（含裂魂者阿扎莉娜时为 20 张）")

    reserve = Counter()
    for dbf, count, owner in sideboards:
        reserve[owner, dbf] += count
        if owner not in main or not 0 < dbf < 2**31 or count < 1 or reserve[owner, dbf] > 2:
            raise ValueError("备牌编号、所属主牌或副本数无效")

    # Older deckstrings omit the final no-sideboard flag. Accept only that
    # specific difference from a complete round trip through hearthstone.deckstrings.
    encoded = deckstrings.write_deckstring(cards, heroes, fmt, sideboards)
    if code != encoded and (sideboards or raw + b"\0" != base64.b64decode(encoded)):
        raise ValueError("套牌码包含多余数据或编码不规范")
    return _FORMATS[fmt], heroes[0], main, reserve


def version_key(code: str) -> str:
    """Match equivalent encodings without persisting the deckstring or its name."""
    fmt, hero, main, reserve = _parse(code)
    parts = [fmt, hero, sorted(main.items()), sorted(reserve.items())]
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode("ascii")).hexdigest()


def preview_deck(code: str, store) -> dict:
    """Validate structure and resolve public faces without claiming format legality."""
    fmt, hero, main, reserve = _parse(code)
    matches = store.deck_id_matches(set(main) | {dbf for _, dbf in reserve})
    faces = store.get_card_labels([ids[0] for ids in matches.values() if len(ids) == 1])

    def row(dbf: int, count: int, owner: int | None = None) -> dict:
        ids = matches[dbf]
        face = faces.get(ids[0]) if len(ids) == 1 else None
        return {
            "dbf_id": dbf, "count": count, "owner_dbf_id": owner,
            "status": "ambiguous" if len(ids) > 1 else "mapped" if face else "missing",
            "name": (face.get("name") or None) if face else None,
            "cost": face.get("cost") if face else None,
        }

    cards = [row(dbf, count) for dbf, count in main.items()]
    counts = {"mapped": 0, "missing": 0, "ambiguous": 0}
    for card in cards:
        counts[card["status"]] += card["count"]
    return {
        "format": fmt, "hero_dbf_id": hero, "size": sum(main.values()), "cards": cards,
        "sideboard": [row(dbf, count, owner) for (owner, dbf), count in reserve.items()],
        **counts,
    }
