from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import math
from types import MappingProxyType
from typing import Any, Mapping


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


def _require_non_empty_string(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    if not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_non_negative_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _require_probability(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be finite")
    if not 0.0 <= numeric <= 1.0:
        raise ValueError(f"{name} must be between 0 and 1")
    return numeric


@dataclass(frozen=True, slots=True)
class ThreatEstimate:
    """Card-agnostic forecast of a named opponent threat."""

    threat: str
    probability: float
    horizon_turns: int
    confidence: float

    def __post_init__(self) -> None:
        _require_non_empty_string(self.threat, "threat")
        _require_probability(self.probability, "probability")
        _require_non_negative_int(self.horizon_turns, "horizon_turns")
        _require_probability(self.confidence, "confidence")

    def to_dict(self) -> dict[str, Any]:
        return {
            "threat": self.threat,
            "probability": self.probability,
            "horizon_turns": self.horizon_turns,
            "confidence": self.confidence,
        }


@dataclass(frozen=True, slots=True)
class DeckPosterior:
    """Normalized archetype probabilities without exposing individual card identities."""

    probabilities: Mapping[str, float]
    observation_count: int

    def __post_init__(self) -> None:
        if not isinstance(self.probabilities, Mapping):
            raise TypeError("probabilities must be a mapping")
        copied: dict[str, float] = {}
        for archetype, probability in self.probabilities.items():
            _require_non_empty_string(archetype, "archetype")
            if archetype in copied:
                raise ValueError("archetype names must be unique")
            copied[archetype] = _require_probability(probability, f"probability for {archetype}")
        if not copied:
            raise ValueError("probabilities must contain at least one archetype")
        if not math.isclose(sum(copied.values()), 1.0, rel_tol=1e-9, abs_tol=1e-9):
            raise ValueError("probabilities must sum to 1")
        _require_non_negative_int(self.observation_count, "observation_count")
        object.__setattr__(self, "probabilities", MappingProxyType(copied))

    def to_dict(self) -> dict[str, Any]:
        return {
            "probabilities": dict(self.probabilities),
            "observation_count": self.observation_count,
        }


@dataclass(frozen=True, slots=True)
class FewShotExample:
    """Typed prompt/completion record for a reusable card-agnostic few-shot set."""

    example_id: str
    task: str
    prompt: str
    completion: str
    weight: float
    tags: tuple[str, ...]

    def __post_init__(self) -> None:
        for name in ("example_id", "task", "prompt", "completion"):
            _require_non_empty_string(getattr(self, name), name)
        if isinstance(self.weight, bool) or not isinstance(self.weight, (int, float)):
            raise TypeError("weight must be a number")
        if not math.isfinite(float(self.weight)) or self.weight <= 0:
            raise ValueError("weight must be a positive finite number")
        if not isinstance(self.tags, tuple):
            raise TypeError("tags must be a tuple of strings")
        if any(not isinstance(tag, str) or not tag.strip() for tag in self.tags):
            raise ValueError("tags must contain non-empty strings")
        if len(self.tags) != len(set(self.tags)):
            raise ValueError("tags must be unique")

    def to_dict(self) -> dict[str, Any]:
        return {
            "example_id": self.example_id,
            "task": self.task,
            "prompt": self.prompt,
            "completion": self.completion,
            "weight": self.weight,
            "tags": list(self.tags),
        }


@dataclass(frozen=True, slots=True)
class ObservableFeatureVector:
    """Versioned card-agnostic state/CVaR features for CPU-only value models."""

    schema: str
    values: tuple[float, ...]

    def __post_init__(self) -> None:
        _require_non_empty_string(self.schema, "schema")
        values = tuple(self.values)
        if not 30 <= len(values) <= 50:
            raise ValueError("values must contain between 30 and 50 features")
        for value in values:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise ValueError("values must contain only finite numbers")
        object.__setattr__(self, "values", tuple(float(value) for value in values))

    def to_dict(self) -> dict[str, Any]:
        return {"schema": self.schema, "values": list(self.values)}


_ROUTER_FEATURE_NAMES = frozenset({
    "candidate_count",
    "coverage_exact_ratio",
    "cvar_gap",
    "j_risk_gap",
    "mana_normalized",
    "state_value",
    "tier3_uncompiled",
    "turn_normalized",
})


@dataclass(frozen=True, slots=True)
class RouterFeatureSnapshot:
    """Small, interpretable routing inputs with no card identities or free text."""

    values: Mapping[str, float]

    def __post_init__(self) -> None:
        if not isinstance(self.values, Mapping):
            raise TypeError("values must be a mapping")
        copied: dict[str, float] = {}
        for name, value in self.values.items():
            if name not in _ROUTER_FEATURE_NAMES:
                raise ValueError(f"unsupported router feature: {name!r}")
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise ValueError("router feature values must be finite numbers")
            copied[name] = float(value)
        if set(copied) != _ROUTER_FEATURE_NAMES:
            raise ValueError("router features must provide the complete fixed feature set")
        if copied["candidate_count"] < 1:
            raise ValueError("candidate_count must be positive")
        if not 0.0 <= copied["coverage_exact_ratio"] <= 1.0:
            raise ValueError("coverage_exact_ratio must be between 0 and 1")
        if copied["tier3_uncompiled"] not in (0.0, 1.0):
            raise ValueError("tier3_uncompiled must be 0 or 1")
        object.__setattr__(self, "values", MappingProxyType(copied))

    def to_dict(self) -> dict[str, float]:
        return dict(self.values)


@dataclass(frozen=True, slots=True)
class CoverageAudit:
    """Count-based symbolic coverage summary that never identifies individual cards."""

    total_items: int
    exact_items: int
    partial_proxy_items: int
    opaque_items: int

    def __post_init__(self) -> None:
        for name in ("total_items", "exact_items", "partial_proxy_items", "opaque_items"):
            _require_non_negative_int(getattr(self, name), name)
        if self.total_items == 0:
            raise ValueError("total_items must be positive")
        if self.exact_items + self.partial_proxy_items + self.opaque_items != self.total_items:
            raise ValueError("coverage counts must sum to total_items")

    @property
    def exact_ratio(self) -> float:
        return self.exact_items / self.total_items

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_items": self.total_items,
            "exact_items": self.exact_items,
            "partial_proxy_items": self.partial_proxy_items,
            "opaque_items": self.opaque_items,
            "exact_ratio": self.exact_ratio,
        }
