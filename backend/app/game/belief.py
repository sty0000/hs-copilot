from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence


EPSILON_MIN = 0.01
EPSILON_MAX = 0.05
DEFAULT_OUTLIER_BACKGROUND = 1e-6


@dataclass(frozen=True, slots=True)
class DeckPrototype:
    name: str
    cards: Mapping[str, float]
    prior: float = 1.0


@dataclass(frozen=True, slots=True)
class Observation:
    card_id: str
    is_created: bool = False


@dataclass(frozen=True, slots=True)
class BeliefState:
    posterior: Mapping[str, float]
    deck_size: float
    deck_observations: tuple[str, ...]


@dataclass(slots=True)
class HierarchicalBelief:
    prototypes: tuple[DeckPrototype, ...]
    epsilon: float
    outlier_background: float = DEFAULT_OUTLIER_BACKGROUND
    observed: list[str] = field(default_factory=list)
    created_observed: list[str] = field(default_factory=list)
    deck_size: float = 30.0

    def __post_init__(self) -> None:
        if not self.prototypes:
            raise ValueError("prototypes must not be empty")
        if not EPSILON_MIN <= self.epsilon <= EPSILON_MAX:
            raise ValueError(f"epsilon must be in [{EPSILON_MIN}, {EPSILON_MAX}]")
        if not self.outlier_background > 0:
            raise ValueError("outlier_background must be positive")
        if not self.deck_size >= 0:
            raise ValueError("deck_size must be non-negative")

    def observe(self, observation: Observation) -> BeliefState:
        if observation.is_created:
            self.created_observed.append(observation.card_id)
        else:
            self.observed.append(observation.card_id)
            self.deck_size = max(0.0, self.deck_size - 1.0)
        return self.state()

    def state(self) -> BeliefState:
        return BeliefState(self.posterior(), self.deck_size, tuple(self.observed))

    def posterior(self) -> dict[str, float]:
        log_weights: list[tuple[str, float]] = []
        for prototype in self.prototypes:
            if prototype.prior <= 0:
                raise ValueError("prototype priors must be positive")
            total = sum(max(0.0, copies) for copies in prototype.cards.values())
            if total <= 0:
                raise ValueError("prototype card counts must have positive total")
            log_likelihood = math.log(prototype.prior)
            for card_id in self.observed:
                probability = max(0.0, prototype.cards.get(card_id, 0.0)) / total
                likelihood = (1.0 - self.epsilon) * probability + self.epsilon * self.outlier_background
                log_likelihood += math.log(likelihood)
            log_weights.append((prototype.name, log_likelihood))
        normalizer = _logsumexp(weight for _, weight in log_weights)
        return {name: math.exp(weight - normalizer) for name, weight in log_weights}


def _logsumexp(values: Iterable[float]) -> float:
    values = tuple(values)
    if not values:
        raise ValueError("values must not be empty")
    maximum = max(values)
    return maximum + math.log(sum(math.exp(value - maximum) for value in values))


def hypergeometric_draw_probability(
    remaining_copies: float,
    deck_size: float,
    draws: int = 1,
) -> float:
    """P(draw >= 1 target); supports fuzzy fractional copies by linear interpolation."""
    if deck_size <= 0 or draws <= 0 or remaining_copies <= 0:
        return 0.0
    deck_count = int(round(deck_size))
    if not math.isclose(deck_size, deck_count):
        raise ValueError("deck_size must be an integer")
    draws = min(draws, deck_count)
    copies = min(float(deck_count), remaining_copies)
    lower = math.floor(copies)
    upper = math.ceil(copies)
    return _hypergeom_integer(lower, deck_count, draws) if lower == upper else (
        (upper - copies) * _hypergeom_integer(lower, deck_count, draws)
        + (copies - lower) * _hypergeom_integer(upper, deck_count, draws)
    )


def _hypergeom_integer(copies: int, deck_size: int, draws: int) -> float:
    if copies <= 0:
        return 0.0
    misses = deck_size - copies
    if draws > misses:
        return 1.0
    return 1.0 - math.comb(misses, draws) / math.comb(deck_size, draws)


def mulligan_odds(copies: float, deck_size: float, opening_hand: int = 3, replacements: int | None = None) -> float:
    """Exact sequential mulligan probability under the chosen replacement count."""
    if opening_hand < 0:
        raise ValueError("opening_hand must be non-negative")
    replacements = opening_hand if replacements is None else replacements
    if not 0 <= replacements <= opening_hand:
        raise ValueError("replacements must be between zero and opening_hand")
    opening_hit = hypergeometric_draw_probability(copies, deck_size, opening_hand)
    if opening_hit >= 1.0 or replacements == 0:
        return opening_hit
    # Conditional misses leave a deck without the opening hand; replacements are draws from it.
    miss_opening = 1.0 - opening_hit
    miss_then_replace = 1.0 - hypergeometric_draw_probability(copies, deck_size - opening_hand, replacements)
    return 1.0 - miss_opening * miss_then_replace


@dataclass(frozen=True, slots=True)
class DrawRiskPrediction:
    probability: float
    q: float
    negative_evidence: float


@dataclass(slots=True)
class DrawRiskHMM:
    """Two-state belief filter for a threatening draw event."""

    q_max: float = 0.85
    hidden_state: tuple[float, float] = (0.5, 0.5)

    def __post_init__(self) -> None:
        if not 0 < self.q_max <= 0.85:
            raise ValueError("q_max must be in (0, 0.85]")
        if len(self.hidden_state) != 2 or any(probability < 0 for probability in self.hidden_state):
            raise ValueError("hidden_state must contain two non-negative probabilities")
        total = sum(self.hidden_state)
        if total <= 0:
            raise ValueError("hidden_state must have positive mass")
        self.hidden_state = (self.hidden_state[0] / total, self.hidden_state[1] / total)

    def predict_draw(self, prior_prob: float, hazard_rate: float) -> float:
        """Predict the threatening-draw probability before a negative observation."""
        if not 0 <= prior_prob <= 1:
            raise ValueError("prior_prob must be in [0, 1]")
        if not 0 <= hazard_rate <= 1:
            raise ValueError("hazard_rate must be in [0, 1]")
        probability = prior_prob + (1.0 - prior_prob) * hazard_rate
        self.hidden_state = (1.0 - probability, probability)
        return probability

    def update_negative(self, prior_prob: float, q: float | None = None) -> float:
        """Condition a threatening-draw belief on negative behavioural evidence."""
        if not 0 <= prior_prob <= 1:
            raise ValueError("prior_prob must be in [0, 1]")
        q = self.q_max if q is None else q
        if not 0 <= q <= self.q_max:
            raise ValueError("q must be in [0, q_max]")
        numerator = prior_prob * (1.0 - q)
        posterior = numerator / (numerator + 1.0 - prior_prob)
        self.hidden_state = (1.0 - posterior, posterior)
        return posterior

    def predict(
        self,
        base_draw_probability: float,
        turn: int,
        negative_behavior: bool = False,
        q: float | None = None,
    ) -> DrawRiskPrediction:
        """Compatibility wrapper: optional negative update followed by one-step draw prediction."""
        if turn < 0:
            raise ValueError("turn must be non-negative")
        q = self.q_max if q is None else q
        prior = self.hidden_state[1]
        negative_evidence = q if negative_behavior else 0.0
        if negative_behavior:
            prior = self.update_negative(prior, q)
        probability = self.predict_draw(prior, base_draw_probability)
        return DrawRiskPrediction(probability, q, negative_evidence)
