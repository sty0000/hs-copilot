from __future__ import annotations

from dataclasses import dataclass

from app.game import Card


@dataclass(slots=True)
class ArenaPick:
    name: str
    score: float
    reasons: list[str]


def score_arena_pick(cards: list[Card], picked: list[Card], phase: str = "early") -> list[ArenaPick]:
    curve = [card.cost for card in picked]
    result = []
    for card in cards:
        score = card.attack + card.health * 0.35 + (1.5 if "direct_damage" in card.effects else 0)
        if phase == "early" and card.cost <= 4:
            score += 3.5
        if phase == "early" and card.cost >= 7:
            score -= 6.0
        if phase == "late" and card.cost >= 5:
            score += 1.0
        if card.cost >= 7 and sum(1 for cost in curve if cost <= 3) < 8:
            score -= 1.0
        result.append(ArenaPick(card.name, round(score, 2), [f"费用 {card.cost}", "基础强度与曲线综合评分"]))
    return sorted(result, key=lambda pick: pick.score, reverse=True)


def tiered_arena_picks(cards: list[Card], picked: list[Card], scores: dict[str, float], phase: str = "early") -> list[ArenaPick]:
    result = score_arena_pick(cards, picked, phase)
    by_name = {card.name: card for card in cards}
    for pick in result:
        card = by_name[pick.name]
        pick.score = round(pick.score + float(scores.get(card.card_id, 0.0)), 2)
        if card.card_id in scores:
            pick.reasons.append("离线版本牌级分数已叠加")
    return sorted(result, key=lambda pick: pick.score, reverse=True)
