from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass

from app.game import Card


@dataclass(slots=True)
class ArenaPick:
    name: str
    score: float
    reasons: list[str]
    card_id: str = ""


def score_arena_pick(
    cards: list[Card], picked: list[Card], phase: str = "early", *,
    scores: Mapping[str, float] | None = None,
) -> list[ArenaPick]:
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
        reasons = [f"费用 {card.cost}", "基础强度与曲线综合评分"]
        # Score by ID before sorting. Reprints and alternate versions can share a name.
        bonus = scores.get(card.card_id) if scores is not None else None
        if type(bonus) in (int, float) and math.isfinite(bonus):
            score += bonus
            reasons.append(f"知识库牌级分 {bonus:+.2f}")
        result.append(ArenaPick(card.name, round(score, 2), reasons, card.card_id))
    return sorted(result, key=lambda pick: pick.score, reverse=True)


def tiered_arena_picks(cards: list[Card], picked: list[Card], scores: dict[str, float], phase: str = "early") -> list[ArenaPick]:
    return score_arena_pick(cards, picked, phase, scores=scores)
