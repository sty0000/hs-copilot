from __future__ import annotations

from dataclasses import dataclass

from hearthstone import deckstrings
from hearthstone.enums import FormatType


@dataclass(slots=True)
class Deck:
    cards: list[int]
    heroes: list[int]
    format: str = "standard"


class DeckCodec:
    @staticmethod
    def encode(cards: list[int], heroes: list[int], fmt: str = "standard") -> str:
        # hearthstone.deckstrings 负责官方 varint 编码，不在本项目重复实现。
        format_type = FormatType.FT_STANDARD if fmt.lower() == "standard" else FormatType.FT_WILD
        return deckstrings.write_deckstring([(card_id, 1) for card_id in cards], heroes, format_type)

    @staticmethod
    def decode(value: str) -> Deck:
        cards, heroes, format_type, _ = deckstrings.parse_deckstring(value)
        flattened = [card_id for card_id, count in cards for _ in range(count)]
        return Deck(flattened, list(heroes), str(format_type))

    @staticmethod
    def validate(cards: list[int], heroes: list[int], allowed: set[int] | None = None) -> list[str]:
        errors: list[str] = []
        if len(cards) != 30: errors.append("套牌必须包含 30 张牌")
        if len(heroes) != 1: errors.append("必须且只能有一个职业英雄")
        if len(set(heroes)) != len(heroes): errors.append("英雄列表不能包含重复英雄")
        if len(set(cards)) + len(heroes) == 0: errors.append("套牌不能为空")
        if any(card <= 0 for card in cards): errors.append("卡牌 ID 必须为正整数")
        if any(cards.count(card) > 2 for card in set(cards)): errors.append("普通卡牌最多两张")
        if allowed is not None and any(card not in allowed for card in cards): errors.append("存在不在当前模式卡池中的卡牌")
        return errors
