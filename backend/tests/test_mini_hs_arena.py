from __future__ import annotations

import json
import random

import pytest

from app.game import Action, Card, GameState, legal_actions
from app.game.risk_eval import phi
from app.sandbox.arena import (
    CVaRAgent,
    GatedLLMAgent,
    StrategyAgent,
    _legal_index,
    _opening_state,
    predefined_decks,
    run_mirrored_tournament,
)
from app.sandbox.match import run_match


def test_mirror_openings_preserve_definitions_without_seed_or_draw_position():
    deck_name = "快攻"
    expected = [card.card_id for card in predefined_decks()[deck_name]]
    by_seat = []
    for second in (False, True):
        mappings = []
        for seed in (371413, 946367):
            order = expected.copy()
            random.Random(f"{seed}:{deck_name}").shuffle(order)
            state = _opening_state(deck_name, seed, second_player=second)
            cards = state.hand + state.deck
            assert [card.card_id for card in cards] == order
            assert all(card.instance_id and str(seed) not in card.instance_id for card in cards)
            mappings.append({card.card_id: card.instance_id for card in cards})
        assert mappings[0] == mappings[1]
        by_seat.append(set(mappings[0].values()))
    assert by_seat[0].isdisjoint(by_seat[1])


def test_strategy_and_route_choose_second_hand_copy():
    state = GameState(hand=[Card("x", "x", attack=1, health=1), Card("x", "x", attack=5, health=2)])
    actions = legal_actions(state)
    second = [i for i, action in enumerate(actions) if action.kind == "play"][1]
    assert StrategyAgent("节奏").select_action(state, actions).action_index == second
    assert _legal_index(state, actions[second], actions) == second
    assert actions[_legal_index(state, Action("play", "x"), actions)].kind == "pass"


def test_mini_hs_refreshes_old_minion_but_preserves_summoning_sickness():
    class Record:
        def __init__(self):
            self.states = []

        def choose_action(self, state, legal):
            self.states.append(state.copy())
            return next((i for i, action in enumerate(legal) if action.kind == "pass"), 0)

    recorder = Record()
    old = Card("old", "old", attack=1, health=2, can_attack=False, attacks_remaining=0)
    state = GameState(turn=3, mana=2, board=[old])
    result = run_match(state, GameState(), max_turns=2, policy_a=recorder, mini_hs=True)
    assert result.termination == "truncated_draw"
    assert recorder.states[0].board[0].can_attack is True


def test_mini_hs_draws_top_card_and_tracks_independent_fatigue():
    class Pass:
        def choose_action(self, state, legal):
            return next((i for i, action in enumerate(legal) if action.kind == "pass"), 0)

    deck_card = Card("top", "top")
    left = GameState(turn=1, mana=1, hand=[], deck=[deck_card], deck_size=1)
    right = GameState(turn=1, mana=1, hero_health=30, hand=[], deck=[], deck_size=0)
    outcome = run_match(left, right, max_turns=4, policy_a=Pass(), policy_b=Pass(), mini_hs=True)
    assert outcome.termination in {"fatigue", "truncated_draw", "lethal"}
    assert all("fatigue" in step for step in outcome.trajectory)


def test_mini_hs_fatigue_is_incremental_and_terminal():
    class Pass:
        def choose_action(self, state, legal):
            return 0

    left = GameState(turn=1, mana=1, hero_health=3, deck_size=0)
    right = GameState(turn=1, mana=1, hero_health=30, deck_size=0)
    result = run_match(left, right, max_turns=5, policy_a=Pass(), policy_b=Pass(), mini_hs=True)
    assert result.termination == "fatigue"
    assert result.winner in {"A", "B"}


def test_strategy_mirrored_tournament_is_reproducible_and_exports_jsonl(tmp_path):
    agents = {"fast": StrategyAgent("快攻"), "tempo": StrategyAgent("节奏")}
    matches_path = tmp_path / "matches.jsonl"
    trajectory_path = tmp_path / "trajectories.jsonl"
    report = run_mirrored_tournament(
        agents,
        num_pairs=2,
        seed=14,
        max_turns=6,
        mini_hs=True,
        matches_path=matches_path,
        trajectories_path=trajectory_path,
    )
    again = run_mirrored_tournament(agents, num_pairs=2, seed=14, max_turns=6, mini_hs=True)
    assert report["matches"] == again["matches"]
    first, second = report["matches"][:2]
    assert first["seed"] == second["seed"]
    assert first["agent_a"] == second["agent_b"]
    assert first["agent_b"] == second["agent_a"]
    assert first["deck_a"] == second["deck_b"]
    assert first["deck_b"] == second["deck_a"]
    assert report["leaderboard"]
    rows = [json.loads(line) for line in trajectory_path.read_text(encoding="utf-8").splitlines()]
    assert rows and {"match_id", "turn", "player", "agent", "phi_30d", "outcome_z", "termination", "chosen_action"} <= rows[0].keys()
    with pytest.raises(FileExistsError):
        run_mirrored_tournament(
            agents,
            num_pairs=1,
            seed=1,
            matches_path=matches_path,
        )


