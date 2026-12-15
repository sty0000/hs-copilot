from __future__ import annotations

import itertools
import json
import math
import random

import numpy as np
from pathlib import Path
from typing import Any, Sequence

from app.game.engine import Card, GameState, apply_action
from app.game.risk_eval import LinearValue, PHI_DIMENSION, adaptive_beta, phi
from app.game.scenario_eval import _builtin_value_model
from app.sandbox.match import StrategyPolicy, run_match


# turn, remaining mana, current player and game-over flag in risk_eval.phi
AFTERSTATE_MASKED_INDICES = (1, 2, 25, 26)


def _sigmoid(value: float) -> float:
    value = max(-60.0, min(60.0, value))
    return 1.0 / (1.0 + math.exp(-value))


def _loss(rows: Sequence[dict[str, Any]], theta: Sequence[float]) -> dict[str, float]:
    if not rows:
        return {"log_loss": 0.0, "brier": 0.0}
    log_loss = brier = 0.0
    for row in rows:
        probability = min(1.0 - 1e-15, max(1e-15, _sigmoid(sum(a * b for a, b in zip(theta, row["phi_30d"], strict=True)))))
        target = float(row["outcome_z"])
        log_loss -= target * math.log(probability) + (1.0 - target) * math.log(1.0 - probability)
        brier += (probability - target) ** 2
    return {"log_loss": log_loss / len(rows), "brier": brier / len(rows)}


def group_outcome_labels(rows: Sequence[dict[str, Any]]) -> dict[str, tuple[float, ...]]:
    """Return the distinct action-player-view outcomes observed in each match."""
    grouped: dict[str, set[float]] = {}
    for row in rows:
        label = row["outcome_z"]
        if isinstance(label, bool) or label not in (0, 0.5, 1):
            raise ValueError("outcome_z must be 0, 0.5, or 1")
        grouped.setdefault(str(row["match_id"]), set()).add(float(label))
    return {match_id: tuple(sorted(labels)) for match_id, labels in grouped.items()}


def _group_split(rows: Sequence[dict[str, Any]], val_fraction: float, seed: int) -> tuple[list, list]:
    if not 0.0 < val_fraction < 1.0:
        raise ValueError("val_fraction must be in (0, 1)")
    groups = sorted({row["match_id"] for row in rows})
    if len(groups) < 2:
        return list(rows), []
    shuffled = list(groups)
    random.Random(seed).shuffle(shuffled)
    count = min(len(shuffled) - 1, max(1, round(len(shuffled) * val_fraction)))
    val_ids = set(shuffled[:count])
    return ([row for row in rows if row["match_id"] not in val_ids],
            [row for row in rows if row["match_id"] in val_ids])


