from __future__ import annotations

import json
import math
import random

import pytest
from app.game import GameState
from app.game.engine import Action, Card, apply_action, legal_actions
from app.game.risk_eval import LinearValue, PHI_DIMENSION, phi
from app.game.scenario_eval import _builtin_value_model, _default_value_model, load_calibrated_weights
from app.sandbox import run_batch, run_match
from app.sandbox.match import StrategyPolicy
from app.training.calibration import (
    AFTERSTATE_MASKED_INDICES,
    _opening_pair,
    calibrate,
    fit_texel,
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


def test_afterstate_samples_exactly_the_last_action_per_player_turn():
    # Independently evaluate the real decisions. A trailing forced pass is a no-op.
    expected = {}

    def record(player, strategy):
        policy = StrategyPolicy(strategy)

        def choose(state, legal):
            index = policy.choose_action(state, legal)
            expected[player, state.turn] = list(phi(apply_action(state, legal[index])))
            return index

        return choose

    left, right = _opening_pair("cal-41-0", random.Random(41 * 1_000_003))
    match = run_match(left, right, 3, record("A", "快攻"), record("B", "控场"), mini_hs=True)
    assert match.termination == "lethal"
    assert match.trajectory[-1]["phi_after_30d"] != match.trajectory[-1]["phi_30d"]

    turns = {}
    for step in match.trajectory:
        turns.setdefault((step["player"], step["turn"]), []).append(step)
    assert any(len(steps) > 1 for steps in turns.values())
    for steps in turns.values():
        assert [s["is_turn_end"] for s in steps] == [False] * (len(steps) - 1) + [True]

    rows = sample_self_play(1, seed=41, max_turns=3, epsilon=0, sample_mode="afterstate")
    assert len(rows) == len(turns) == match.action_turns
    for row in rows:
        assert row["outcome_z"] == float(row["player"] == match.winner)
    assert {(r["player"], r["turn"]): r["phi_30d"] for r in rows} == expected
    assert {key: steps[-1]["phi_after_30d"] for key, steps in turns.items()} == expected

    # The original sampler records policy calls, grouped by player, excluding forced passes.
    assert any(s["legal_action_count"] == 1 for s in match.trajectory)
    pre = sample_self_play(1, seed=41, max_turns=3, epsilon=0)
    assert pre == sample_self_play(1, seed=41, max_turns=3, epsilon=0, sample_mode="pre_action")
    assert [(r["player"], r["turn"], r["phi_30d"]) for r in pre] == [
        (p, s["turn"], s["phi_30d"]) for p in ("A", "B") for s in match.trajectory
        if s["player"] == p and s["legal_action_count"] > 1
    ]


def test_afterstate_action_cap_and_forced_pass_use_actor_view():
    left = GameState(mana=2, hero_power_cost=3, hand=[
        Card("m", "随从", cost=1, attack=3, health=2),
        Card("n", "随从", cost=1, attack=1, health=1),
    ])
    match = run_match(left, GameState(), max_turns=1, mini_hs=True, max_actions_per_turn=1)
    capped, forced = match.trajectory
    assert capped["action"]["kind"] == "play" and capped["is_turn_end"] is True
    left.deck_size -= 1  # Unknown draw at the start of A's turn.
    assert capped["phi_30d"] == list(phi(left))
    assert capped["phi_after_30d"] == list(phi(apply_action(left, Action("play", "m"))))
    assert forced["action"]["kind"] == "pass" and forced["is_turn_end"] is True
    assert forced["phi_after_30d"] == forced["phi_30d"]


def test_voluntary_pass_ends_turn_but_fatigue_before_acting_adds_no_step():
    def pass_turn(state, legal):
        return next(i for i, action in enumerate(legal) if action.kind == "pass")

    match = run_match(GameState(mana=2), GameState(hero_health=1, deck_size=0),
                      max_turns=1, policy_a=pass_turn, mini_hs=True)
    assert match.termination == "fatigue" and match.action_turns == 1
    step, = match.trajectory
    assert step["player"] == "A" and step["legal_action_count"] > 1
    assert step["is_turn_end"] is True and step["phi_after_30d"] == step["phi_30d"]


def test_single_action_afterstate_uses_the_computed_successor():
    left, right = _opening_pair("cal-41-0", random.Random(41 * 1_000_003))
    left.turn = left.mana = 1
    left.opponent_board = right.board
    options = legal_actions(left)
    action = options[StrategyPolicy("快攻").choose_action(left, options)]
    rows = sample_self_play(1, seed=41, max_turns=1, epsilon=0, mini_hs=False, sample_mode="afterstate")
    assert [r["player"] for r in rows] == ["A", "B"]
    assert rows[0]["phi_30d"] == list(phi(apply_action(left, action)))


def test_mask_removes_correlated_features_without_changing_other_gradients():
    assert AFTERSTATE_MASKED_INDICES == (1, 2, 25, 26)
    rows = _synthetic_rows()
    for row in rows:
        for index in AFTERSTATE_MASKED_INDICES:
            row["phi_30d"][index] = row["outcome_z"]
    unmasked = fit_texel(rows, epochs=10)["theta"]
    masked = fit_texel(rows, epochs=10, masked_indices=AFTERSTATE_MASKED_INDICES)["theta"]
    assert all(unmasked[i] > 0 and masked[i] == 0.0 for i in AFTERSTATE_MASKED_INDICES)
    assert masked == fit_texel(_synthetic_rows(), epochs=10)["theta"]
    assert masked[5] > 0


def test_calibrate_forwards_afterstate_and_mask():
    rows = sample_self_play(4, seed=41, max_turns=3, sample_mode="afterstate")
    expected = fit_texel(rows, seed=41, epochs=5, masked_indices=AFTERSTATE_MASKED_INDICES)
    result = calibrate(4, seed=41, max_turns=3, sample_mode="afterstate", epochs=5,
                       masked_indices=AFTERSTATE_MASKED_INDICES, ntbea_match_seeds=(31,))
    assert result["theta"] == expected["theta"]
    assert result["metrics"]["train_rows"] + result["metrics"]["val_rows"] == len(rows)


def test_afterstate_sampling_rejects_invalid_mode_and_mask():
    with pytest.raises(ValueError, match="sample_mode"):
        sample_self_play(1, seed=0, sample_mode="invalid")
    for index in (-1, PHI_DIMENSION, True, 1.5):
        with pytest.raises(ValueError, match="masked_indices"):
            fit_texel([], masked_indices=(index,))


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
