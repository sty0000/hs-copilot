from __future__ import annotations

from app.game import Card, GameState
from app.sandbox.match import MockModel, StrategyPolicy, run_batch, run_match


def test_ten_games_use_indexed_legal_actions_and_record_both_players():
    result = run_batch(games=10, max_turns=4, policy_a=StrategyPolicy("快攻"), policy_b=MockModel("pass"))
    assert result["games"] == 10
    assert len(result["matches"]) == 10
    assert all(match["winner"] in {"A", "B", "draw"} for match in result["matches"])
    for match in result["matches"]:
        assert all(0 <= step["legal_action_index"] < step["legal_action_count"] for step in match["trajectory"])
        assert {step["player"] for step in match["trajectory"]} <= {"A", "B"}


def test_match_uses_right_players_private_opening_hand():
    left = GameState(mana=1, hand=[])
    right = GameState(mana=1, hand=[Card("b", "对手随从", cost=1, attack=2, health=2)])
    result = run_match(left, right, max_turns=1, policy_a=MockModel("pass"), policy_b=StrategyPolicy())
    assert any(step["player"] == "B" and step["action"]["card_id"] == "b" for step in result.trajectory)
