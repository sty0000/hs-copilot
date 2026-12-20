from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Iterable, Sequence

import numpy as np

from app.core.contracts import ObservableFeatureVector
from app.game.risk_eval import PHI_DIMENSION, PHI_SCHEMA, observable_features
from app.game.engine import GameState


@dataclass(frozen=True, slots=True)
class ValuatorSample:
    """One card-agnostic supervised target for the CPU valuator."""

    features: ObservableFeatureVector
    target: float

    def __post_init__(self) -> None:
        if self.features.schema != PHI_SCHEMA or len(self.features.values) != PHI_DIMENSION:
            raise ValueError("features must use the current observable state schema")
        if isinstance(self.target, bool) or not isinstance(self.target, (int, float)) or not math.isfinite(float(self.target)):
            raise ValueError("target must be a finite number")


@dataclass(frozen=True, slots=True)
class CpuValuator:
    """Lightweight linear value estimator with a deterministic heuristic fallback."""

    weights: tuple[float, ...] | None = None
    bias: float = 0.0

    def __post_init__(self) -> None:
        if isinstance(self.bias, bool) or not isinstance(self.bias, (int, float)) or not math.isfinite(float(self.bias)):
            raise ValueError("bias must be finite")
        if self.weights is not None:
            weights = tuple(self.weights)
            if len(weights) != PHI_DIMENSION:
                raise ValueError(f"weights must contain {PHI_DIMENSION} values")
            if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) for value in weights):
                raise ValueError("weights must be finite")
            object.__setattr__(self, "weights", tuple(float(value) for value in weights))

    @property
    def fitted(self) -> bool:
        return self.weights is not None

    def predict_features(self, features: ObservableFeatureVector) -> float:
        if features.schema != PHI_SCHEMA or len(features.values) != PHI_DIMENSION:
            raise ValueError("features must use the current observable state schema")
        if self.weights is None:
            # Stable public-state heuristic: health, board pressure and direct damage.
            values = features.values
            return (values[3] - values[4]) + 0.35 * values[13] + 0.15 * values[21]
        return float(self.bias) + sum(weight * value for weight, value in zip(self.weights, features.values, strict=True))

    def predict(self, state: GameState) -> float:
        return self.predict_features(observable_features(state))

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": PHI_SCHEMA,
            "weights": None if self.weights is None else list(self.weights),
            "bias": float(self.bias),
            "fitted": self.fitted,
        }


def samples_from_telemetry(rows: Iterable[dict[str, object]]) -> tuple[ValuatorSample, ...]:
    """Convert only numeric, card-agnostic trajectory fields into supervised samples."""
    samples = []
    for row in rows:
        if not isinstance(row, dict):
            raise TypeError("telemetry rows must be objects")
        values = row.get("phi_30d")
        target = row.get("outcome_z")
        if not isinstance(values, list):
            raise ValueError("telemetry rows must contain phi_30d lists")
        samples.append(ValuatorSample(ObservableFeatureVector(PHI_SCHEMA, tuple(values)), target))
    return tuple(samples)


def fit_cpu_valuator(
    samples: Sequence[ValuatorSample],
    *,
    l2: float = 0.01,
    learning_rate: float = 0.1,
    epochs: int = 200,
) -> CpuValuator:
    """Fit a deterministic ridge-style linear model; empty or degenerate data falls back."""
    if isinstance(l2, bool) or not isinstance(l2, (int, float)) or not math.isfinite(float(l2)) or l2 < 0:
        raise ValueError("l2 must be finite and non-negative")
    if isinstance(learning_rate, bool) or not isinstance(learning_rate, (int, float)) or not math.isfinite(float(learning_rate)) or learning_rate <= 0:
        raise ValueError("learning_rate must be finite and positive")
    if isinstance(epochs, bool) or not isinstance(epochs, int) or epochs < 1:
        raise ValueError("epochs must be a positive integer")
    copied = tuple(samples)
    if any(not isinstance(sample, ValuatorSample) for sample in copied):
        raise TypeError("samples must contain ValuatorSample values")
    if len(copied) < 2 or len({float(sample.target) for sample in copied}) < 2:
        return CpuValuator()

    matrix = np.asarray([sample.features.values for sample in copied], dtype=float)
    targets = np.asarray([float(sample.target) for sample in copied], dtype=float)
    weights = np.zeros(PHI_DIMENSION, dtype=float)
    bias = 0.0
    for epoch in range(epochs):
        predictions = matrix @ weights + bias
        error = predictions - targets
        rate = float(learning_rate) / math.sqrt(1.0 + epoch / 100.0)
        weights -= rate * ((matrix.T @ error) / len(copied) + float(l2) * weights)
        bias -= rate * float(error.mean())
    return CpuValuator(tuple(weights.tolist()), float(bias))
