from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Iterable, Sequence

from app.llm.ranking import RiskAnchors, anchors_from_risk_evaluation

from .belief import DeckPrototype, HierarchicalBelief, hypergeometric_draw_probability
from .bayesian_threats import ThreatMatrix
from .engine import Card, GameState, Route, replay_turn
from .risk_eval import LinearValue, PHI_DIMENSION, evaluate_risk


_DEFAULT_TOP_N = 3
_DEFAULT_PROTOTYPES = (
    DeckPrototype("pressure", {"FACE_DAMAGE": 4, "CLEAR": 1, "DEVELOP": 3, "OTHER": 22}, 0.5),
    DeckPrototype("control", {"FACE_DAMAGE": 1, "CLEAR": 4, "DEVELOP": 2, "OTHER": 23}, 0.5),
)


def _default_belief(state: GameState) -> HierarchicalBelief:
    return HierarchicalBelief(
        _DEFAULT_PROTOTYPES,
        epsilon=0.02,
        deck_size=float(state.opponent_deck_size),
    )


def _belief_for_state(belief: HierarchicalBelief, state: GameState) -> HierarchicalBelief:
    """Synchronize deck size without treating ambiguous played cards as opponent evidence."""
    return HierarchicalBelief(
        prototypes=belief.prototypes,
        epsilon=belief.epsilon,
        outlier_background=belief.outlier_background,
        observed=list(belief.observed),
        created_observed=list(belief.created_observed),
        deck_size=float(state.opponent_deck_size),
    )


def _apply_route(state: GameState, route: Route) -> GameState:
    # A hold anchor has no actions. Otherwise score only an executable turn.
    if not route.actions:
        return state
    result = replay_turn(state, route.actions)
    if result is None:
        raise ValueError("risk route must be executable in a single turn")
    return result


def _remaining_category_counts(
    prototype: DeckPrototype,
    observed: Sequence[str],
    deck_size: int,
) -> dict[str, float]:
    """Estimate remaining category counts after explicit deck observations.

    Unobserved cards removed since the prototype was defined are treated as a
    random sample from that prototype; recognized category observations are
    subtracted before scaling the remaining pool to the current deck size.
    """
    counts = {key: max(0.0, float(value)) for key, value in prototype.cards.items()}
    initial_total = sum(counts.values())
    if initial_total <= 0:
        return {key: 0.0 for key in counts}

    observed_counts = {key: 0 for key in counts}
    for card_id in observed:
        if card_id in observed_counts:
            observed_counts[card_id] += 1
    for key, count in observed_counts.items():
        counts[key] = max(0.0, counts[key] - count)

    # Unrecognized observations are treated as random removals from the unobserved pool.
    # Their impact is captured by scaling to the current deck size below.
    known_total = sum(observed_counts.values())
    unobserved_pool = max(0.0, initial_total - known_total)
    if unobserved_pool <= 0:
        return {key: 0.0 for key in counts}
    remaining_fraction = min(1.0, max(0.0, deck_size / unobserved_pool))
    return {key: count * remaining_fraction for key, count in counts.items()}


def _event_successor(state: GameState, event: str) -> GameState:
    """Apply one deterministic opponent-response event to an after-route state."""
    result = state.copy()
    if event == "clear":
        result.board = []
    elif event == "face":
        absorbed = min(5, result.hero_armor)
        result.hero_armor -= absorbed
        result.hero_health = max(0, result.hero_health - (5 - absorbed))
    elif event == "develop" and len(result.opponent_board) < 7:
        result.opponent_board.append(
            Card("scenario-threat", "威胁", attack=4, health=4, can_attack=False)
        )
    return result


def _normalise(items: Iterable[tuple[GameState, float]]) -> list[tuple[GameState, float]]:
    positive = [(state, float(weight)) for state, weight in items if weight > 0]
    if not positive:
        raise ValueError("scenario construction produced no positive probability")
    total = sum(weight for _, weight in positive)
    return [(state, weight / total) for state, weight in positive]


def _merge_equivalent_states(
    items: Iterable[tuple[GameState, float]],
) -> list[tuple[GameState, float]]:
    """Combine archetype/event paths that lead to the same full game state."""
    merged: list[tuple[GameState, float]] = []
    for state, weight in items:
        for index, (existing, existing_weight) in enumerate(merged):
            if existing == state:
                merged[index] = (existing, existing_weight + weight)
                break
        else:
            merged.append((state, weight))
    return merged


