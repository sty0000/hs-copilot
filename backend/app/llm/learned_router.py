from __future__ import annotations

from dataclasses import dataclass
import math
from types import MappingProxyType
from typing import Mapping, Sequence

from app.core.contracts import ObservableFeatureVector, RouterFeatureSnapshot


_FEATURE_NAMES = tuple(sorted({
    "candidate_count",
    "coverage_exact_ratio",
    "cvar_gap",
    "j_risk_gap",
    "mana_normalized",
    "state_value",
    "tier3_uncompiled",
    "turn_normalized",
}))


def _require_quality(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number")
    numeric = float(value)
    if not math.isfinite(numeric) or not 0.0 <= numeric <= 1.0:
        raise ValueError(f"{name} must be a finite number between 0 and 1")
    return numeric


def _require_non_negative_finite(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number")
    return numeric


@dataclass(frozen=True, slots=True)
class PairedRouterTelemetry:
    """Card-agnostic quality observations before and after a cascade upgrade."""

    observable: ObservableFeatureVector
    router: RouterFeatureSnapshot
    baseline_quality: float
    upgraded_quality: float

    def __post_init__(self) -> None:
        if not isinstance(self.observable, ObservableFeatureVector):
            raise TypeError("observable must be an ObservableFeatureVector")
        if not isinstance(self.router, RouterFeatureSnapshot):
            raise TypeError("router must be a RouterFeatureSnapshot")
        _require_quality(self.baseline_quality, "baseline_quality")
        _require_quality(self.upgraded_quality, "upgraded_quality")


@dataclass(frozen=True, slots=True)
class CascadeRouterConfig:
    """Explicit fitting and fallback policy for the CPU-only cascade router."""

    minimum_quality_gain: float = 0.0
    fallback_minimum_coverage: float = 0.5
    fallback_cvar_gap: float = 0.25
    fallback_j_risk_gap: float = 0.25
    invalid_input_upgrade: bool = True

    def __post_init__(self) -> None:
        _require_non_negative_finite(self.minimum_quality_gain, "minimum_quality_gain")
        for name in ("fallback_minimum_coverage", "fallback_cvar_gap", "fallback_j_risk_gap"):
            _require_quality(getattr(self, name), name)
        if not isinstance(self.invalid_input_upgrade, bool):
            raise TypeError("invalid_input_upgrade must be a bool")


@dataclass(frozen=True, slots=True)
class QualityUpgradeRatePoint:
    """Empirical upgrade rate at one observed baseline-quality level."""

    baseline_quality: float
    sample_count: int
    upgrade_rate: float
    mean_quality_gain: float


@dataclass(frozen=True, slots=True)
class LearnedCascadeFit:
    """Deterministic linear classifier parameters fitted from paired telemetry."""

    threshold: float
    feature_weights: Mapping[str, float]
    feature_means: Mapping[str, float]
    feature_scales: Mapping[str, float]
    training_accuracy: float

    def __post_init__(self) -> None:
        if not math.isfinite(self.threshold):
            raise ValueError("threshold must be finite")
        _require_quality(self.training_accuracy, "training_accuracy")
        for name, values in (
            ("feature_weights", self.feature_weights),
            ("feature_means", self.feature_means),
            ("feature_scales", self.feature_scales),
        ):
            if set(values) != set(_FEATURE_NAMES):
                raise ValueError(f"{name} must contain the complete router feature set")
            copied = {key: float(value) for key, value in values.items()}
            if not all(math.isfinite(value) for value in copied.values()):
                raise ValueError(f"{name} must contain finite numbers")
            if name == "feature_scales" and not all(value > 0.0 for value in copied.values()):
                raise ValueError("feature_scales must be positive")
            object.__setattr__(self, name, MappingProxyType(copied))


@dataclass(frozen=True, slots=True)
class CascadeRouteDecision:
    """Classification result with auditable feature-level contributions."""

    upgrade: bool
    quality_score: float | None
    threshold: float | None
    feature_contributions: Mapping[str, float]
    used_static_fallback: bool
    reason: str

    def __post_init__(self) -> None:
        if self.quality_score is not None and not math.isfinite(self.quality_score):
            raise ValueError("quality_score must be finite or None")
        if self.threshold is not None and not math.isfinite(self.threshold):
            raise ValueError("threshold must be finite or None")
        if not isinstance(self.used_static_fallback, bool):
            raise TypeError("used_static_fallback must be a bool")
        if not isinstance(self.reason, str) or not self.reason:
            raise ValueError("reason must be a non-empty string")
        copied = {name: float(value) for name, value in self.feature_contributions.items()}
        if set(copied) - set(_FEATURE_NAMES):
            raise ValueError("feature_contributions contains an unsupported feature")
        if not all(math.isfinite(value) for value in copied.values()):
            raise ValueError("feature_contributions must be finite")
        object.__setattr__(self, "feature_contributions", MappingProxyType(copied))


class StaticCascadeFallback:
    """Transparent, data-free fallback when learned parameters are unavailable."""

    def __init__(self, config: CascadeRouterConfig) -> None:
        self.config = config

    def classify(self, snapshot: RouterFeatureSnapshot) -> CascadeRouteDecision:
        values = snapshot.values
        upgrade = (
            values["tier3_uncompiled"] == 1.0
            or values["coverage_exact_ratio"] < self.config.fallback_minimum_coverage
            or values["cvar_gap"] >= self.config.fallback_cvar_gap
            or values["j_risk_gap"] >= self.config.fallback_j_risk_gap
        )
        return CascadeRouteDecision(
            upgrade=upgrade,
            quality_score=None,
            threshold=None,
            feature_contributions={},
            used_static_fallback=True,
            reason="static_rule",
        )

    def invalid_input_decision(self) -> CascadeRouteDecision:
        return CascadeRouteDecision(
            upgrade=self.config.invalid_input_upgrade,
            quality_score=None,
            threshold=None,
            feature_contributions={},
            used_static_fallback=True,
            reason="invalid_features",
        )


def quality_upgrade_rate_curve(
    telemetry: Sequence[PairedRouterTelemetry],
    *,
    minimum_quality_gain: float = 0.0,
) -> tuple[QualityUpgradeRatePoint, ...]:
    """Summarize observed upgrade rate by baseline quality without fitting a model."""
    _require_non_negative_finite(minimum_quality_gain, "minimum_quality_gain")
    rows = tuple(telemetry)
    if not rows:
        raise ValueError("telemetry must contain at least one paired observation")
    if any(not isinstance(row, PairedRouterTelemetry) for row in rows):
        raise TypeError("telemetry must contain PairedRouterTelemetry values")

    grouped: dict[float, list[PairedRouterTelemetry]] = {}
    for row in rows:
        grouped.setdefault(row.baseline_quality, []).append(row)
    points = []
    for baseline_quality in sorted(grouped):
        group = grouped[baseline_quality]
        gains = [row.upgraded_quality - row.baseline_quality for row in group]
        points.append(QualityUpgradeRatePoint(
            baseline_quality=baseline_quality,
            sample_count=len(group),
            upgrade_rate=sum(gain > minimum_quality_gain for gain in gains) / len(group),
            mean_quality_gain=sum(gains) / len(gains),
        ))
    return tuple(points)


class LearnedCascadeRouter:
    """Fit and apply a deterministic, explainable cascade-upgrade classifier."""

    def __init__(self, config: CascadeRouterConfig | None = None) -> None:
        self.config = config if config is not None else CascadeRouterConfig()
        if not isinstance(self.config, CascadeRouterConfig):
            raise TypeError("config must be a CascadeRouterConfig")
        self._fit: LearnedCascadeFit | None = None
        self._fallback = StaticCascadeFallback(self.config)

    @property
    def fit_result(self) -> LearnedCascadeFit | None:
        return self._fit

    def fit(self, telemetry: Sequence[PairedRouterTelemetry]) -> LearnedCascadeFit:
        rows = tuple(telemetry)
        if len(rows) < 2:
            raise ValueError("telemetry must contain at least two paired observations")
        if any(not isinstance(row, PairedRouterTelemetry) for row in rows):
            raise TypeError("telemetry must contain PairedRouterTelemetry values")

        labels = tuple(
            row.upgraded_quality - row.baseline_quality > self.config.minimum_quality_gain
            for row in rows
        )
        if len(set(labels)) != 2:
            raise ValueError("telemetry must contain both upgrade and non-upgrade outcomes")

        raw_rows = tuple(row.router.values for row in rows)
        means = {name: sum(values[name] for values in raw_rows) / len(raw_rows) for name in _FEATURE_NAMES}
        scales = {
            name: math.sqrt(sum((values[name] - means[name]) ** 2 for values in raw_rows) / len(raw_rows))
            for name in _FEATURE_NAMES
        }
        scales = {name: scale if scale > 0.0 else 1.0 for name, scale in scales.items()}
        standardized = tuple({name: (values[name] - means[name]) / scales[name] for name in _FEATURE_NAMES} for values in raw_rows)
        positive = [values for values, label in zip(standardized, labels, strict=True) if label]
        negative = [values for values, label in zip(standardized, labels, strict=True) if not label]
        weights = {
            name: sum(values[name] for values in positive) / len(positive)
            - sum(values[name] for values in negative) / len(negative)
            for name in _FEATURE_NAMES
        }
        total_weight = sum(abs(value) for value in weights.values())
        if total_weight == 0.0:
            raise ValueError("telemetry features do not separate upgrade outcomes")
        weights = {name: value / total_weight for name, value in weights.items()}
        scores = tuple(sum(weights[name] * values[name] for name in _FEATURE_NAMES) for values in standardized)
        threshold = _best_threshold(scores, labels)
        accuracy = sum((score >= threshold) == label for score, label in zip(scores, labels, strict=True)) / len(labels)
        self._fit = LearnedCascadeFit(threshold, weights, means, scales, accuracy)
        return self._fit

    def classify(self, features: RouterFeatureSnapshot | Mapping[str, float]) -> CascadeRouteDecision:
        try:
            snapshot = features if isinstance(features, RouterFeatureSnapshot) else RouterFeatureSnapshot(features)
        except (TypeError, ValueError):
            return self._fallback.invalid_input_decision()
        if self._fit is None:
            return self._fallback.classify(snapshot)

        contributions = {
            name: self._fit.feature_weights[name]
            * (snapshot.values[name] - self._fit.feature_means[name])
            / self._fit.feature_scales[name]
            for name in _FEATURE_NAMES
        }
        quality_score = sum(contributions.values())
        return CascadeRouteDecision(
            upgrade=quality_score >= self._fit.threshold,
            quality_score=quality_score,
            threshold=self._fit.threshold,
            feature_contributions=contributions,
            used_static_fallback=False,
            reason="learned_threshold",
        )

    def quality_upgrade_rate_curve(self, telemetry: Sequence[PairedRouterTelemetry]) -> tuple[QualityUpgradeRatePoint, ...]:
        return quality_upgrade_rate_curve(telemetry, minimum_quality_gain=self.config.minimum_quality_gain)


def _best_threshold(scores: Sequence[float], labels: Sequence[bool]) -> float:
    ordered = sorted(set(scores))
    candidates = [math.nextafter(ordered[0], -math.inf)]
    candidates.extend((left + right) / 2.0 for left, right in zip(ordered, ordered[1:]))
    candidates.append(math.nextafter(ordered[-1], math.inf))
    return min(
        candidates,
        key=lambda threshold: (
            -sum((score >= threshold) == label for score, label in zip(scores, labels, strict=True)),
            threshold,
        ),
    )
