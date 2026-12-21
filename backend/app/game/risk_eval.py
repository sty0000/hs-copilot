from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Mapping, Sequence

from app.core.contracts import ObservableFeatureVector

from .engine import GameState


PHI_DIMENSION = 30
PHI_SCHEMA = "observable-state-cvar-v1"


def observable_features(state: GameState) -> ObservableFeatureVector:
    """Return the stable, card-agnostic feature contract used by CPU value models."""
    return ObservableFeatureVector(PHI_SCHEMA, phi(state))


def phi(state: GameState) -> tuple[float, ...]:
    """Fixed-size, observable state features for linear value evaluation."""
    own_attack = sum(card.attack for card in state.board)
    enemy_attack = sum(card.attack for card in state.opponent_board)
    own_health = sum(card.health for card in state.board)
    enemy_health = sum(card.health for card in state.opponent_board)
    own_taunts = sum(card.taunt for card in state.board)
    enemy_taunts = sum(card.taunt for card in state.opponent_board)
    own_shields = sum("Divine Shield" in card.tags for card in state.board)
    enemy_shields = sum("Divine Shield" in card.tags for card in state.opponent_board)
    own_charge = sum("Charge" in card.tags for card in state.hand)
    direct_damage = sum(max(card.damage, card.attack, 0) for card in state.hand if "direct_damage" in card.effects)
    values = (
        1.0, state.turn / 10, state.mana / 10, state.hero_health / 30, state.opponent_health / 30,
        (state.hero_health - state.opponent_health) / 30, len(state.hand) / 10, len(state.board) / 7,
        len(state.opponent_board) / 7, state.deck_size / 30, state.opponent_deck_size / 30,
        own_attack / 30, enemy_attack / 30, (own_attack - enemy_attack) / 30,
        own_health / 35, enemy_health / 35, own_taunts / 7, enemy_taunts / 7,
        own_shields / 7, enemy_shields / 7, own_charge / 10, direct_damage / 30,
        state.my_hero_attack / 10, state.opponent_hero_attack / 10, state.fatigue / 10,
        float(state.current_player == "me"), float(state.game_over), len(state.secrets) / 5,
        len(state.played_cards) / 30, sum(card.spell_damage for card in state.board) / 10,
    )
    assert len(values) == PHI_DIMENSION
    return values


@dataclass(frozen=True, slots=True)
class LinearValue:
    theta: tuple[float, ...]
    bias: float = 0.0

    def __post_init__(self) -> None:
        if len(self.theta) != PHI_DIMENSION:
            raise ValueError(f"theta must have {PHI_DIMENSION} coefficients")

    def __call__(self, state: GameState) -> float:
        return self.bias + sum(weight * feature for weight, feature in zip(self.theta, phi(state), strict=True))


@dataclass(frozen=True, slots=True)
class RiskEvaluation:
    value: float
    cvar: float
    beta: float
    j_risk: float


def lower_tail_cvar(
    outcomes: Sequence[tuple[float, float]],
    alpha: float = 0.25,
) -> float:
    """Exact lower-tail CVaR of weighted discrete outcomes."""
    if not outcomes:
        raise ValueError("outcomes must not be empty")
    if not 0 < alpha <= 1:
        raise ValueError("alpha must be in (0, 1]")
    if any(probability < 0 for _, probability in outcomes):
        raise ValueError("outcome probabilities must be non-negative")
    probability_mass = sum(probability for _, probability in outcomes)
    if not math.isclose(probability_mass, 1.0, rel_tol=1e-9, abs_tol=1e-9):
        raise ValueError("outcome probabilities must sum to 1")

    remaining = alpha
    tail_total = 0.0
    for value, probability in sorted(outcomes, key=lambda outcome: outcome[0]):
        taken_mass = min(probability, remaining)
        tail_total += value * taken_mass
        remaining -= taken_mass
        if remaining <= 0:
            break
    return tail_total / alpha


def adaptive_beta(value_at_start: float, beta_max: float, kappa: float, tau_lead: float) -> float:
    if not 0 <= beta_max <= 1:
        raise ValueError("beta_max must be in [0, 1] for a convex risk blend")
    if kappa <= 0:
        raise ValueError("kappa must be positive")
    z = max(-60.0, min(60.0, kappa * (value_at_start - tau_lead)))
    return beta_max / (1.0 + math.exp(-z))


def evaluate_risk(
    start: GameState,
    weighted_successors: Sequence[tuple[GameState, float]],
    value_model: LinearValue,
    beta_max: float,
    kappa: float,
    tau_lead: float,
    alpha: float = 0.25,
) -> RiskEvaluation:
    if not weighted_successors:
        raise ValueError("weighted_successors must not be empty")
    outcomes = [
        (value_model(successor), probability)
        for successor, probability in weighted_successors
    ]
    mean_value = sum(value * probability for value, probability in outcomes)
    cvar = lower_tail_cvar(outcomes, alpha)
    beta = adaptive_beta(value_model(start), beta_max, kappa, tau_lead)
    return RiskEvaluation(
        value=mean_value,
        cvar=cvar,
        beta=beta,
        j_risk=(1.0 - beta) * mean_value + beta * cvar,
    )