def _severity(state: GameState, value_model: LinearValue | None = None) -> float | tuple[int, int, int]:
    """Order scenarios from worst to safest; lower means a worse outcome."""
    if value_model is not None:
        return float(value_model(state))
    return (
        state.hero_health,
        len(state.board),
        -sum(card.attack for card in state.opponent_board),
    )


def build_weighted_successors(
    state: GameState,
    route: Route,
    belief: HierarchicalBelief | None,
    *,
    value_model: LinearValue | None = None,
    top_n_archetypes: int = _DEFAULT_TOP_N,
    max_scenarios: int = 12,
    threat_matrix: ThreatMatrix | None = None,
) -> list[tuple[GameState, float]]:
    """Build finite, mutually exclusive opponent-response scenarios from deck belief.

    If pruning is necessary, retain the most likely trunk and the worst scenario under
    the selected value model (or the explicit deterministic safety ordering).
    """
    if top_n_archetypes < 1 or max_scenarios < 1:
        raise ValueError("top_n_archetypes and max_scenarios must be positive")
    after_route = _apply_route(state, route)
    if after_route.game_over or min(after_route.hero_health, after_route.opponent_health) <= 0:
        return [(after_route, 1.0)]

    if threat_matrix is not None:
        weights = {e.threat: e.probability for e in threat_matrix.estimates}
        if (set(weights) != {"face", "clear", "develop", "none"}
                or not math.isclose(sum(weights.values()), 1.0)
                or any(e.horizon_turns != 1 for e in threat_matrix.estimates)):
            raise ValueError("expected mutually exclusive one-draw categories")
        if after_route.opponent_deck_size <= 0:
            return [(after_route, 1.0)]
        projected = []
        for event, weight in weights.items():
            successor = _event_successor(after_route, event)
            projected.append((successor, weight))
        return _limit_scenarios(projected, max_scenarios, value_model)

    events = _belief_events(state, belief, top_n_archetypes)
    if not events:
        return [(after_route, 1.0)]
    scenarios = [(_event_successor(after_route, event), weight) for event, weight in events]
    return _limit_scenarios(scenarios, max_scenarios, value_model)


def _belief_events(
    state: GameState, belief: HierarchicalBelief | None, top_n_archetypes: int,
) -> list[tuple[str, float]]:
    """Keep each archetype's ordered paths until the caller chooses what to merge."""
    active_belief = _belief_for_state(belief or _default_belief(state), state)
    posterior = sorted(
        active_belief.posterior().items(),
        key=lambda item: (-item[1], item[0]),
    )[:top_n_archetypes]
    posterior_total = sum(weight for _, weight in posterior)
    if posterior_total <= 0:
        return []

    prototypes = {prototype.name: prototype for prototype in active_belief.prototypes}
    events: list[tuple[str, float]] = []
    deck_size = int(round(active_belief.deck_size))
    if deck_size <= 0:
        return []
    for name, archetype_weight in posterior:
        prototype = prototypes[name]
        category_counts = _remaining_category_counts(prototype, active_belief.observed, deck_size)
        event_weights = {
            "clear": hypergeometric_draw_probability(category_counts.get("CLEAR", 0), deck_size),
            "face": hypergeometric_draw_probability(category_counts.get("FACE_DAMAGE", 0), deck_size),
            "develop": hypergeometric_draw_probability(category_counts.get("DEVELOP", 0), deck_size),
        }
        event_total = sum(event_weights.values())
        event_weights["none"] = max(0.0, 1.0 - event_total)
        archetype_weight /= posterior_total
        events.extend((event, archetype_weight * weight) for event, weight in event_weights.items())
    return events


def prior_event_probabilities(state: GameState) -> dict[str, float]:
    """Default CVaR one-draw probabilities before equivalent board outcomes merge."""
    weights: dict[str, float] = {}
    for event, weight in _belief_events(state, None, _DEFAULT_TOP_N):
        weights[event] = weights.get(event, 0.0) + weight
    total = sum(weights.values())
    return {event: weight / total for event, weight in weights.items()}


