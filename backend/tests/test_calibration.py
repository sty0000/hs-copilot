from __future__ import annotations

import json
import math

import pytest
from app.game import GameState
from app.game.risk_eval import LinearValue, PHI_DIMENSION, phi
from app.game.scenario_eval import _builtin_value_model, _default_value_model, load_calibrated_weights
from app.sandbox import run_batch
from app.training.calibration import (
    fit_texel,
    calibrate,
    sample_self_play,
    save_weights,
    search_ntbea,
)


def _synthetic_rows():
    rows = []
    for game in range(12):
        value = float(game % 2)
        features = [0.0] * PHI_DIMENSION
        features[5] = value
        for turn in (1, 2):
            rows.append({"match_id": f"g{game}", "turn": turn,
                         "phi_30d": features[:], "outcome_z": value})
    return rows


def test_sampling_and_fit_are_seed_reproducible_and_use_phi():
    first = sample_self_play(4, seed=17, max_turns=3)
    assert first == sample_self_play(4, seed=17, max_turns=3)
    assert all(len(row["phi_30d"]) == PHI_DIMENSION and isinstance(row["phi_30d"][0], float)
               for row in first)
    assert fit_texel(first, seed=17) == fit_texel(first, seed=17)


def test_real_sampling_produces_multiple_outcome_labels():
    rows = sample_self_play(50, seed=17, max_turns=10)
    assert len({row["outcome_z"] for row in rows}) >= 2
def test_fit_groups_matches_and_beats_zero_on_synthetic_validation():
    rows = _synthetic_rows()
    fit = fit_texel(rows, seed=5, l2=0.01, learning_rate=0.2, epochs=1000)
    metrics = fit["metrics"]
    assert set(metrics["train_match_ids"]).isdisjoint(metrics["val_match_ids"])
    assert math.isfinite(fit["theta"][5])
    assert metrics["val"]["log_loss"] <= metrics["val_zero_baseline"]["log_loss"]
    assert "val_default_baseline" in metrics


def test_empty_single_label_and_two_game_bounds():
    assert fit_texel([], seed=0)["metrics"]["val"]["log_loss"] == 0.0
    rows = sample_self_play(2, seed=2, max_turns=1)
    assert rows
    fit_texel(rows, seed=2)
    try:
        sample_self_play(51, seed=0, max_games=50)
    except ValueError:
        pass
    else:
        raise AssertionError("sampling must enforce 50-game maximum")
    single = [{"match_id": "only", "turn": 1, "phi_30d": [0.0] * PHI_DIMENSION, "outcome_z": 1.0}]
    assert fit_texel(single)["theta"] == [0.0] * PHI_DIMENSION


def test_real_sampling_fit_and_search_smoke_and_default_weight_loader(tmp_path):
    rows = sample_self_play(3, seed=9, max_turns=2)
    fit = fit_texel(rows, seed=9)
    result = search_ntbea(
        value_model=LinearValue(tuple(fit["theta"])),
        match_seeds=(11, 12),
        seed=9,
        beta_max_values=(0.25, 0.5),
        kappa_values=(1.0,),
        tau_lead_values=(0.0,),
    )
    assert result["best"] in result["candidates"] and len(result["candidates"]) == 2
    assert result["best"]["matches"] == 4
    assert run_batch(games=2, max_turns=2)["games"] == 2
    assert load_calibrated_weights(tmp_path / "absent.json") == _builtin_value_model()
    output = tmp_path / "weights.json"
    output.write_text(json.dumps({"theta": [0.0] * PHI_DIMENSION}), encoding="utf-8")



def test_calibrate_sweeps_l2_with_a_shared_match_split():
    result = calibrate(
        4,
        seed=23,
        max_turns=2,
        l2_values=(1e-4, 1e-3, 1e-2),
        learning_rate=0.3,
        epochs=5,
        ntbea_match_seeds=(31, 32),
    )
    metrics = result["metrics"]
    sweep = metrics["l2_sweep"]
    assert [item["l2"] for item in sweep] == [1e-4, 1e-3, 1e-2]
    assert metrics["learning_rate"] == 0.3
    assert metrics["epochs"] == 5
    assert metrics["ntbea_best"]["matches"] == 4
    splits = [
        (item["metrics"]["train_match_ids"], item["metrics"]["val_match_ids"])
        for item in sweep
    ]
    assert all(train == splits[0][0] and val == splits[0][1] for train, val in splits)
    assert set(metrics["train_match_ids"]).isdisjoint(metrics["val_match_ids"])


def test_weight_protocol_rejects_invalid_values_and_existing_output(tmp_path):
    target = tmp_path / "weights.json"
    valid = {
        "theta": [0.0] * PHI_DIMENSION,
        "beta_max": 0.5,
        "kappa": 1.0,
        "tau_lead": 0.0,
        "seed": 1,
        "num_games": 2,
        "metrics": {
            "val": {"log_loss": 0.60, "brier": 0.20},
            "val_zero_baseline": {"log_loss": 0.70, "brier": 0.25},
            "val_default_baseline": {"log_loss": 0.65, "brier": 0.23},
        },
    }
    save_weights(valid, target)
    with pytest.raises(FileExistsError):
        save_weights(valid, target)
    invalid = {**valid, "theta": [float("nan")] * PHI_DIMENSION}
    with pytest.raises(ValueError):
        save_weights(invalid, tmp_path / "invalid.json")
    invalid_metrics = {
        **valid,
        "metrics": {
            **valid["metrics"],
            "val": {"log_loss": 0.65, "brier": 0.20},
        },
    }
    with pytest.raises(ValueError):
        save_weights(invalid_metrics, tmp_path / "ineligible.json")
    target.write_text(json.dumps({"theta": [True] * PHI_DIMENSION}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_calibrated_weights(target)



def test_default_value_model_keeps_calibration_opt_in():
    assert _default_value_model() == _builtin_value_model()
    with pytest.raises(ValueError):
        search_ntbea(value_model=LinearValue(tuple([0.0] * PHI_DIMENSION)), match_seeds=(), seed=1)


def test_save_weights_strips_bulky_lists(tmp_path):
    target = tmp_path / "compact.json"
    payload = {
        "theta": [0.0] * PHI_DIMENSION,
        "beta_max": 0.5,
        "kappa": 1.0,
        "tau_lead": 0.0,
        "seed": 1,
        "num_games": 2,
        "metrics": {
            "val": {"log_loss": 0.60, "brier": 0.20},
            "val_zero_baseline": {"log_loss": 0.70, "brier": 0.25},
            "val_default_baseline": {"log_loss": 0.65, "brier": 0.23},
            "train_match_ids": ["m1", "m2"],
            "val_match_ids": ["m3"],
            "l2_sweep": [{"l2": 0.01}],
        },
    }
    save_weights(payload, target)
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert "train_match_ids" not in saved["metrics"]
    assert "val_match_ids" not in saved["metrics"]
    assert "l2_sweep" not in saved["metrics"]
    assert saved["metrics"]["train_match_count"] == 2
    assert saved["metrics"]["val_match_count"] == 1
    assert load_calibrated_weights(target) == LinearValue(tuple([0.0] * PHI_DIMENSION))
