from __future__ import annotations

import math

from app.core.contracts import RouterFeatureSnapshot
from app.llm.learned_router import LearnedCascadeRouter, PairedRouterTelemetry
from app.training.calibration import sample_self_play
from app.training.valuator import fit_cpu_valuator, samples_from_telemetry


def _snapshot(values: tuple[float, ...], *, upgrade: bool) -> RouterFeatureSnapshot:
    return RouterFeatureSnapshot({
        "candidate_count": 3.0,
        "coverage_exact_ratio": 0.9 if upgrade else 0.4,
        "cvar_gap": 0.1 if upgrade else 0.7,
        "j_risk_gap": 0.05 if upgrade else 0.4,
        "mana_normalized": min(1.0, max(0.0, values[1] / 10.0)),
        "state_value": values[3] - values[4],
        "tier3_uncompiled": 0.0,
        "turn_normalized": min(1.0, max(0.0, values[0] / 10.0)),
    })


def test_phase3_cpu_telemetry_to_valuator_and_router_pipeline():
    rows = sample_self_play(4, seed=23, max_turns=3)
    samples = samples_from_telemetry(rows)
    valuator = fit_cpu_valuator(samples, epochs=20)

    assert valuator.fitted is True
    predictions = [valuator.predict_features(sample.features) for sample in samples]
    assert all(math.isfinite(value) for value in predictions)

    positive = next(sample for sample in samples if sample.target == 1.0)
    negative = next(sample for sample in samples if sample.target == 0.0)
    telemetry = (
        PairedRouterTelemetry(
            observable=positive.features,
            router=_snapshot(positive.features.values, upgrade=True),
            baseline_quality=0.25,
            upgraded_quality=0.75,
        ),
        PairedRouterTelemetry(
            observable=negative.features,
            router=_snapshot(negative.features.values, upgrade=False),
            baseline_quality=0.75,
            upgraded_quality=0.25,
        ),
    )
    cascade = LearnedCascadeRouter()
    fit = cascade.fit(telemetry)
    decision = cascade.classify(telemetry[0].router)

    assert fit.training_accuracy == 1.0
    assert decision.upgrade is True
    assert decision.used_static_fallback is False
    assert set(decision.feature_contributions) == set(telemetry[0].router.values)
