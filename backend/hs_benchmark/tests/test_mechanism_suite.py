from dataclasses import replace

import pytest

from hs_benchmark import mechanism_suite as suite


def test_authored_labels_and_source_isolation():
    items = suite.cases()
    suite.validate_suite(items)
    for split in suite.SPLITS:
        rows = [c for c in items if c.split == split]
        assert not any(ch.isdigit() for c in rows for card in c.state.hand for ch in card.name)
        assert {c.goal for c in rows} == {"lethal", "impossible", "survive"}
        assert any(c.solutions == 1 for c in rows)
        assert any(c.solutions > 1 for c in rows)
        assert any(c.texts and c.goal == "lethal" for c in rows)
    assert len({c.group for c in items}) < len(items)


def test_duplicate_leakage_mislabelling_and_missing_text_are_rejected():
    a = next(c for c in suite.cases() if c.split == "dev" and c.texts)
    with pytest.raises(ValueError, match="crosses splits"):
        suite.validate_suite([a, replace(a, case_id="leaked", split="holdout-a")])
    copy = a.state.copy()
    copy.hand[0].name = "renamed"
    with pytest.raises(ValueError, match="duplicate position"):
        suite.validate_suite([a, replace(a, case_id="other", state=copy, group="new")])
    with pytest.raises(ValueError, match="expected"):
        suite.verify_labels(replace(a, solutions=a.solutions + 1))
    with pytest.raises(ValueError, match="public text"):
        suite.validate_suite([replace(a, texts={})])


def test_development_never_runs_policy_on_held_out_data(monkeypatch):
    measure = suite.measure
    observed = []

    def only_dev(case):
        assert case.split == "dev"
        result = measure(case)
        observed.append(result)
        return result

    monkeypatch.setattr(suite, "measure", only_dev)
    report = suite.development()
    assert report["cases"] == len(observed) == report["eligible"] + sum(report["excluded"].values())
    assert report["false_certifications"] == 0
    assert report["eligible"] > 0
    assert report["scored"] == len(observed) - report["excluded"]["certification_control"]
    assert any(t.summary["gate"] == "gate1" for t in observed)
    for trial in observed:
        if trial.case.goal == "impossible":
            assert trial.summary["baseline"] is None
        if trial.case.texts:
            assert trial.summary["gate"] != "gate1"
        if trial.summary["excluded"] is None:
            assert trial.prompts["plain"] != trial.prompts["text"]
            assert '"risk_anchor_source":"cvar"' in trial.prompts["plain"]
            assert trial.summary["baseline"] == trial.correct[trial.baseline]
            assert trial.summary["gate"] == "fallback"


def test_wrong_certification_stops_experiment(monkeypatch):
    plan = suite.plan_routes

    def bad(state, *args, **kwargs):
        routes = plan(state, *args, **kwargs)
        routes[0].lethal_probability = 1
        return routes

    monkeypatch.setattr(suite, "plan_routes", bad)
    assert suite.development()["decision"] == "fix_certification"


def test_incomplete_search_never_changes_denominator(monkeypatch):
    def incomplete(state, *, max_routes, trace):
        trace.timed_out = True
        return []

    monkeypatch.setattr(suite, "plan_routes", incomplete)
    with pytest.raises(ValueError, match="incomplete search"):
        suite.development()
