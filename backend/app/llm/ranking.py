from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from app.game import Route
from app.game.risk_eval import RiskEvaluation


@dataclass(frozen=True, slots=True)
class RiskAnchors:
    """Solver-anchored route risk fields used only to rank verified routes."""

    j_risk: float
    cvar: float
    mean_value: float
    die_next_turn_probability: float
    lethal_probability: float
    has_uncompiled_tier3_cards: bool


class RiskEvaluator(Protocol):
    def __call__(self, route: Route, *, has_uncompiled_tier3_cards: bool) -> RiskAnchors: ...


def anchors_from_risk_evaluation(
    route: Route,
    evaluation: RiskEvaluation,
    *,
    has_uncompiled_tier3_cards: bool = False,
) -> RiskAnchors:
    """Attach an exact RiskEvaluation to an engine-verified route."""
    return RiskAnchors(
        j_risk=float(evaluation.j_risk),
        cvar=float(evaluation.cvar),
        mean_value=float(evaluation.value),
        die_next_turn_probability=float(route.die_next_turn_probability),
        lethal_probability=float(route.lethal_probability),
        has_uncompiled_tier3_cards=has_uncompiled_tier3_cards,
    )


def default_risk_evaluator(
    route: Route,
    *,
    has_uncompiled_tier3_cards: bool,
) -> RiskAnchors:
    """Return an explicit score proxy when weighted successor scenarios are absent.

    ``cvar = mean_value = j_risk = route.score`` is a deterministic fallback,
    not a true CVaR estimate. Callers with weighted successor scenarios should use
    :func:`anchors_from_risk_evaluation` instead.
    """
    score = float(route.score)
    return RiskAnchors(
        j_risk=score,
        cvar=score,
        mean_value=score,
        die_next_turn_probability=float(route.die_next_turn_probability),
        lethal_probability=float(route.lethal_probability),
        has_uncompiled_tier3_cards=has_uncompiled_tier3_cards,
    )


def anchors_to_dict(anchors: RiskAnchors) -> dict[str, float | bool]:
    return {
        "j_risk": anchors.j_risk,
        "cvar": anchors.cvar,
        "mean_value": anchors.mean_value,
        "die_next_turn_probability": anchors.die_next_turn_probability,
        "lethal_probability": anchors.lethal_probability,
        "has_uncompiled_tier3_cards": anchors.has_uncompiled_tier3_cards,
    }
