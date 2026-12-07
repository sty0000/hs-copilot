from __future__ import annotations

from collections import Counter
from typing import Any, Iterable

from .codec import Deck, DeckCodec


class DeckRecommendation:
    def __init__(self, deck: Deck, deckstring: str, substitutions: list[dict[str, Any]], score: float) -> None:
        self.deck = deck
        self.deckstring = deckstring
        self.substitutions = substitutions
        self.score = score


def build_deck(cards: list[dict], hero_id: int, *, target_size: int = 30, mode: str = "standard", collection: Iterable[int] = (), hero_class: str | None = None) -> DeckRecommendation:
    """按卡牌强度与费用曲线组牌，并在用户给出收藏时用可用平替补缺。"""
    allowed_classes = {"NEUTRAL"}
    if hero_class:
        allowed_classes.add(hero_class.upper())
    by_dbf: dict[int, dict] = {}
    for card in cards:
        dbf_id = card.get("dbf_id", card.get("dbfId"))
        card_type = str(card.get("card_type", card.get("type", ""))).upper()
        card_class = str(card.get("card_class", card.get("cardClass", "NEUTRAL"))).upper()
        if (dbf_id is not None and bool(card.get("collectible", True))
                and card_type not in {"HERO", "HERO_POWER"}
                and card_class in allowed_classes):
            by_dbf[int(dbf_id)] = card
    if not by_dbf:
        raise ValueError("没有可用的可收藏卡牌与 dbfId")
    owned_values = [int(card_id) for card_id in collection]
    owned = set(owned_values)
    use_collection = bool(owned_values)
    if use_collection and len(owned) < 15:
        raise ValueError("收藏内独立牌不足，无法构筑 30 张套牌")
    candidates = sorted(by_dbf.values(), key=_card_score, reverse=True)
    chosen: list[int] = []
    curve: dict[int, int] = {}
    substitutions: list[dict[str, Any]] = []
    for _ in range(target_size):
        options = [card for card in candidates if chosen.count(_dbf_id(card)) < (1 if _is_legendary(card) else 2)]
        if not options:
            break
        options.sort(key=lambda card: _curve_adjusted_score(card, curve), reverse=True)
        selected = options[0]
        dbf_id = _dbf_id(selected)
        if use_collection:
            use_count = chosen.count(dbf_id)
            owned_count = owned_values.count(dbf_id)
            if use_count >= owned_count:
                alternative = next((card for card in options if chosen.count(_dbf_id(card)) < owned_values.count(_dbf_id(card)) and _same_role(card, selected)), None)
                if alternative is None:
                    alternative = next((card for card in options if chosen.count(_dbf_id(card)) < owned_values.count(_dbf_id(card))), None)
                if alternative is None:
                    raise ValueError("收藏内卡牌数量不足，无法完成套牌")
                substitutions.append({"missing": dbf_id, "replacement": _dbf_id(alternative), "name": str(alternative.get("name", ""))})
                selected = alternative
                dbf_id = _dbf_id(selected)
        chosen.append(dbf_id)
        cost = int(selected.get("cost", 0) or 0)
        curve[cost] = curve.get(cost, 0) + 1
    if len(chosen) < target_size:
        raise ValueError(f"卡池不足，无法构筑 {target_size} 张套牌")
    deck = Deck(chosen, [int(hero_id)], mode)
    errors = DeckCodec.validate(chosen, deck.heroes)
    if errors:
        raise ValueError("；".join(errors))
    deckstring = DeckCodec.encode(chosen, deck.heroes, mode)
    return DeckRecommendation(deck, deckstring, substitutions, round(sum(_card_score(by_dbf[item]) for item in chosen) / len(chosen), 3))


def _dbf_id(card: dict) -> int:
    return int(card.get("dbf_id", card.get("dbfId")))


def _card_score(card: dict) -> float:
    cost = int(card.get("cost", 0) or 0)
    attack = int(card.get("attack", 0) or 0)
    health = int(card.get("health", 0) or 0)
    text = str(card.get("text", "")).lower()
    value = attack + health * 0.8 - cost * 0.15
    for token, weight in (("battlecry", 1.2), ("deathrattle", 0.9), ("draw", 1.0), ("deal", 0.6), ("taunt", 0.45), ("战吼", 1.2), ("亡语", 0.9), ("抽牌", 1.0), ("嘲讽", 0.45)):
        if token in text:
            value += weight
    return value + (0.1 if _is_legendary(card) else 0.0)


def _curve_adjusted_score(card: dict, curve: dict[int, int]) -> float:
    cost = int(card.get("cost", 0) or 0)
    if cost <= 2 and curve.get(cost, 0) < 6:
        return _card_score(card) + 2.0
    if cost in (3, 4) and curve.get(cost, 0) < 5:
        return _card_score(card) + 1.5
    if cost >= 7 and sum(curve.values()) > 15:
        return _card_score(card) - 2.0
    return _card_score(card)


def _is_legendary(card: dict) -> bool:
    return str(card.get("rarity", "")).upper() == "LEGENDARY"


def _same_role(left: dict, right: dict) -> bool:
    return abs(int(left.get("cost", 0) or 0) - int(right.get("cost", 0) or 0)) <= 1


def export_deck(deck: Deck) -> dict[str, object]:
    errors = DeckCodec.validate(deck.cards, deck.heroes)
    return {"deckstring": DeckCodec.encode(deck.cards, deck.heroes, deck.format) if not errors else "", "errors": errors, "valid": not errors}


def decode_deckstring(deckstring: str) -> Deck:
    return DeckCodec.decode(deckstring)
