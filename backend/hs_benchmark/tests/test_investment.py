"""Synthetic scoring and telemetry, never inference evidence."""

import pytest

from hs_benchmark import investment
from hs_benchmark.holdout_replay import Archive
from hs_benchmark.investment import assess, bootstrap, decision


def test_bootstrap_requires_independent_groups_and_keeps_each_group_together():
    assert bootstrap([(str(i), 1) for i in range(4)] * 3) is None
    balanced = [(str(i), delta) for i in range(5) for delta in (1, -1)]
    assert bootstrap(balanced) == [0, 0]
    # The upper percentile draws the two-question group three times.
    # Six gains on eight questions, not three gains on five groups.
    pairs = [("a", 1), ("a", 1)] + [(k, 0) for k in "bcde"]
    assert bootstrap(pairs) == [0, 0.75]


def synthetic(improves=True):
    rows, attempts = [], []
    for i in range(6):
        key = dict(case_id=f"test-{i}", group=f"group-{i}")
        rows.append(dict(**key, baseline=not improves, reachable=True, excluded=None))
        telemetry = dict(status="valid", elapsed_ms=100, stale=False)
        attempts.append(dict(**key, cvar=dict(correct=not improves),
                             plain=dict(correct=not improves, **telemetry),
                             text=dict(correct=improves, **telemetry)))
    return dict(eligible=6, valid_pairs=6, missing=0, attempts=attempts,
                baseline=dict(false_certifications=0, rows=rows),
                full=dict(text_vs_cvar=dict(delta=1 if improves else -1)))


def test_improvement_requires_positive_lower_bound_and_bounded_cost():
    report = synthetic()
    report["attempts"][0]["text"]["elapsed_ms"] = 5500
    result = assess(report)
    assert result["interval"] == [1, 1] and result["passed"]
    assert result["metrics"]["text"]["p95_ms"] == 5500
    assert result["metrics"]["text"]["stale"] == 0
    assert not assess(synthetic(False))["passed"]
    report["baseline"]["false_certifications"] = 1
    assert not assess(report)["passed"]


@pytest.mark.parametrize("arm", ["plain", "text"])
@pytest.mark.parametrize("field,value,metric,expected", [
    ("elapsed_ms", None, "p95_ms", None),
    ("elapsed_ms", 5501, "p95_ms", 5501),
    ("stale", None, "stale", None),
    ("stale", True, "stale", 1),
])
def test_cost_or_staleness_can_block_either_arm(arm, field, value, metric, expected):
    report = synthetic()
    report["attempts"][0][arm][field] = value
    result = assess(report)
    assert result["metrics"][arm][metric] == expected
    assert not result["passed"]


def test_missing_reply_never_counts_as_an_observed_lift():
    report = synthetic()
    report.update(missing=1, valid_pairs=5)
    report["full"]["text_vs_cvar"]["delta"] = None
    report["attempts"][0]["text"].update(status="missing", correct=None, elapsed_ms=None, stale=None)
    result = assess(report)
    assert result["interval"] is None and not result["passed"]
    actual = decision()
    assert actual["decision"] == "keep_cpu"
    for batch in actual["batches"]:
        assert batch["interval"] is None
        assert batch["best_possible_gains"] == 1
        assert batch["best_possible_interval"][0] == 0


def test_positive_point_estimate_is_not_enough():
    report = synthetic()
    for row in report["attempts"][1:]:
        row["text"]["correct"] = False
    report["full"]["text_vs_cvar"]["delta"] = 1 / 6
    result = assess(report)
    assert result["interval"][0] == 0 and not result["passed"]


@pytest.mark.parametrize("run,model,digest", [
    ("first", "small", "a"),
    ("second", "other", "a"),
    ("second", "small", "b"),
])
def test_two_runs_require_different_ids_and_the_same_model(run, model, digest):
    first = Archive("holdout-a", "test-a", "first", "small", "a" * 64, {})
    second = Archive("holdout-b", "test-b", run, model, digest * 64, {})
    with pytest.raises(ValueError):
        decision(first, second)


@pytest.mark.parametrize("winner", ["holdout-a", "holdout-b"])
def test_improving_only_one_batch_cannot_trigger_investment(monkeypatch, winner):
    def replay(split, archive):
        result = synthetic(improves=split == winner)
        result.update(provenance=None, intersection={}, statuses={})
        return result

    monkeypatch.setattr(investment, "evaluate", replay)
    result = decision()
    assert sum(r["passed"] for r in result["batches"]) == 1
    assert result["decision"] == "keep_cpu"