def test_gated_agent_budget_circuit_breaker_uses_cvar_without_router_call():
    class ForbiddenRouter:
        def __init__(self):
            self.calls = 0

        async def complete(self, request, endpoint):
            self.calls += 1
            raise AssertionError("budget must prevent the router call")

    state = GameState(
        mana=2,
        opponent_health=8,
        hand=[Card("bolt", "直伤", cost=2, damage=3, effects={"direct_damage"}, card_type="SPELL")],
    )
    legal = legal_actions(state)
    router = ForbiddenRouter()
    agent = GatedLLMAgent(router, "offline", strategy="节奏", max_api_calls=0)

    decision = agent.select_action(state, legal)
    expected = CVaRAgent(strategy="节奏").select_action(state, legal)

    assert decision.fallback_reason == "budget_exceeded"
    assert decision.action_index == expected.action_index
    assert router.calls == 0



def test_gated_agent_router_budget_exhaustion_uses_cvar_fallback():
    class CountingRouter:
        def __init__(self):
            self.calls = 0

        async def complete(self, request, endpoint):
            self.calls += 1
            return {"status_code": 200, "text": '{"chosen_line_id": 0, "reason": "ok"}'}

    state = GameState(
        mana=2,
        opponent_health=8,
        hand=[Card("bolt", "直伤", cost=2, damage=3, effects={"direct_damage"}, card_type="SPELL")],
    )
    legal = legal_actions(state)
    router = CountingRouter()
    agent = GatedLLMAgent(router, "offline", strategy="节奏", max_api_calls=1)
    agent.api_calls = 1

    decision = agent.select_action(state, legal)
    expected = CVaRAgent(strategy="节奏").select_action(state, legal)

    assert decision.fallback_reason == "budget_exceeded"
    assert decision.action_index == expected.action_index
    assert router.calls == 0
    class ForbiddenRouter:
        async def complete(self, request, endpoint):
            raise AssertionError("budget must prevent the router call")

    agent = GatedLLMAgent(ForbiddenRouter(), "offline", max_api_calls=0)
    decision = agent.select_action(GameState(), [])
    assert decision.action_index == 0
    assert decision.fallback_reason == "budget_exceeded"



def test_mini_hs_runs_multiple_actions_in_one_turn():
    class SequencePolicy:
        def choose_action(self, state, legal):
            return next(
                (
                    index
                    for index, action in enumerate(legal)
                    if action.kind in {"play", "hero_power"}
                ),
                0,
            )

    left = GameState(
        mana=3,
        opponent_health=10,
        hand=[Card("bolt", "直伤", cost=1, damage=2, effects={"direct_damage"}, card_type="SPELL")],
        hero_power_damage=1,
        hero_power_available=True,
    )
    result = run_match(left, GameState(), max_turns=1, policy_a=SequencePolicy(), mini_hs=True)
    left_turn = [step for step in result.trajectory if step["player"] == "A"]
    assert [step["action"]["kind"] for step in left_turn] == ["play", "hero_power", "pass"]
    assert [step["action_number"] for step in left_turn] == [1, 2, 3]
    assert result.total_actions >= 3
    assert result.action_turns == 2


def test_mini_hs_action_cap_ends_non_passing_turn():
    class NeverPass:
        def choose_action(self, state, legal):
            return next((index for index, action in enumerate(legal) if action.kind != "pass"), 0)

    left = GameState(
        mana=3,
        hand=[Card(f"m{index}", f"随从{index}", cost=1, attack=1, health=1) for index in range(3)],
    )
    result = run_match(
        left,
        GameState(),
        max_turns=1,
        policy_a=NeverPass(),
        mini_hs=True,
        max_actions_per_turn=2,
    )
    left_turn = [step for step in result.trajectory if step["player"] == "A"]
    assert len(left_turn) == 2
    assert [step["action_number"] for step in left_turn] == [1, 2]