def _validate_number(name: str, value: Any, *, minimum: float | None = None, maximum: float | None = None,
                     strict_minimum: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    number = float(value)
    if minimum is not None and (number <= minimum if strict_minimum else number < minimum):
        raise ValueError(f"{name} is out of range")
    if maximum is not None and number > maximum:
        raise ValueError(f"{name} is out of range")
    return number


def _validated_mask(masked_indices: Sequence[int]) -> list[int]:
    for index in masked_indices:
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < PHI_DIMENSION:
            raise ValueError(f"masked_indices must be integer indices in [0, {PHI_DIMENSION})")
    return sorted(set(masked_indices))


def fit_texel(rows: Sequence[dict[str, Any]], *, seed: int = 0, val_fraction: float = 0.2,
              l2: float = 0.01, learning_rate: float = 0.1, epochs: int = 500,
              masked_indices: Sequence[int] = ()) -> dict[str, Any]:
    """Fit regularized logistic values and evaluate match-disjoint groups."""
    masked = _validated_mask(masked_indices)
    _validate_number("l2", l2, minimum=0)
    _validate_number("learning_rate", learning_rate, minimum=0, strict_minimum=True)
    if isinstance(epochs, bool) or not isinstance(epochs, int) or epochs < 1:
        raise ValueError("epochs must be a positive integer")
    for row in rows:
        if len(row["phi_30d"]) != PHI_DIMENSION or row["outcome_z"] not in (0, 0.5, 1):
            raise ValueError("invalid calibration row")
    train, val = _group_split(rows, val_fraction, seed) if rows else ([], [])
    theta = [0.0] * PHI_DIMENSION
    if train and len({r["outcome_z"] for r in train}) > 1:
        feature_matrix = np.asarray([row["phi_30d"] for row in train], dtype=float)
        feature_matrix[:, masked] = 0.0
        targets = np.asarray([row["outcome_z"] for row in train], dtype=float)
        weights = np.zeros(PHI_DIMENSION, dtype=float)
        for epoch in range(epochs):
            logits = np.clip(feature_matrix @ weights, -60.0, 60.0)
            probabilities = 1.0 / (1.0 + np.exp(-logits))
            gradients = (feature_matrix.T @ (probabilities - targets)) / len(train) + float(l2) * weights
            gradients[masked] = 0.0
            rate = float(learning_rate) / math.sqrt(1.0 + epoch / 100.0)
            weights -= rate * gradients
        theta = weights.tolist()
    default_theta = _builtin_value_model().theta
    metrics = {
        "train": _loss(train, theta), "val": _loss(val, theta),
        "train_default_baseline": _loss(train, default_theta),
        "val_default_baseline": _loss(val, default_theta),
        "train_zero_baseline": _loss(train, [0.0] * PHI_DIMENSION),
        "val_zero_baseline": _loss(val, [0.0] * PHI_DIMENSION),
        "train_rows": len(train), "val_rows": len(val),
        "train_match_ids": sorted({r["match_id"] for r in train}),
        "val_match_ids": sorted({r["match_id"] for r in val}),
        "masked_indices": masked,
    }
    return {"theta": theta, "metrics": metrics}


class _RecordingPolicy:
    def __init__(self, strategy: str, epsilon: float, rng: random.Random, records: list | None):
        self.base = StrategyPolicy(strategy)
        self.epsilon = epsilon
        self.rng = rng
        self.records = records

    def choose_action(self, state, legal):
        if self.records is not None:
            self.records.append({"turn": state.turn, "phi_30d": list(phi(state))})
        if self.rng.random() < self.epsilon:
            return self.rng.randrange(len(legal))
        return self.base.choose_action(state, legal)


def sample_self_play(num_games: int, *, seed: int, max_turns: int = 10,
                     epsilon: float = 0.1, val_fraction: float = 0.2,
                     mini_hs: bool = True, max_games: int | None = None,
                     return_stats: bool = False,
                     sample_mode: str = "pre_action") -> list[dict[str, Any]] | dict[str, Any]:
    """Sample policy decisions or one final post-action state per acting player-turn."""
    if sample_mode not in ("pre_action", "afterstate"):
        raise ValueError("sample_mode must be 'pre_action' or 'afterstate'")
    if max_games is not None:
        if isinstance(max_games, bool) or not isinstance(max_games, int) or max_games < 1:
            raise ValueError("max_games must be a positive integer")
        if num_games > max_games:
            raise ValueError(f"num_games exceeds configured max_games={max_games}")
    if num_games < 1:
        raise ValueError("num_games must be at least 1")
    if max_turns < 1 or not 0.0 <= epsilon <= 1.0:
        raise ValueError("max_turns must be positive and epsilon in [0, 1]")
    rows = []
    stats = {"lethal": 0, "fatigue": 0, "truncated_draw": 0, "draw": 0}
    strategies = ("快攻", "控场", "节奏")
    for game in range(num_games):
        rng = random.Random(seed * 1_000_003 + game)
        match_id = f"cal-{seed}-{game}"
        records: list[list[dict[str, Any]]] = [[], []]
        policies = [
            _RecordingPolicy(strategies[(game + player) % len(strategies)], epsilon, rng,
                             records[player] if sample_mode == "pre_action" else None)
            for player in (0, 1)
        ]

        def opening_hand(player: str) -> list:
            templates = [("minion", 1, 2, 1, 0), ("minion", 2, 2, 3, 0), ("minion", 3, 4, 3, 0),
                         ("burn", 1, 0, 0, 2), ("burn", 2, 0, 0, 3), ("burn", 3, 0, 0, 4),
                         ("minion", 1, 1, 2, 0), ("burn", 1, 0, 0, 1)]
            selected = rng.sample(templates, 5)
            cards = []
            for index, (kind, cost, attack, health, damage) in enumerate(selected):
                is_burn = kind == "burn"
                cards.append(Card(card_id=f"{match_id}-{player}-{index}", name="直伤" if is_burn else "随从",
                                  cost=cost, attack=attack, health=health, damage=damage,
                                  effects={"direct_damage"} if is_burn else set(),
                                  card_type="SPELL" if is_burn else "MINION", can_attack=False))
            return cards

        left = GameState(match_id=match_id, turn=3, mana=3, hero_health=12, opponent_health=12,
                         hand=opening_hand("A"), board=[Card(f"{match_id}-A-board", "先手随从", attack=3, health=4)])
        right = GameState(match_id=match_id, turn=3, mana=3, hero_health=12, opponent_health=12,
                          hand=opening_hand("B"), board=[Card(f"{match_id}-B-board", "后手随从", attack=3, health=4)])
        result = run_match(left, right, max_turns=max_turns, policy_a=policies[0],
                           policy_b=policies[1], mini_hs=mini_hs)
        stats[result.termination] = stats.get(result.termination, 0) + 1
        if sample_mode == "afterstate":
            for step in result.trajectory:
                if step["is_turn_end"]:
                    player = 0 if step["player"] == "A" else 1
                    records[player].append({"turn": step["turn"], "phi_30d": step["phi_after_30d"]})
        for player, player_records in enumerate(records):
            score = 0.5 if result.winner == "draw" else float((result.winner == "A") == (player == 0))
            rows.extend({"match_id": match_id, "turn": item["turn"],
                         "player": "A" if player == 0 else "B",
                         "termination": result.termination,
                         "phi_30d": item["phi_30d"], "outcome_z": score}
                        for item in player_records)
    group_outcome_labels(rows)
    if return_stats:
        return {"rows": rows, "termination_counts": stats}
    return rows


class _RiskAwarePolicy:
    def __init__(self, model: LinearValue, beta_max: float, kappa: float, tau_lead: float):
        self.model, self.beta_max, self.kappa, self.tau_lead = model, beta_max, kappa, tau_lead
        self.fallback = StrategyPolicy("节奏")

    def choose_action(self, state, legal):
        if not legal:
            raise ValueError("no legal actions")
        beta = adaptive_beta(self.model(state), self.beta_max, self.kappa, self.tau_lead)
        def score(index):
            successor = apply_action(state, legal[index])
            mean = self.model(successor)
            # Explicit one-step safety estimate from exposed opponent board pressure.
            pressure = sum(max(0, card.attack) for card in successor.opponent_board) / 30.0
            safe_value = mean - pressure * max(0.0, 1.0 - successor.hero_health / 30.0)
            return (1.0 - beta) * mean + beta * safe_value, -index
        return max(range(len(legal)), key=score)


def _opening_pair(match_id: str, rng: random.Random) -> tuple[GameState, GameState]:
    templates = [("minion", 1, 2, 1, 0), ("minion", 2, 2, 3, 0), ("minion", 3, 4, 3, 0),
                 ("burn", 1, 0, 0, 2), ("burn", 2, 0, 0, 3), ("burn", 3, 0, 0, 4),
                 ("minion", 1, 1, 2, 0), ("burn", 1, 0, 0, 1)]
    def hand(side):
        cards = []
        for index, (kind, cost, attack, health, damage) in enumerate(rng.sample(templates, 5)):
            burn = kind == "burn"
            cards.append(Card(f"{match_id}-{side}-{index}", "直伤" if burn else "随从", cost=cost,
                              attack=attack, health=health, damage=damage,
                              effects={"direct_damage"} if burn else set(),
                              card_type="SPELL" if burn else "MINION", can_attack=False))
        return cards
    return (GameState(match_id=match_id, turn=3, mana=3, hero_health=12, opponent_health=12,
                      hand=hand("A"), board=[Card(f"{match_id}-A-board", "先手随从", attack=3, health=4)]),
            GameState(match_id=match_id, turn=3, mana=3, hero_health=12, opponent_health=12,
                      hand=hand("B"), board=[Card(f"{match_id}-B-board", "后手随从", attack=3, health=4)]))


def search_ntbea(*, value_model: LinearValue, match_seeds: Sequence[int], seed: int = 0,
                 beta_max_values: Sequence[float] = (0.25, 0.5, 0.75),
                 kappa_values: Sequence[float] = (0.5, 1.0, 2.0),
                 tau_lead_values: Sequence[float] = (-0.1, 0.0, 0.1),
                 max_turns: int = 10, mini_hs: bool = True) -> dict[str, Any]:
    """Evaluate risk-policy candidates on fixed-seed mirrored headless matches.

    The caller supplies the already selected value model, so evaluation cannot
    silently refit it with a different split or hyperparameter configuration.
    """
    seeds = list(match_seeds)
    if not seeds or any(isinstance(match_seed, bool) or not isinstance(match_seed, int) for match_seed in seeds):
        raise ValueError("match_seeds must be a non-empty sequence of integers")
    beta_values = [_validate_number("beta_max", x, minimum=0, maximum=1) for x in beta_max_values]
    kappa_values_checked = [_validate_number("kappa", x, minimum=0, strict_minimum=True) for x in kappa_values]
    tau_values = [_validate_number("tau_lead", x) for x in tau_lead_values]
    if not beta_values or not kappa_values_checked or not tau_values:
        raise ValueError("candidate parameter lists must not be empty")
    combos = list(itertools.product(beta_values, kappa_values_checked, tau_values))
    if len(combos) > 27:
        raise ValueError("at most 27 candidate combinations are allowed")
    candidates = []
    for beta, kappa, tau in combos:
        wins = draws = 0.0
        policy = _RiskAwarePolicy(value_model, beta, kappa, tau)
        for offset, match_seed in enumerate(seeds):
            match_id = f"ntbea-{seed}-{offset}-{match_seed}"
            opening_seed = seed * 1_000_003 + match_seed
            # Evaluate both seat assignments on the exact same seed-derived deck pair.
            left_a, right_a = _opening_pair(match_id, random.Random(opening_seed))
            first = run_match(
                left_a, right_a, max_turns=max_turns,
                policy_a=policy,
                policy_b=StrategyPolicy(("快攻", "控场", "节奏")[offset % 3]),
                mini_hs=mini_hs,
            )
            left_b, right_b = _opening_pair(match_id, random.Random(opening_seed))
            second = run_match(
                left_b, right_b, max_turns=max_turns,
                policy_a=StrategyPolicy(("快攻", "控场", "节奏")[offset % 3]),
                policy_b=policy,
                mini_hs=mini_hs,
            )
            wins += float(first.winner == "A") + float(second.winner == "B")
            draws += float(first.winner == "draw") + float(second.winner == "draw")
        played = len(seeds) * 2
        candidates.append({"beta_max": beta, "kappa": kappa, "tau_lead": tau,
                           "match_win_rate": (wins + 0.5 * draws) / played,
                           "decisive_rate": (played - draws) / played,
                           "draw_rate": draws / played, "matches": played})
    candidates.sort(key=lambda item: (-item["match_win_rate"], item["beta_max"], item["kappa"], item["tau_lead"]))
    return {"best": candidates[0], "candidates": candidates, "match_seeds": seeds}


def calibrate(num_games: int, *, seed: int, max_turns: int = 10, epsilon: float = 0.1,
              mini_hs: bool = True, max_games: int | None = None,
              l2_values: Sequence[float] = (0.01,), learning_rate: float = 0.1,
              epochs: int = 500, ntbea_match_seeds: Sequence[int] | None = None,
              sample_mode: str = "pre_action", masked_indices: Sequence[int] = ()) -> dict[str, Any]:
    """Fit a validation-selected value model and evaluate risk parameters.

    All L2 candidates share the same deterministic match-level validation split.
    NTBEA receives only the selected model and fixed evaluation seeds.
    """
    masked = _validated_mask(masked_indices)
    l2_candidates = [_validate_number("l2", value, minimum=0) for value in l2_values]
    if not l2_candidates:
        raise ValueError("l2_values must not be empty")
    _validate_number("learning_rate", learning_rate, minimum=0, strict_minimum=True)
    if isinstance(epochs, bool) or not isinstance(epochs, int) or epochs < 1:
        raise ValueError("epochs must be a positive integer")
    sampled = sample_self_play(num_games, seed=seed, max_turns=max_turns,
                               epsilon=epsilon, mini_hs=mini_hs,
                               max_games=max_games, sample_mode=sample_mode, return_stats=True)
    rows = sampled["rows"]
    fits = [
        {"l2": l2, **fit_texel(rows, seed=seed, l2=l2,
                                learning_rate=learning_rate, epochs=epochs,
                                masked_indices=masked)}
        for l2 in l2_candidates
    ]
    selected = min(
        fits,
        key=lambda item: (item["metrics"]["val"]["log_loss"], item["l2"]),
    )
    selected_model = LinearValue(tuple(selected["theta"]))
    seeds = list(ntbea_match_seeds) if ntbea_match_seeds is not None else list(range(seed, seed + 10))
    search = search_ntbea(
        value_model=selected_model,
        match_seeds=seeds,
        seed=seed,
        max_turns=max_turns,
        mini_hs=mini_hs,
    )
    sweep = [
        {"l2": item["l2"], "metrics": item["metrics"]}
        for item in fits
    ]
    return {"theta": selected["theta"], "beta_max": search["best"]["beta_max"],
            "kappa": search["best"]["kappa"], "tau_lead": search["best"]["tau_lead"],
            "seed": seed, "num_games": num_games,
            "metrics": {**selected["metrics"], "selected_l2": selected["l2"], "sample_mode": sample_mode,
                        "l2_sweep": sweep, "learning_rate": learning_rate,
                        "epochs": epochs, "ntbea_best": search["best"],
                        "ntbea_candidates": search["candidates"],
                        "ntbea_match_seeds": search["match_seeds"],
                        "termination_counts": sampled["termination_counts"]}}


def _passes_baselines(metrics: dict[str, Any]) -> bool:
    """Return whether validation strictly improves on both required baselines."""
    try:
        fitted = metrics["val"]
        zero = metrics["val_zero_baseline"]
        default = metrics["val_default_baseline"]
        for values in (fitted, zero, default):
            if not isinstance(values, dict):
                return False
            for name in ("log_loss", "brier"):
                value = values[name]
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                    return False
    except (KeyError, TypeError):
        return False
    return all(
        fitted[name] < zero[name] and fitted[name] < default[name]
        for name in ("log_loss", "brier")
    )


def save_weights(weights: dict[str, Any], path: str | Path) -> None:
    required = {"theta", "beta_max", "kappa", "tau_lead", "seed", "num_games", "metrics"}
    if not isinstance(weights, dict) or required - weights.keys():
        raise ValueError("weights do not follow calibration JSON protocol")
    theta = weights["theta"]
    if not isinstance(theta, list) or len(theta) != PHI_DIMENSION:
        raise ValueError("theta must be a list with the expected coefficient count")
    for value in theta:
        _validate_number("theta coefficient", value)
    _validate_number("beta_max", weights["beta_max"], minimum=0, maximum=1)
    _validate_number("kappa", weights["kappa"], minimum=0, strict_minimum=True)
    _validate_number("tau_lead", weights["tau_lead"])
    for name in ("seed", "num_games"):
        value = weights[name]
        if isinstance(value, bool) or not isinstance(value, int) or (name == "num_games" and value < 1):
            raise ValueError(f"{name} must be a valid integer")
    if not _passes_baselines(weights["metrics"]):
        raise ValueError("validation metrics must strictly improve on zero and default baselines")
    destination = Path(path)
    if destination.exists():
        raise FileExistsError(destination)
    raw_metrics = weights["metrics"]
    compact_metrics = {
        key: value
        for key, value in raw_metrics.items()
        if key not in {"train_match_ids", "val_match_ids", "l2_sweep", "ntbea_candidates"}
    }
    if "train_match_ids" in raw_metrics:
        compact_metrics["train_match_count"] = len(raw_metrics["train_match_ids"])
    if "val_match_ids" in raw_metrics:
        compact_metrics["val_match_count"] = len(raw_metrics["val_match_ids"])
    payload = {**weights, "metrics": compact_metrics}
    destination.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")


def load_calibrated_weights(path: str | Path) -> LinearValue:
    """Load calibrated coefficients, retaining the existing absent-file default."""
    source = Path(path)
    if not source.is_file():
        return _builtin_value_model()
    with source.open("r", encoding="utf-8") as handle:
        payload = json.load(handle, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(f"invalid JSON number {value}")))
    if not isinstance(payload, dict):
        raise ValueError("calibrated weights must be a JSON object")
    metrics = payload.get("metrics")
    if not isinstance(metrics, dict) or not _passes_baselines(metrics):
        raise ValueError("calibrated weights do not satisfy validation eligibility")
    theta = payload.get("theta")
    if not isinstance(theta, list) or len(theta) != PHI_DIMENSION:
        raise ValueError(f"calibrated theta must contain {PHI_DIMENSION} coefficients")
    values = [_validate_number("theta coefficient", value) for value in theta]
    return LinearValue(tuple(values))


__all__ = ["fit_texel", "sample_self_play", "search_ntbea", "calibrate", "save_weights",
           "load_calibrated_weights", "group_outcome_labels", "AFTERSTATE_MASKED_INDICES"]
