from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import math
from typing import Any


class CardCoverage(str, Enum):
    """How completely the symbolic card model covers a candidate line."""

    EXACT = "exact"
    PARTIAL_PROXY = "partial_proxy"
    OPAQUE = "opaque"


@dataclass(frozen=True, slots=True)
class CandidateLine:
    """A solver-produced line exposed to a neural reranker.

    The line is deliberately independent of the game engine's mutable ``Route``
    object.  Action descriptions are the stable boundary presented to a model;
    solver anchors remain typed numeric fields so a reranker cannot replace them.
    """

    line_id: int
    label: str
    actions: tuple[str, ...]
    j_risk: float
    cvar: float
    mean_value: float
    die_next_turn_probability: float
    lethal_probability: float
    card_coverage: CardCoverage = CardCoverage.EXACT

    def __post_init__(self) -> None:
        if isinstance(self.line_id, bool) or not isinstance(self.line_id, int) or self.line_id < 0:
            raise ValueError("line_id must be a non-negative integer")
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError("label must be a non-empty string")
        actions = tuple(self.actions)
        if any(not isinstance(action, str) for action in actions):
            raise TypeError("actions must contain only strings")
        object.__setattr__(self, "actions", actions)
        for name in ("j_risk", "cvar", "mean_value", "die_next_turn_probability", "lethal_probability"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise ValueError(f"{name} must be a finite number")
        for name in ("die_next_turn_probability", "lethal_probability"):
            value = float(getattr(self, name))
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"{name} must be between 0 and 1")
        if not isinstance(self.card_coverage, CardCoverage):
            try:
                object.__setattr__(self, "card_coverage", CardCoverage(self.card_coverage))
            except ValueError as exc:
                raise ValueError("card_coverage must be a CardCoverage value") from exc

    @property
    def solver_score(self) -> float:
        """Backward-neutral scalar view for consumers that need one score."""
        return self.j_risk

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_id": self.line_id,
            "label": self.label,
            "actions": list(self.actions),
            "solver_anchors": {
                "j_risk": self.j_risk,
                "cvar": self.cvar,
                "mean_value": self.mean_value,
                "die_next_turn_probability": self.die_next_turn_probability,
                "lethal_probability": self.lethal_probability,
                "card_coverage": self.card_coverage.value,
            },
        }


@dataclass(frozen=True, slots=True)
class RerankDecision:
    """Typed result of selecting one candidate line."""

    chosen_line_id: int
    reason: str
    llm_used: bool = False
    fallback_reason: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.chosen_line_id, bool) or not isinstance(self.chosen_line_id, int) or self.chosen_line_id < 0:
            raise ValueError("chosen_line_id must be a non-negative integer")
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise ValueError("reason must be a non-empty string")
        if not isinstance(self.llm_used, bool):
            raise TypeError("llm_used must be a bool")
        if self.fallback_reason is not None and not isinstance(self.fallback_reason, str):
            raise TypeError("fallback_reason must be a string or None")


class RouteTier(str, Enum):
    """Trust tier of a route decision's evidence."""

    EXACT = "exact"
    PROXY = "proxy"
    OPAQUE = "opaque"


@dataclass(frozen=True, slots=True)
class RouteDecision:
    """Complete shared contract between symbolic routing and neural reranking."""

    chosen_line_id: int
    tier: RouteTier
    candidates: tuple[CandidateLine, ...]
    rerank: RerankDecision | None = None

    def __post_init__(self) -> None:
        if isinstance(self.chosen_line_id, bool) or not isinstance(self.chosen_line_id, int) or self.chosen_line_id < 0:
            raise ValueError("chosen_line_id must be a non-negative integer")
        candidates = tuple(self.candidates)
        if not candidates:
            raise ValueError("candidates must contain at least one line")
        if any(not isinstance(candidate, CandidateLine) for candidate in candidates):
            raise TypeError("candidates must contain CandidateLine values")
        line_ids = [candidate.line_id for candidate in candidates]
        if len(line_ids) != len(set(line_ids)):
            raise ValueError("candidate line_id values must be unique")
        if self.chosen_line_id not in line_ids:
            raise ValueError("chosen_line_id must identify one of candidates")
        object.__setattr__(self, "candidates", candidates)
        if not isinstance(self.tier, RouteTier):
            try:
                object.__setattr__(self, "tier", RouteTier(self.tier))
            except ValueError as exc:
                raise ValueError("tier must be a RouteTier value") from exc
        if self.rerank is not None and not isinstance(self.rerank, RerankDecision):
            raise TypeError("rerank must be a RerankDecision or None")
        if self.rerank is not None and self.rerank.chosen_line_id != self.chosen_line_id:
            raise ValueError("rerank and route decision must choose the same line")

    @property
    def route_tier(self) -> RouteTier:
        return self.tier

    @property
    def chosen_line(self) -> CandidateLine:
        return next(candidate for candidate in self.candidates if candidate.line_id == self.chosen_line_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "chosen_line_id": self.chosen_line_id,
            "tier": self.tier.value,
            "candidates": [candidate.to_dict() for candidate in self.candidates],
            "rerank": None
            if self.rerank is None
            else {
                "chosen_line_id": self.rerank.chosen_line_id,
                "reason": self.rerank.reason,
                "llm_used": self.rerank.llm_used,
                "fallback_reason": self.rerank.fallback_reason,
            },
        }
