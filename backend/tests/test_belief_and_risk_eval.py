from __future__ import annotations

import math

import pytest
from app.game.belief import (
    DEFAULT_OUTLIER_BACKGROUND,
    DeckPrototype,
    DrawRiskHMM,
    HierarchicalBelief,
    Observation,
    hypergeometric_draw_probability,
    mulligan_odds,
)
from app.game.engine import Card, GameState, solve_lethal, state_signature
from app.game.risk_eval import (
    LinearValue,
    PHI_DIMENSION,
    adaptive_beta,
    evaluate_risk,
    lower_tail_cvar,
    phi,
)


def _brawl_belief() -> HierarchicalBelief:
    return HierarchicalBelief(
        prototypes=(
            DeckPrototype("control", {"BRAWL": 2, "OTHER": 28}, prior=0.5),
            DeckPrototype("aggro", {"BRAWL": 0, "OTHER": 30}, prior=0.5),
        ),
        epsilon=0.02,
    )


def test_belief_cold_start_and_outlier_are_normalized():
    belief = _brawl_belief()
    cold = belief.posterior()
    assert cold == {"control": 0.5, "aggro": 0.5}
    belief.observe(Observation("UNKNOWN_CARD"))
    posterior = belief.posterior()
    assert math.isclose(sum(posterior.values()), 1.0)
    assert posterior["control"] > 0
    assert posterior["aggro"] > 0
    assert DEFAULT_OUTLIER_BACKGROUND > 0


def test_created_cards_are_not_deck_observations_or_deck_draws():
    belief = _brawl_belief()
    before = belief.deck_size
    belief.observe(Observation("BRAWL", is_created=True))
    assert belief.deck_size == before
    assert belief.state().deck_observations == ()
    assert belief.posterior() == {"control": 0.5, "aggro": 0.5}


def test_fractional_hypergeometric_and_mulligan_odds():
    probability = hypergeometric_draw_probability(1.5, 10, 2)
    assert hypergeometric_draw_probability(1, 10, 2) < probability < hypergeometric_draw_probability(2, 10, 2)
    assert mulligan_odds(2, 30, opening_hand=3, replacements=3) > hypergeometric_draw_probability(2, 30, 3)


def test_draw_risk_filter_matches_brawl_negative_evidence_regression():
    hmm = DrawRiskHMM(q_max=0.85)
    after_negative = hmm.update_negative(0.3658, q=0.85)
    assert after_negative == pytest.approx(0.0796, abs=1e-3)
    after_draw = hmm.predict_draw(after_negative, hazard_rate=2 / 19)
    assert after_draw == pytest.approx(0.1765, abs=1e-3)


def test_negative_behavior_filter_lowers_brawl_risk_and_caps_q():
    belief = _brawl_belief()
    prior = belief.posterior()["control"]
    hmm = DrawRiskHMM(q_max=0.85)
    before = hmm.predict(hypergeometric_draw_probability(2, 25), turn=6, q=0.85)
    after = hmm.predict(hypergeometric_draw_probability(2, 25), turn=6, negative_behavior=True, q=0.85)
    assert after.probability < before.probability
    assert after.q == 0.85
    assert after.negative_evidence == 0.85
    assert belief.posterior()["control"] == prior


def test_dag_signature_is_order_invariant_and_lethal_preprunes():
    a = Card("a", "A", 1, 2, 2)
    b = Card("b", "B", 1, 2, 2)
    first = GameState(mana=2, board=[a, b], opponent_health=30)
    second = GameState(mana=2, board=[b, a], opponent_health=30)
    assert state_signature(first) == state_signature(second)
    solution = solve_lethal(GameState(mana=1, opponent_health=10, hand=[Card("x", "small", 1, damage=1, effects={"direct_damage"})]))
    assert not solution.feasible
    assert solution.prepruned
    assert solution.explored_nodes == 0


def test_signature_tracks_instance_positions_and_independent_copies():
    a = Card("x", "X", instance_id="1")
    b = Card("x", "X", instance_id="2")
    first, second = GameState(board=[a, b]), GameState(board=[b, a])
    assert state_signature(first) != state_signature(second)
    assert state_signature(first) == state_signature(first.copy())
    second = first.copy()
    second.board[0].position_known = False
    assert state_signature(second) != state_signature(first)


def test_state_signature_preserves_known_deck_order():
    first = GameState(deck=[Card("top", "Top"), Card("next", "Next")])
    second = GameState(deck=[Card("next", "Next"), Card("top", "Top")])
    assert state_signature(first) != state_signature(second)


def test_hand_spellpower_minion_prevents_false_lethal_preprune():
    state = GameState(
        mana=6,
        opponent_health=7,
        hand=[
            Card("kobold", "狗头人地卜师", cost=2, attack=2, health=2, spell_damage=1),
            Card("fireball", "火球术", cost=4, damage=6, effects={"direct_damage"}),
        ],
    )
    solution = solve_lethal(state)
    assert solution.feasible
    assert not solution.prepruned


def test_dag_lethal_search_keeps_solution_through_exchange_nodes():
    state = GameState(
        mana=2,
        opponent_health=4,
        hand=[
            Card("first", "First bolt", 1, damage=2, effects={"direct_damage"}),
            Card("second", "Second bolt", 1, damage=2, effects={"direct_damage"}),
        ],
    )
    solution = solve_lethal(state)
    assert solution.feasible
    assert len(solution.actions) == 2
    assert solution.damage == 4


def test_weighted_mean_cvar_is_exact_and_brawl_preservation_scores_higher():
    outcomes = [(-6.0, 0.36), (1.0, 0.20), (10.0, 0.44)]
    assert sum(value * probability for value, probability in outcomes) == pytest.approx(2.44)
    assert lower_tail_cvar(outcomes, alpha=0.25) == pytest.approx(-6.0)

    values_by_health = {0: 0.0, 1: -6.0, 2: 1.0, 3: 10.0, 4: 4.0, 5: -8.0}
    value_model = lambda state: values_by_health[state.opponent_health]
    start = GameState(opponent_health=0)
    exact = evaluate_risk(
        start,
        [(GameState(opponent_health=1), 0.36), (GameState(opponent_health=2), 0.20), (GameState(opponent_health=3), 0.44)],
        value_model,
        beta_max=1.0,
        kappa=1.0,
        tau_lead=0.0,
    )
    assert exact.value == pytest.approx(2.44)
    assert exact.cvar == pytest.approx(-6.0)
    assert exact.beta == pytest.approx(0.5)
    assert exact.j_risk == pytest.approx(-1.78)

    preserve = evaluate_risk(
        start,
        [(GameState(opponent_health=4), 1.0)],
        value_model,
        beta_max=1.0,
        kappa=1.0,
        tau_lead=0.0,
    )
    all_in = evaluate_risk(
        start,
        [(GameState(opponent_health=3), 0.5), (GameState(opponent_health=5), 0.5)],
        value_model,
        beta_max=1.0,
        kappa=1.0,
        tau_lead=0.0,
    )
    assert preserve.j_risk > all_in.j_risk


def test_large_deficit_drives_beta_near_zero_and_phi_has_30_features():
    theta = [0.0] * PHI_DIMENSION
    theta[5] = 10.0
    value_model = LinearValue(tuple(theta))
    behind = GameState(hero_health=2, opponent_health=30)
    beta = adaptive_beta(value_model(behind), beta_max=1, kappa=3, tau_lead=0)
    assert beta < 0.01
    assert len(phi(behind)) == PHI_DIMENSION
