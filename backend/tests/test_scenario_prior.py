"""Default next-draw forecasts used by paired sandbox scoring."""
import pytest

from app.game.engine import Card, GameState, Route
from app.game.scenario_eval import build_weighted_successors, prior_event_probabilities


@pytest.mark.parametrize("size", [1, 17, 30, 40])
def test_prior_matches_ordered_cvar_paths_on_a_distinguishable_board(size):
    state = GameState(opponent_deck_size=size, board=[Card("unit", "unit", health=2)])
    probabilities = prior_event_probabilities(state)
    # The baseline has 30-card prototypes. Excess stock is unclassified.
    p = 2.5 / max(size, 30)
    assert probabilities == pytest.approx({"face": p, "clear": p, "develop": p, "none": 1 - 3 * p})
    scenarios = build_weighted_successors(state, Route("hold", [], 0), None)
    assert [(len(s.board), s.hero_health, len(s.opponent_board)) for s, _ in scenarios] == [
        (0, 30, 0), (1, 25, 0), (1, 30, 1), (1, 30, 0),
    ]
    assert [weight for _, weight in scenarios] == [probabilities[k] for k in ("clear", "face", "develop", "none")]


def test_prior_keeps_distinct_draw_classes_even_if_clear_has_no_target():
    state = GameState()
    probabilities = prior_event_probabilities(state)
    assert sum(probabilities.values()) == pytest.approx(1)
    assert len(build_weighted_successors(state, Route("hold", [], 0), None)) == 3
    state.deck = [Card("PRIVATE", "private")]
    state.hand = [Card("A", "A")]
    state.match_id = "seed"
    state.ranked_deck_id = "actual-deck"
    state.opponent_played_cards = ["FACE_DAMAGE"]
    assert prior_event_probabilities(state) == probabilities


def test_empty_deck_has_no_forecast_and_keeps_hold_state():
    state = GameState(opponent_deck_size=0)
    assert prior_event_probabilities(state) == {}
    assert build_weighted_successors(state, Route("hold", [], 0), None) == [(state, 1.0)]
