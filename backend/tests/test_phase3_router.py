from __future__ import annotations

import pytest

from app.core.contracts import ObservableFeatureVector, RouterFeatureSnapshot
from app.llm.learned_router import (
    CascadeRouterConfig,
    LearnedCascadeRouter,
    PairedRouterTelemetry,
    quality_upgrade_rate_curve,
)


_FEATURES = (
    "candidate_count",
    "coverage_exact_ratio",
    "cvar_gap",
    "j_risk_gap",
    "mana_normalized",
    "state_value",
    "tier3_uncompiled",
    "turn_normalized",
)


def snapshot(*, cvar_gap: float, coverage: float, tier3: float = 0.0) -> RouterFeatureSnapshot:
    return RouterFeatureSnapshot({
        "candidate_count": 3.0,
        "coverage_exact_ratio": coverage,
        "cvar_gap": cvar_gap,
        "j_risk_gap": cvar_gap / 2.0,
        "mana_normalized": 0.4,
        "state_value": 0.1,
        "tier3_uncompiled": tier3,
        "turn_normalized": 0.5,
    })


def telemetry(*, baseline: float, upgraded: float, cvar_gap: float, coverage: float, tier3: float = 0.0) -> PairedRouterTelemetry:
    return PairedRouterTelemetry(
        observable=ObservableFeatureVector("observable-state-cvar-v1", (0.0,) * 30),
        router=snapshot(cvar_gap=cvar_gap, coverage=coverage, tier3=tier3),
        baseline_quality=baseline,
        upgraded_quality=upgraded,
    )


def paired_rows() -> tuple[PairedRouterTelemetry, ...]:
    return (
        telemetry(baseline=0.20, upgraded=0.55, cvar_gap=0.80, coverage=0.30, tier3=1.0),
        telemetry(baseline=0.20, upgraded=0.45, cvar_gap=0.70, coverage=0.35),
        telemetry(baseline=0.80, upgraded=0.70, cvar_gap=0.10, coverage=0.95),
        telemetry(baseline=0.80, upgraded=0.75, cvar_gap=0.05, coverage=0.90),
    )


def test_learned_router_fit_is_deterministic_and_explains_contributions():
    first = LearnedCascadeRouter()
    second = LearnedCascadeRouter()
    first_fit = first.fit(paired_rows())
    second_fit = second.fit(paired_rows())

    assert first_fit == second_fit
    assert first_fit.training_accuracy == pytest.approx(1.0)
    decision = first.classify(snapshot(cvar_gap=0.75, coverage=0.32, tier3=1.0))
    assert decision.upgrade is True
    assert decision.used_static_fallback is False
    assert decision.reason == "learned_threshold"
    assert set(decision.feature_contributions) == set(_FEATURES)
    assert decision.quality_score == pytest.approx(sum(decision.feature_contributions.values()))


def test_quality_upgrade_rate_curve_uses_observed_quality_groups():
    curve = quality_upgrade_rate_curve(paired_rows())
    assert [(point.baseline_quality, point.sample_count, point.upgrade_rate) for point in curve] == [
        (0.20, 2, 1.0),
        (0.80, 2, 0.0),
    ]
    assert curve[0].mean_quality_gain == pytest.approx(0.30)
    assert curve[1].mean_quality_gain == pytest.approx(-0.075)


def test_missing_or_invalid_data_uses_configured_static_fallback():
    router = LearnedCascadeRouter(CascadeRouterConfig(invalid_input_upgrade=True))
    missing = router.classify({"candidate_count": 3.0})
    invalid = router.classify({
        "candidate_count": 3.0,
        "coverage_exact_ratio": 0.5,
        "cvar_gap": float("nan"),
        "j_risk_gap": 0.2,
        "mana_normalized": 0.4,
        "state_value": 0.1,
        "tier3_uncompiled": 0.0,
        "turn_normalized": 0.5,
    })
    assert missing.upgrade is True and missing.reason == "invalid_features"
    assert invalid.upgrade is True and invalid.used_static_fallback is True

    with pytest.raises(ValueError, match="both upgrade"):
        router.fit((paired_rows()[0], paired_rows()[1]))


def test_static_fallback_is_transparent_before_fit():
    router = LearnedCascadeRouter(CascadeRouterConfig(
        fallback_minimum_coverage=0.60,
        fallback_cvar_gap=0.30,
        fallback_j_risk_gap=0.30,
    ))
    upgraded = router.classify(snapshot(cvar_gap=0.10, coverage=0.50))
    retained = router.classify(snapshot(cvar_gap=0.10, coverage=0.90))

    assert upgraded.upgrade is True
    assert upgraded.used_static_fallback is True
    assert upgraded.reason == "static_rule"
    assert retained.upgrade is False
