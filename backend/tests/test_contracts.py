from __future__ import annotations

import math

import pytest

from app.core.contracts import (
    CandidateLine,
    CardCoverage,
    CoverageAudit,
    DeckPosterior,
    FewShotExample,
    ObservableFeatureVector,
    RerankDecision,
    RouterFeatureSnapshot,
    RouteDecision,
    RouteTier,
    ThreatEstimate,
)


def candidate(line_id: int = 0, coverage: CardCoverage = CardCoverage.EXACT) -> CandidateLine:
    return CandidateLine(
        line_id=line_id,
        label=f"line-{line_id}",
        actions=("play:card", "attack:face"),
        j_risk=0.8,
        cvar=0.7,
        mean_value=0.75,
        die_next_turn_probability=0.1,
        lethal_probability=0.4,
        card_coverage=coverage,
    )


def test_card_coverage_values_are_stable_and_string_like():
    assert [item.value for item in CardCoverage] == ["exact", "partial_proxy", "opaque"]
    assert CardCoverage("partial_proxy") is CardCoverage.PARTIAL_PROXY


def test_candidate_line_is_frozen_and_serializes_typed_anchors():
    line = candidate(2, CardCoverage.PARTIAL_PROXY)
    assert line.actions == ("play:card", "attack:face")
    assert line.to_dict()["solver_anchors"]["card_coverage"] == "partial_proxy"
    with pytest.raises((AttributeError, TypeError)):
        line.line_id = 3  # type: ignore[misc]


def test_candidate_line_rejects_nonfinite_and_out_of_range_values():
    with pytest.raises(ValueError, match="finite"):
        CandidateLine(0, "line", (), math.inf, 0.0, 0.0, 0.0, 0.0)
    with pytest.raises(ValueError, match="between 0 and 1"):
        CandidateLine(0, "line", (), 0.0, 0.0, 0.0, -0.1, 0.0)
    with pytest.raises(ValueError, match="between 0 and 1"):
        CandidateLine(0, "line", (), 0.0, 0.0, 0.0, 0.0, 1.1)


def test_rerank_decision_preserves_fallback_metadata():
    decision = RerankDecision(1, "risk tie", llm_used=True, fallback_reason=None)
    assert decision.chosen_line_id == 1
    assert decision.llm_used is True
    assert decision.fallback_reason is None


def test_route_tier_and_route_decision_require_consistent_choice():
    lines = (candidate(0), candidate(1, CardCoverage.OPAQUE))
    rerank = RerankDecision(1, "selected after rerank", llm_used=True)
    decision = RouteDecision(1, RouteTier.PROXY, lines, rerank)
    assert decision.route_tier is RouteTier.PROXY
    assert decision.chosen_line is lines[1]
    assert decision.to_dict()["tier"] == "proxy"
    assert decision.to_dict()["rerank"]["reason"] == "selected after rerank"

    with pytest.raises(ValueError, match="same line"):
        RouteDecision(0, RouteTier.EXACT, lines, rerank)
    with pytest.raises(ValueError, match="one of candidates"):
        RouteDecision(9, RouteTier.EXACT, lines)


def test_route_decision_rejects_duplicate_candidates_and_empty_candidates():
    with pytest.raises(ValueError, match="at least one"):
        RouteDecision(0, RouteTier.EXACT, ())
    with pytest.raises(ValueError, match="unique"):
        RouteDecision(0, RouteTier.EXACT, (candidate(0), candidate(0)))


def test_threat_estimate_is_frozen_and_serializes_card_agnostic_values():
    estimate = ThreatEstimate("next-turn lethal", 0.25, 1, 0.8)
    assert estimate.to_dict() == {
        "threat": "next-turn lethal",
        "probability": 0.25,
        "horizon_turns": 1,
        "confidence": 0.8,
    }
    with pytest.raises(ValueError, match="between 0 and 1"):
        ThreatEstimate("lethal", 1.1, 1, 0.8)
    with pytest.raises(ValueError, match="non-negative integer"):
        ThreatEstimate("lethal", 0.2, -1, 0.8)


def test_deck_posterior_requires_a_normalized_immutable_distribution():
    posterior = DeckPosterior({"aggro": 0.6, "control": 0.4}, 3)
    assert posterior.to_dict() == {
        "probabilities": {"aggro": 0.6, "control": 0.4},
        "observation_count": 3,
    }
    with pytest.raises(TypeError):
        posterior.probabilities["combo"] = 0.0  # type: ignore[index]
    with pytest.raises(ValueError, match="sum to 1"):
        DeckPosterior({"aggro": 0.8, "control": 0.4}, 3)
    with pytest.raises(ValueError, match="finite"):
        DeckPosterior({"aggro": math.nan}, 0)


def test_few_shot_example_rejects_non_tuple_or_duplicate_tags():
    example = FewShotExample(
        "threat-1", "threat_assessment", "Assess the board.", "Use caution.", 1.5, ("offline", "safe"),
    )
    assert example.to_dict()["tags"] == ["offline", "safe"]
    with pytest.raises(TypeError, match="tuple"):
        FewShotExample("id", "task", "prompt", "answer", 1.0, ["tag"])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unique"):
        FewShotExample("id", "task", "prompt", "answer", 1.0, ("tag", "tag"))
    with pytest.raises(ValueError, match="positive finite"):
        FewShotExample("id", "task", "prompt", "answer", math.inf, ())


def test_coverage_audit_validates_partition_and_derives_exact_ratio():
    audit = CoverageAudit(total_items=5, exact_items=3, partial_proxy_items=1, opaque_items=1)
    assert audit.exact_ratio == pytest.approx(0.6)
    assert audit.to_dict()["opaque_items"] == 1
    with pytest.raises(ValueError, match="sum"):
        CoverageAudit(total_items=5, exact_items=4, partial_proxy_items=1, opaque_items=1)
    with pytest.raises(ValueError, match="positive"):
        CoverageAudit(total_items=0, exact_items=0, partial_proxy_items=0, opaque_items=0)