def test_zero_damage_hero_power_is_not_legal_but_one_damage_works():
    zero = GameState(mana=2, hero_power_damage=0, hero_power_available=True)
    assert not any(action.kind == "hero_power" for action in legal_actions(zero))

    one = GameState(mana=2, opponent_health=5, hero_power_damage=1, hero_power_available=True)
    action = next(action for action in legal_actions(one) if action.kind == "hero_power")
    from app.game import apply_action

    changed = apply_action(one, action)
    assert (changed.mana, changed.opponent_health, changed.hero_power_available) == (0, 4, False)


def test_fair_mirror_balances_decks_and_seats():
    agents = {
        "fast": StrategyAgent("快攻"),
        "tempo": StrategyAgent("节奏"),
        "control": StrategyAgent("控场"),
    }
    report = run_mirrored_tournament(agents, num_pairs=1, seed=31, max_turns=4, mini_hs=True)
    assert report["same_deck"] is True
    assert report["num_matches"] == 24
    records = report["matches"]
    for record in records:
        assert record["deck_a"] == record["deck_b"]
        assert any(
            other["seed"] == record["seed"]
            and other["deck_a"] == record["deck_a"]
            and other["agent_a"] == record["agent_b"]
            and other["agent_b"] == record["agent_a"]
            for other in records
        )
    for deck, rows in report["deck_leaderboard"].items():
        assert deck in {"快攻", "中速节奏", "控场清场", "法伤直伤"}
        assert {row["games"] for row in rows} == {4}


def test_cvara_adapter_selects_a_legal_action():
    agent = CVaRAgent()
    state = GameState(mana=0)
    legal = []
    decision = agent.select_action(state, legal)
    assert decision.action_index == 0


def test_mini_hs_refills_max_mana_and_alternates_turns():
    def make_cheap_deck(prefix: str) -> list[Card]:
        return [Card(f"{prefix}{i}", f"小怪{i}", cost=1, attack=1, health=1) for i in range(10)]

    left = GameState(turn=1, mana=1, hero_health=30, opponent_health=30, hand=make_cheap_deck("ah")[:3], deck=make_cheap_deck("ad"))
    right = GameState(turn=1, mana=1, hero_health=30, opponent_health=30, hand=make_cheap_deck("bh")[:3], deck=make_cheap_deck("bd"))

    mana_at_turn_start: list[tuple[str, int, int]] = []

    def make_policy(label: str):
        seen_turns: set[int] = set()

        def policy(state: GameState, options: list[Action]) -> int:
            if state.turn not in seen_turns:
                seen_turns.add(state.turn)
                mana_at_turn_start.append((label, state.turn, state.mana))
            for idx, action in enumerate(options):
                if action.kind == "play":
                    return idx
            return next(idx for idx, action in enumerate(options) if action.kind == "pass")

        return policy

    run_match(left, right, max_turns=3, policy_a=make_policy("A"), policy_b=make_policy("B"), mini_hs=True)
    assert mana_at_turn_start == [
        ("A", 1, 1),
        ("B", 1, 1),
        ("A", 2, 2),
        ("B", 2, 2),
        ("A", 3, 3),
        ("B", 3, 3),
    ]


def test_mini_hs_full_hand_burns_and_fatigues_and_rush_unlocks_face():
    full_hand = [Card(f"h{i}", f"手牌{i}", cost=10, attack=1, health=1) for i in range(10)]
    rush_minion = Card("r1", "突袭怪", cost=2, attack=2, health=2, tags={"Rush"}, can_attack=True, can_attack_face=False)
    left = GameState(turn=1, mana=1, hero_health=2, opponent_health=20, hand=full_hand, board=[rush_minion], deck=[], deck_size=0)
    right = GameState(turn=1, mana=1, hero_health=20, opponent_health=2, hand=[], deck=[Card("d1", "牌1", cost=10, attack=1, health=1)])

    # Turn 1: A has 10 cards and empty deck -> takes 1 fatigue (HP 2 -> 1), rush minion can now attack enemy_hero!
    saw_rush_face = False

    def policy_a(state: GameState, options: list[Action]) -> int:
        nonlocal saw_rush_face
        for idx, action in enumerate(options):
            if action.kind == "attack" and action.card_id == "r1" and action.target == "enemy_hero":
                saw_rush_face = True
                return idx
        return next(idx for idx, action in enumerate(options) if action.kind == "pass")

    def always_pass(state: GameState, options: list[Action]) -> int:
        return next(idx for idx, action in enumerate(options) if action.kind == "pass")

    match = run_match(left, right, max_turns=3, policy_a=policy_a, policy_b=always_pass, mini_hs=True)
    assert saw_rush_face is True
    # Turn 2: A has 10 cards and empty deck -> takes 2 fatigue (HP 1 -> -1) and loses by fatigue
    assert match.termination == "fatigue"
    assert match.winner == "B"