def _limit_scenarios(scenarios, max_scenarios, value_model):
    scenarios = _merge_equivalent_states(scenarios)
    scenarios = _normalise(scenarios)
    if len(scenarios) > max_scenarios:
        likely_indices = sorted(
            range(len(scenarios)), key=lambda index: scenarios[index][1], reverse=True
        )
        worst_index = min(
            range(len(scenarios)),
            key=lambda index: _severity(scenarios[index][0], value_model),
        )
        kept_indices = likely_indices[:max_scenarios]
        if worst_index not in kept_indices:
            kept_indices[-1] = worst_index
        dropped_mass = sum(
            weight for index, (_, weight) in enumerate(scenarios)
            if index not in kept_indices
        )
        kept = [scenarios[index] for index in kept_indices]
        kept = [
            (scenario, weight + dropped_mass if index == worst_index else weight)
            for index, (scenario, weight) in zip(kept_indices, kept, strict=True)
        ]
        scenarios = kept
    return scenarios



def _builtin_value_model() -> LinearValue:
    theta = [0.0] * PHI_DIMENSION
    theta[3] = 2.5
    theta[4] = -2.5
    theta[13] = 1.2
    theta[6] = 0.2
    return LinearValue(tuple(theta))


def _default_value_model() -> LinearValue:
    """Return the stable built-in model; calibration is opt-in via its loader."""
    return _builtin_value_model()


def load_calibrated_weights(path: str | Path) -> LinearValue:
    """Load finite calibrated coefficients only when validation eligibility is recorded."""
    source = Path(path)
    if not source.is_file():
        return _builtin_value_model()
    with source.open("r", encoding="utf-8") as handle:
        payload = json.load(
            handle,
            parse_constant=lambda value: (_ for _ in ()).throw(
                ValueError(f"invalid JSON number {value}")
            ),
        )
    if not isinstance(payload, dict):
        raise ValueError("calibrated weights must be a JSON object")
    metrics = payload.get("metrics")
    if not isinstance(metrics, dict):
        raise ValueError("calibrated weights must include validation metrics")
    try:
        fitted = metrics["val"]
        zero = metrics["val_zero_baseline"]
        default = metrics["val_default_baseline"]
        for values in (fitted, zero, default):
            if not isinstance(values, dict):
                raise ValueError
            for name in ("log_loss", "brier"):
                value = values[name]
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                    raise ValueError
        eligible = all(
            fitted[name] < zero[name] and fitted[name] < default[name]
            for name in ("log_loss", "brier")
        )
    except (KeyError, TypeError, ValueError):
        eligible = False
    if not eligible:
        raise ValueError("calibrated weights do not satisfy validation eligibility")
    theta = payload.get("theta")
    if not isinstance(theta, list) or len(theta) != PHI_DIMENSION:
        raise ValueError(f"calibrated theta must contain {PHI_DIMENSION} coefficients")
    values: list[float] = []
    for value in theta:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("calibrated theta coefficients must be finite numbers")
        values.append(float(value))
    return LinearValue(tuple(values))


def evaluate_routes_with_cvar(
    state: GameState,
    routes: Sequence[Route],
    belief: HierarchicalBelief | None = None,
    *,
    value_model: LinearValue | None = None,
    beta_max: float = 0.5,
    kappa: float = 1.0,
    tau_lead: float = 0.0,
    alpha: float = 0.2,
    top_n_archetypes: int = _DEFAULT_TOP_N,
    max_scenarios: int = 12,
    tier3_card_ids: frozenset[str] = frozenset(),
    compiled_card_ids: frozenset[str] = frozenset(),
    threat_matrix: ThreatMatrix | None = None,
) -> dict[int, RiskAnchors]:
    if not routes:
        return {}
    model = value_model or _default_value_model()
    anchors: dict[int, RiskAnchors] = {}
    for index, route in enumerate(routes):
        successors = build_weighted_successors(
            state,
            route,
            belief,
            value_model=model,
            top_n_archetypes=top_n_archetypes,
            max_scenarios=max_scenarios,
            threat_matrix=threat_matrix,
        )
        evaluation = evaluate_risk(state, successors, model, beta_max, kappa, tau_lead, alpha)
        has_uncompiled = any(
            action.card_id in tier3_card_ids and action.card_id not in compiled_card_ids
            for action in route.actions
        )
        anchors[index] = anchors_from_risk_evaluation(
            route,
            evaluation,
            has_uncompiled_tier3_cards=has_uncompiled,
        )
    return anchors
