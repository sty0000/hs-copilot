"""Synthetic records for the offline archive reader, never model evidence."""

import json

import pytest

from hs_benchmark import holdout_replay as replay
from hs_benchmark.mechanism_suite import trials


SPLIT = "holdout-a"


@pytest.fixture(scope="module")
def eligible():
    return [t for t in trials(SPLIT) if t.summary["excluded"] is None]


def answer(index):
    return json.dumps({"choice_id": index, "play_around": False, "reason": "test"})


@pytest.fixture
def data(eligible):
    return {
        "split": SPLIT, "run_id": "run-a", "source": "authorized-local",
        "model": "small-4b", "model_sha256": "a" * 64, "protocol": dict(replay.PROTOCOL),
        "responses": [
            dict(case_id=t.case.case_id, arm=arm, prompt=prompt, status="complete",
                 text=answer(t.baseline), finish_reason="stop", status_code=200,
                 elapsed_ms=120, stale=False)
            for t in eligible for arm, prompt in t.prompts.items()
        ],
    }


def score(tmp_path, data, *, authorized=True):
    path = tmp_path / "archive.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    archive = replay.load_archive(path, SPLIT, authorized=authorized)
    return replay.evaluate(SPLIT, archive)


def flip(data, eligible, was_correct):
    trial = next(t for t in eligible if t.correct[t.baseline] == was_correct and len(set(t.correct)) > 1)
    row = next(r for r in data["responses"] if r["case_id"] == trial.case.case_id and r["arm"] == "text")
    row["text"] = answer(trial.correct.index(not was_correct))
    return row


def test_keeps_correct_baselines_and_counts_regressions(tmp_path, data, eligible):
    flip(data, eligible, True)
    flip(data, eligible, False)
    report = score(tmp_path, data)
    assert report["eligible"] == report["valid_pairs"] == len(report["attempts"]) == len(eligible)
    assert report["missing"] == 0
    result = report["full"]["text_vs_cvar"]
    assert result["gains"] == result["losses"] == 1
    assert result["delta"] == 0
    assert report["intersection"]["text_vs_cvar"] == result


def test_no_records_or_missing_arm_never_imply_timeout_or_full_gain(tmp_path, data, eligible):
    empty = replay.evaluate(SPLIT)
    assert empty["missing"] == 2 * len(eligible)
    assert empty["full"]["text_vs_cvar"]["delta"] is None
    assert empty["statuses"]["text"].get("timeout", 0) == 0
    data["responses"].pop()
    report = score(tmp_path, data)
    assert report["missing"] == report["statuses"]["text"]["missing"] == 1
    assert report["valid_pairs"] == len(eligible) - 1
    assert report["intersection"]["text_vs_cvar"]["delta"] == 0
    assert all(report["full"]["text_vs_cvar"][k] is None for k in ("gains", "losses", "delta"))


@pytest.mark.parametrize("status", ["timeout", "error", "stale", "truncated", "invalid_schema"])
def test_invalid_text_arm_falls_back_only_for_full_comparison(tmp_path, data, eligible, status):
    row = flip(data, eligible, False)
    flip(data, eligible, True)
    if status in {"timeout", "error"}:
        row.update(status=status, status_code=None, finish_reason=None, text="")
        if status == "timeout":
            row["elapsed_ms"] = 5500
    elif status == "stale":
        row["stale"] = True
    elif status == "truncated":
        row["finish_reason"] = "length"
    else:
        row["text"] = answer(999)
    report = score(tmp_path, data)
    assert report["valid_pairs"] == len(eligible) - 1
    assert report["statuses"]["text"][status] == 1
    assert report["missing"] == 0
    assert report["full"]["text_vs_cvar"]["delta"] == pytest.approx(-1 / len(eligible))
    assert report["intersection"]["text_vs_cvar"]["delta"] == pytest.approx(-1 / (len(eligible) - 1))


def test_complete_records_without_any_valid_pair_do_not_measure_gain(tmp_path, data):
    for row in data["responses"]:
        if row["arm"] == "plain":
            row.update(status="timeout", status_code=None, finish_reason=None, text="", stale=None, elapsed_ms=None)
    report = score(tmp_path, data)
    assert report["missing"] == report["valid_pairs"] == 0
    assert report["full"]["text_vs_cvar"]["delta"] is None


def test_latency_budget_and_unknown_telemetry(tmp_path, data, eligible):
    row = flip(data, eligible, False)
    row.update(elapsed_ms=5501)
    assert score(tmp_path, data)["statuses"]["text"]["timeout"] == 1
    for duration in (5500, None):
        row.update(elapsed_ms=duration, stale=None)
        actual = score(tmp_path, data)
        assert actual["full"]["text_vs_cvar"]["gains"] == 1
        attempt = next(r for r in actual["attempts"] if r["case_id"] == row["case_id"])
        assert attempt["text"]["elapsed_ms"] == duration
        assert attempt["text"]["stale"] is None


def test_requests_match_inputs_without_labels_or_outcomes(data):
    batch = replay.requests(SPLIT)
    assert set(batch) == {"split", "protocol", "requests"}
    assert batch["requests"] == [
        {key: r[key] for key in ("case_id", "arm", "prompt")} for r in data["responses"]
    ]


def test_duplicate_json_key_is_not_last_write_wins(tmp_path, data):
    path = tmp_path / "dupe.json"
    path.write_bytes(('{"split":"holdout-b",' + json.dumps(data)[1:]).encode())
    with pytest.raises(ValueError, match="duplicate"):
        replay.load_archive(path, SPLIT, authorized=True)


@pytest.mark.parametrize("bad", ["unauthorized", "model", "source", "protocol", "split", "duplicate", "prompt", "outside"])
def test_rejects_untrusted_or_unpaired_records(tmp_path, data, bad):
    rows = data["responses"]
    if bad == "model":
        data["model"] = "mock-local"
    elif bad == "source":
        data["source"] = "synthetic"
    elif bad == "protocol":
        data["protocol"]["temperature"] = 1
    elif bad == "split":
        data["split"] = "holdout-b"
    elif bad == "duplicate":
        rows.append(rows[0])
    elif bad == "prompt":
        rows[0]["prompt"] = rows[1]["prompt"]
    elif bad == "outside":
        rows[0]["case_id"] = "d01"
    with pytest.raises(ValueError):
        score(tmp_path, data, authorized=bad != "unauthorized")
