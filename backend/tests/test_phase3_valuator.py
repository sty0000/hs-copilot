from __future__ import annotations

import pytest

from app.core.contracts import ObservableFeatureVector
from app.game import GameState
from app.game.risk_eval import PHI_DIMENSION, PHI_SCHEMA, observable_features
from app.training.valuator import CpuValuator, ValuatorSample, fit_cpu_valuator, samples_from_telemetry


def sample(value: float) -> ValuatorSample:
    features = [0.0] * PHI_DIMENSION
    features[3] = value
    return ValuatorSample(ObservableFeatureVector(PHI_SCHEMA, tuple(features)), value)


def test_valuator_fits_numeric_card_agnostic_samples_deterministically():
    rows = [sample(0.0), sample(1.0), sample(0.0), sample(1.0)]
    first = fit_cpu_valuator(rows, epochs=300)
    second = fit_cpu_valuator(rows, epochs=300)
    assert first == second and first.fitted
    assert first.predict_features(sample(1.0).features) > first.predict_features(sample(0.0).features)


def test_valuator_falls_back_for_empty_or_degenerate_samples():
    fallback = fit_cpu_valuator([])
    assert not fallback.fitted
    assert fit_cpu_valuator([sample(1.0)]).to_dict()["weights"] is None
    assert fallback.predict(GameState(hero_health=30, opponent_health=1)) > fallback.predict(GameState(hero_health=1, opponent_health=30))


def test_valuator_telemetry_conversion_accepts_only_numeric_feature_rows():
    features = list(observable_features(GameState()).values)
    converted = samples_from_telemetry([{"phi_30d": features, "outcome_z": 0.5}])
    assert converted[0].features.schema == PHI_SCHEMA
    with pytest.raises(ValueError, match="phi_30d"):
        samples_from_telemetry([{"outcome_z": 0.5}])


def test_valuator_rejects_invalid_training_parameters():
    with pytest.raises(ValueError, match="non-negative"):
        fit_cpu_valuator([], l2=-1)
    with pytest.raises(ValueError, match="positive"):
        fit_cpu_valuator([], epochs=0)
