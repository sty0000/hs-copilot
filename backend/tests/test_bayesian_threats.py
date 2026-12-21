import math

import pytest

from app.core.contracts import DeckPosterior
from app.game.bayesian_threats import (
    ThreatProfile,
    build_threat_matrix,
    posterior_from_observations,
)


def test_bayesian_posterior_updates_archetypes_and_keeps_outlier_mass():
    result = posterior_from_observations(
        {
            "control": {"BRAWL": 2, "OTHER": 28},
            "aggro": {"BRAWL": 0, "OTHER": 30},
        },
        ["BRAWL"],
    )
    assert result.probabilities["control"] > result.probabilities["aggro"]
    assert sum(result.probabilities.values()) == pytest.approx(1.0)
    assert result.observation_count == 1
    assert all(math.isfinite(value) and value > 0 for value in result.probabilities.values())


def test_unknown_observation_has_finite_smoothed_posterior():
    result = posterior_from_observations({"one": {"A": 30}, "two": {"B": 30}}, ["UNKNOWN"])
    assert result.probabilities == pytest.approx({"one": 0.5, "two": 0.5})


def test_threat_profile_copies_input_and_rejects_external_mutation():
    threats = {"clear": 0.8}
    profile = ThreatProfile("control", threats)
    threats["clear"] = 0.1
    assert profile.threats["clear"] == 0.8
    with pytest.raises(TypeError):
        profile.threats["clear"] = 0.1


def test_threat_matrix_marginalizes_and_formats_at_most_three_alerts():
    posterior = DeckPosterior({"control": 0.75, "aggro": 0.25}, observation_count=2)
    matrix = build_threat_matrix(
        posterior,
        [
            ThreatProfile("control", {"clear": 0.8, "lethal": 0.1, "trade": 0.4}),
            ThreatProfile("aggro", {"clear": 0.2, "lethal": 0.7, "trade": 0.6}),
        ],
        horizon_turns=2,
    )
    estimates = {item.threat: item.probability for item in matrix.estimates}
    assert estimates == pytest.approx({"clear": 0.65, "lethal": 0.25, "trade": 0.45})
    assert len(matrix.alerts(threshold=0.2, limit=3)) <= 3
    assert matrix.alerts(threshold=0.2, limit=3) == (
        "clear: 65% within 2 turn(s)",
        "trade: 45% within 2 turn(s)",
        "lethal: 25% within 2 turn(s)",
    )
    assert matrix.penalty({"clear": 2.0, "lethal": 3.0}) == pytest.approx(2.05)
    assert matrix.coverage.exact_ratio == 1.0


def test_missing_profile_rejected_and_empty_threats_are_empty():
    posterior = DeckPosterior({"control": 1.0}, observation_count=0)
    with pytest.raises(ValueError, match="missing threat profiles"):
        build_threat_matrix(posterior, [])
    matrix = build_threat_matrix(posterior, [ThreatProfile("control", {})])
    assert matrix.estimates == ()
    assert matrix.alerts() == ()


def test_invalid_profiles_and_posteriors_are_rejected():
    with pytest.raises(ValueError, match="probabilities"):
        ThreatProfile("control", {"clear": 1.1})
    with pytest.raises(ValueError, match="priors"):
        posterior_from_observations({"one": {"A": 1}, "two": {"B": 1}}, [], priors={"one": 1})
    with pytest.raises(ValueError, match="positive"):
        posterior_from_observations({"one": {"A": 1}}, ["A"], priors={"one": 0})
