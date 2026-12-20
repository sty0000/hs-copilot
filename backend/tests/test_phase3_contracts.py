from __future__ import annotations

import math

import pytest

from app.core.contracts import ObservableFeatureVector, RouterFeatureSnapshot
from app.game import GameState
from app.game.risk_eval import PHI_DIMENSION, PHI_SCHEMA, observable_features


def test_observable_feature_vector_is_versioned_finite_and_immutable():
    vector = ObservableFeatureVector("observable-state-cvar-v1", (0.0,) * 30)
    assert vector.to_dict() == {"schema": "observable-state-cvar-v1", "values": [0.0] * 30}
    assert vector.values == (0.0,) * 30
    with pytest.raises(ValueError, match="between 30 and 50"):
        ObservableFeatureVector("v1", (0.0,) * 29)
    with pytest.raises(ValueError, match="finite"):
        ObservableFeatureVector("v1", (0.0,) * 29 + (math.inf,))


def test_observable_features_reuses_card_agnostic_fixed_phi_schema():
    state = GameState(mana=4, hero_health=19, opponent_health=23)
    vector = observable_features(state)
    assert vector.schema == PHI_SCHEMA
    assert len(vector.values) == PHI_DIMENSION == 30
    assert vector.values[2] == pytest.approx(0.4)
    assert vector.values[3] == pytest.approx(19 / 30)
    assert vector.values[4] == pytest.approx(23 / 30)


def test_router_snapshot_is_complete_identity_free_and_immutable():
    values = {
        "candidate_count": 3,
        "coverage_exact_ratio": 0.75,
        "cvar_gap": 0.2,
        "j_risk_gap": 0.3,
        "mana_normalized": 0.4,
        "state_value": -0.1,
        "tier3_uncompiled": 0,
        "turn_normalized": 0.5,
    }
    snapshot = RouterFeatureSnapshot(values)
    assert snapshot.to_dict() == {name: float(value) for name, value in values.items()}
    with pytest.raises(TypeError):
        snapshot.values["state_value"] = 0.0  # type: ignore[index]
    with pytest.raises(ValueError, match="complete"):
        RouterFeatureSnapshot({"candidate_count": 1})
    values["tier3_uncompiled"] = 0.5
    with pytest.raises(ValueError, match="0 or 1"):
        RouterFeatureSnapshot(values)
