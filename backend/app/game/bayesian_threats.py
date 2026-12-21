from __future__ import annotations

from dataclasses import dataclass
import math
from types import MappingProxyType
from typing import Mapping, Sequence

from app.core.contracts import CoverageAudit, DeckPosterior, ThreatEstimate


@dataclass(frozen=True, slots=True)
class ThreatProfile:
    """Archetype-level threat priors; values are event probabilities per horizon."""

    archetype: str
    threats: Mapping[str, float]

    def __post_init__(self) -> None:
        if not isinstance(self.archetype, str) or not self.archetype.strip():
            raise ValueError("archetype must be a non-empty string")
        copied_threats = dict(self.threats)
        for name, probability in copied_threats.items():
            if not isinstance(name, str) or not name.strip():
                raise ValueError("threat names must be non-empty strings")
            if isinstance(probability, bool) or not isinstance(probability, (int, float)):
                raise TypeError("threat probabilities must be numbers")
            if not math.isfinite(float(probability)) or not 0.0 <= probability <= 1.0:
                raise ValueError("threat probabilities must be finite values in [0, 1]")
        object.__setattr__(self, "threats", MappingProxyType(copied_threats))


@dataclass(frozen=True, slots=True)
class ThreatMatrix:
    """Expected threat probabilities marginalized over a deck posterior."""

    posterior: DeckPosterior
    estimates: tuple[ThreatEstimate, ...]
    coverage: CoverageAudit

    @property
    def coverage_ratio(self) -> float:
        return self.coverage.exact_ratio

    def penalty(self, weights: Mapping[str, float]) -> float:
        """Return bounded risk penalty as the weighted expected threat probability."""
        total = 0.0
        for estimate in self.estimates:
            weight = weights.get(estimate.threat, 0.0)
            if isinstance(weight, bool) or not isinstance(weight, (int, float)):
                raise TypeError("threat weights must be numeric")
            if not math.isfinite(float(weight)) or weight < 0:
                raise ValueError("threat weights must be finite and non-negative")
            total += float(weight) * estimate.probability
        return total

    def alerts(self, *, threshold: float = 0.2, limit: int = 3) -> tuple[str, ...]:
        """Format at most three deterministic human-readable threat warnings."""
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 0 <= threshold <= 1:
            raise ValueError("threshold must be in [0, 1]")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 0 <= limit <= 3:
            raise ValueError("limit must be an integer between 0 and 3")
        selected = sorted(
            (item for item in self.estimates if item.probability >= threshold),
            key=lambda item: (-item.probability, item.threat),
        )[:limit]
        return tuple(
            f"{item.threat}: {item.probability:.0%} within {item.horizon_turns} turn(s)"
            for item in selected
        )


def build_threat_matrix(
    posterior: DeckPosterior,
    profiles: Sequence[ThreatProfile],
    *,
    horizon_turns: int = 1,
    confidence: float = 1.0,
) -> ThreatMatrix:
    """Marginalize archetype threat profiles using an immutable public contract."""
    if not isinstance(posterior, DeckPosterior):
        raise TypeError("posterior must be a DeckPosterior")
    if isinstance(horizon_turns, bool) or not isinstance(horizon_turns, int) or horizon_turns < 0:
        raise ValueError("horizon_turns must be a non-negative integer")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise TypeError("confidence must be numeric")
    if not math.isfinite(float(confidence)) or not 0 <= confidence <= 1:
        raise ValueError("confidence must be in [0, 1]")

    by_name = {profile.archetype: profile for profile in profiles}
    if len(by_name) != len(profiles):
        raise ValueError("archetype profiles must have unique names")
    missing = set(posterior.probabilities) - set(by_name)
    if missing:
        raise ValueError(f"missing threat profiles for archetypes: {', '.join(sorted(missing))}")

    threat_names = sorted({name for profile in profiles for name in profile.threats})
    estimates = []
    for threat in threat_names:
        probability = sum(
            mass * by_name[archetype].threats.get(threat, 0.0)
            for archetype, mass in posterior.probabilities.items()
        )
        estimates.append(ThreatEstimate(threat, probability, horizon_turns, float(confidence)))

    # Coverage counts represent the number of archetype profiles that contributed.
    total = len(posterior.probabilities)
    covered = sum(name in by_name for name in posterior.probabilities)
    coverage = CoverageAudit(
        total_items=total,
        exact_items=covered,
        partial_proxy_items=0,
        opaque_items=total - covered,
    )
    return ThreatMatrix(posterior, tuple(estimates), coverage)


def posterior_from_observations(
    prototypes: Mapping[str, Mapping[str, float]],
    observations: Sequence[str],
    *,
    priors: Mapping[str, float] | None = None,
    epsilon: float = 0.02,
    outlier_background: float = 1e-6,
) -> DeckPosterior:
    """Card-copy-count Bayesian update with bounded contamination for unseen cards."""
    if not prototypes:
        raise ValueError("prototypes must not be empty")
    if isinstance(epsilon, bool) or not isinstance(epsilon, (int, float)) or not 0 < epsilon < 1:
        raise ValueError("epsilon must be in (0, 1)")
    if isinstance(outlier_background, bool) or not isinstance(outlier_background, (int, float)) or not outlier_background > 0:
        raise ValueError("outlier_background must be positive")
    prior_map = priors or {name: 1.0 for name in prototypes}
    if set(prior_map) != set(prototypes):
        raise ValueError("priors must name exactly the provided archetypes")

    log_weights: dict[str, float] = {}
    for archetype, counts in prototypes.items():
        prior = prior_map[archetype]
        if isinstance(prior, bool) or not isinstance(prior, (int, float)) or not math.isfinite(float(prior)) or prior <= 0:
            raise ValueError("archetype priors must be finite and positive")
        total = sum(float(count) for count in counts.values())
        if total <= 0 or any(not math.isfinite(float(count)) or count < 0 for count in counts.values()):
            raise ValueError("prototype card counts must be finite, non-negative, and have positive total")
        log_weight = math.log(float(prior))
        for card_id in observations:
            if not isinstance(card_id, str) or not card_id:
                raise ValueError("observations must be non-empty card IDs")
            probability = float(counts.get(card_id, 0.0)) / total
            likelihood = (1.0 - float(epsilon)) * probability + float(epsilon) * float(outlier_background)
            log_weight += math.log(likelihood)
        log_weights[archetype] = log_weight

    maximum = max(log_weights.values())
    denominator = sum(math.exp(value - maximum) for value in log_weights.values())
    probabilities = {name: math.exp(value - maximum) / denominator for name, value in log_weights.items()}
    return DeckPosterior(probabilities=probabilities, observation_count=len(observations))
