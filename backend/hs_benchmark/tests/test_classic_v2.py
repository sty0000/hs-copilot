"""Pinned offline scenarios and end-to-end action replays for the classic rules subset."""
import json
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

from app.game.engine import Action, apply_action, legal_actions, solve_lethal, state_signature
from hs_benchmark.cards import CardLibrary
from hs_benchmark.engine_adapter import game_state, solve
from hs_benchmark.evaluator import evaluate
from hs_benchmark.renderer import render_prompt
from hs_benchmark.schema import BenchmarkScenario, CardRef, CompletionLedger
from hs_benchmark.validator import validate_scenario


HERE = Path(__file__).resolve().parent
FACE = "enemy_hero"


def load_scenarios(version: int) -> list[BenchmarkScenario]:
    path = HERE.parent / "puzzles" / f"classic_v{version}.json"
    return [BenchmarkScenario.from_dict(row) for row in json.loads(path.read_text(encoding="utf-8"))]


V2 = load_scenarios(2)
BY_ID = {s.scenario_id: s for s in V2}


@pytest.fixture(scope="module")
def cards() -> CardLibrary:
    return CardLibrary(HERE / "fixtures" / "classic_v2_cards.json")


def replay(scenario, cards, actions):
    rows = [
        {key: value for key, value in (("kind", a.kind), ("card_id", a.card_id), ("target", a.target))
         if value is not None}
        for a in actions
    ]
    ledger = CompletionLedger(scenario.scenario_id, "ok", 0, 0, 0, content=json.dumps({"actions": rows}))
    return evaluate(scenario, ledger, cards)


def test_replay_uses_instance_and_rejects_forged_location(cards):
    source = CardRef("EX1_029", "board", True, "ready")
    case = BenchmarkScenario("twins", "instance", "", 0, 1,
                             board=(replace(source, can_attack=False, instance_id="used"), source))
    attack = solve(case, cards).actions[0].public_dict()
    assert attack["source_ref"]["position"] == 2
    prompt = render_prompt(replace(case, deck=(replace(source, instance_id="private"),)), cards)
    assert "已耗尽" in prompt and "可攻击" in prompt and "private" not in prompt
    assert "source_ref" in prompt and "target_ref" in prompt
    assert json.dumps(attack["source_ref"], separators=(",", ":")) in prompt

    def grade(scenario=case):
        reply = CompletionLedger("twins", "ok", 0, 0, 0, content=json.dumps({"actions": [attack]}))
        return evaluate(scenario, reply, cards).correct

    assert grade()
    swapped = replace(case, board=case.board[::-1])
    assert not grade(swapped)
    attack["source_ref"]["position"] = 1
    assert grade(swapped)
    assert not grade()
    del attack["source_ref"]
    assert not grade()


def test_exact_category_coverage():
    assert len(V2) == len(BY_ID) == 12
    assert Counter(s.category for s in V2) == {
        "divine_shield_order": 2, "multi_minion_trade": 2, "deathrattle_sequence": 2,
        "windfury_buff": 2, "multi_solution_lethal": 2, "lethal_trap": 2,
    }
    for s in V2:
        assert s.expected_feasible == (s.category != "lethal_trap")
        if s.category == "multi_solution_lethal":
            assert s.expected_min_solutions >= 2


@pytest.mark.parametrize("scenario", V2, ids=lambda s: s.scenario_id)
def test_validate_solve_and_replay_every_line(scenario, cards):
    validate_scenario(scenario, cards)
    solution = solve(scenario, cards)
    assert solution.feasible is scenario.expected_feasible
    assert solution.min_mana == scenario.expected_min_mana
    assert len(solution.all_solutions) >= scenario.expected_min_solutions
    assert not solution.prepruned and solution.explored_nodes < 4000
    assert solution.upper_bound >= solution.max_damage
    assert len(solution.all_solutions) < 20
    assert replay(scenario, cards, []).correct is (not solution.feasible)
    if not solution.feasible:
        assert solution.all_solutions == [] and scenario.expected_min_solutions == 0
        assert solution.max_damage == scenario.opponent_health - 1
        return
    assert solution.actions == solution.all_solutions[0]
    costs = []
    for line in solution.all_solutions:
        assert replay(scenario, cards, line).correct
        state = game_state(scenario, cards)
        for action in line:
            assert action in legal_actions(state)
            state = apply_action(state, action)
        assert state.opponent_health == 0
        costs.append(scenario.mana - state.mana)
    assert min(costs) == costs[0] == scenario.expected_min_mana


@pytest.mark.parametrize(("scenario_id", "line", "swap"), [
    ("sunwalker_ping", [
        Action("hero_power", target="EX1_032"), Action("attack", "CS2_118", "EX1_032"),
        Action("attack", "CS2_200", FACE),
    ], (0, 1)),
    ("kobold_last_cast", [
        Action("play", "CS2_057", "CS2_179"), Action("attack", "CS2_142", "EX1_032"),
        Action("attack", "CS2_118", "EX1_032"), Action("attack", "CS2_200", FACE),
    ], (0, 1)),
    ("gnome_whirlwind", [
        Action("attack", "EX1_029", "CS2_125"), Action("play", "EX1_400", "enemy_board"),
        Action("attack", "CS2_200", FACE),
    ], (0, 1)),
    ("thalnos_topdeck", [
        Action("play", "CS2_024", FACE), Action("attack", "EX1_012", "CS2_179"),
        Action("play", "CS2_029", FACE),
    ], (0, 1)),
    ("windfury_charge", [
        Action("play", "CS2_171"), Action("play", "CS2_087", "EX1_021"),
        Action("attack", "EX1_021", FACE), Action("attack", "EX1_021", FACE),
        Action("attack", "CS2_171", FACE),
    ], (1, 2)),
    ("windfury_sunwalker", [
        Action("attack", "CS2_171", "EX1_032"), Action("attack", "CS2_118", "EX1_032"),
        Action("play", "CS2_087", "EX1_021"), Action("attack", "EX1_021", FACE),
        Action("attack", "EX1_021", FACE),
    ], (0, 1)),
])
def test_critical_order_matters(cards, scenario_id, line, swap):
    scenario = BY_ID[scenario_id]
    assert replay(scenario, cards, line).correct
    wrong = line.copy()
    i, j = swap
    wrong[i], wrong[j] = wrong[j], wrong[i]
    result = replay(scenario, cards, wrong)
    assert not result.correct
    if scenario_id in {"thalnos_topdeck", "windfury_charge"}:
        assert result.reason == "not lethal"  # All actions were legal, but damage was lost.


@pytest.mark.parametrize(("scenario_id", "attempt"), [
    ("double_shield_trap", [
        Action("play", "CS1_130", "NEW1_010"), Action("attack", "CS2_171", "EX1_032"),
        Action("attack", "CS2_118", "EX1_032"), Action("attack", "CS2_200", "NEW1_010"),
        Action("attack", "EX1_021", FACE), Action("attack", "EX1_021", FACE),
    ]),
    ("lost_spellpower_trap", [
        Action("attack", "EX1_012", "EX1_032"), Action("play", "CS2_029", FACE),
        Action("hero_power", target=FACE),
    ]),
])
def test_only_empty_answer_passes_the_traps(cards, scenario_id, attempt):
    scenario = BY_ID[scenario_id]
    assert replay(scenario, cards, []).correct
    result = replay(scenario, cards, attempt)
    assert not result.correct and result.reason == "not lethal"
    assert not replay(scenario, cards, [Action("attack", scenario.board[0].card_id, FACE)]).correct


def test_alternatives_change_targets_or_mana_not_just_order(cards):
    burn = BY_ID["burn_or_trade"]
    assert replay(burn, cards, [Action("play", "CS2_024", FACE), Action("play", "CS2_029", FACE)]).correct
    assert replay(burn, cards, [
        Action("play", "CS2_024", "CS2_125"), Action("attack", "CS2_179", FACE),
        Action("play", "CS2_029", FACE),
    ]).correct
    fork = BY_ID["hoarder_mana_fork"]
    trade = Action("attack", "EX1_096", "CS2_179")
    assert replay(fork, cards, [trade, Action("play", "CS2_029", FACE)]).correct
    assert replay(fork, cards, [
        trade, Action("play", "CS2_024", "CS2_179"), Action("attack", "CS2_200", FACE),
    ]).correct
    assert solve(fork, cards).min_mana == 2


@pytest.mark.parametrize(("card_id", "damage", "draw"), [
    ("EX1_029", 2, 0), ("EX1_012", 0, 1), ("EX1_096", 0, 1),
])
def test_deathrattle_is_not_an_on_play_effect(cards, card_id, damage, draw):
    scenario = BenchmarkScenario(
        "summon", "deathrattle_sequence", "", 4, 10,
        hand=(CardRef(card_id),), deck=(CardRef("CS2_029"),),
        hero_power_available=True, hero_power_damage=1,
    )
    start = game_state(scenario, cards)
    card = start.hand[0]
    assert card.effects.isdisjoint({"draw", "direct_damage"}) and card.damage == 0
    assert (card.deathrattle_enemy_hero_damage, card.deathrattle_draw) == (damage, draw)
    assert card.spell_damage == int(card_id == "EX1_012")
    blank = replace(card, deathrattle_enemy_hero_damage=0, deathrattle_draw=0)
    assert state_signature(start) != state_signature(replace(start, hand=[blank]))
    played = apply_action(start, Action("play", card_id))
    assert played.opponent_health == 10 and not played.hand and played.deck_size == 1
    assert len(played.board) == 1 and not played.board[0].can_attack
    assert any(a.kind == "hero_power" and a.target == card_id for a in legal_actions(played))
    dead = apply_action(played, Action("hero_power", target=card_id))
    assert not dead.board and dead.opponent_health == 10 - damage
    assert [c.card_id for c in dead.hand] == ["CS2_029"] * draw
    assert dead.deck_size == 1 - draw
    assert apply_action(dead, Action("pass")) == dead
    assert start == game_state(scenario, cards)


@pytest.mark.parametrize("spell", ["CS1_130", "CS2_057"])
def test_minion_only_spells_can_trigger_friendly_death_but_never_hit_face(cards, spell):
    scenario = BenchmarkScenario(
        "self_target", "deathrattle_sequence", "", 3, 2, hand=(CardRef(spell),),
        board=(CardRef("EX1_029", can_attack=False),), opponent_board=(CardRef("CS2_125"),),
    )
    state = game_state(scenario, cards)
    assert {a.target for a in legal_actions(state) if a.kind == "play"} == {"EX1_029", "CS2_125"}
    for invalid in (FACE, "enemy_board", "missing", None):
        illegal = Action("play", spell, invalid)
        assert apply_action(state, illegal) == state
        assert not replay(scenario, cards, [illegal]).correct
    solution = solve_lethal(state)
    assert solution.feasible and not solution.prepruned
    assert solution.actions[0].target == "EX1_029"
    assert replay(scenario, cards, [Action("play", spell, "EX1_029")]).correct
    empty = game_state(replace(scenario, board=(), opponent_board=()), cards)
    assert [a.kind for a in legal_actions(empty)] == ["pass"]


def test_simultaneous_aoe_resolves_only_friendly_deaths_once(cards):
    scenario = BenchmarkScenario(
        "aoe", "deathrattle_sequence", "", 1, 10, hand=(CardRef("EX1_400"),),
        board=(CardRef("EX1_029"), CardRef("EX1_012"), CardRef("EX1_096")),
        opponent_board=(CardRef("EX1_029"), CardRef("EX1_096"), CardRef("EX1_032")),
        deck=(CardRef("CS2_024"), CardRef("CS2_029")),
    )
    state = apply_action(game_state(scenario, cards), Action("play", "EX1_400", "enemy_board"))
    assert not state.board and state.opponent_health == 8
    assert [c.card_id for c in state.hand] == ["CS2_024", "CS2_029"]
    assert not state.deck and state.deck_size == state.fatigue == 0
    assert [(c.card_id, c.health, c.tags) for c in state.opponent_board] == [("EX1_032", 5, {"Taunt"})]
    assert apply_action(state, Action("pass")) == state


def test_spell_casualties_resolve_before_pyromancer(cards):
    v1 = CardLibrary(HERE / "fixtures" / "classic_v1_cards.json")
    pyro = next(s for s in load_scenarios(1) if s.scenario_id == "spell_trigger_trap")
    scenario = BenchmarkScenario(
        "pyro", "deathrattle_sequence", "", 1, 10, hand=(CardRef("CS1_130"),),
        board=(CardRef("EX1_029"), CardRef("EX1_096")), deck=(CardRef("CS2_024"),),
    )
    state = game_state(scenario, cards)
    state.board.extend(game_state(pyro, v1).board)
    # Killing the Pyromancer itself leaves both one-health deathrattles intact.
    quiet = apply_action(state, Action("play", "CS1_130", "NEW1_020"))
    assert [c.card_id for c in quiet.board] == ["EX1_029", "EX1_096"]
    assert quiet.opponent_health == 10 and quiet.deck_size == 1
    # Smite kills the gnome, then the surviving Pyromancer kills the hoarder.
    active = apply_action(state, Action("play", "CS1_130", "EX1_029"))
    assert [(c.card_id, c.health) for c in active.board] == [("NEW1_020", 1)]
    assert active.opponent_health == 8 and [c.card_id for c in active.hand] == ["CS2_024"]


def test_sleeping_gnome_and_hero_power_can_win_from_hand(cards):
    scenario = BenchmarkScenario(
        "ping_gnome", "deathrattle_sequence", "", 3, 2, hand=(CardRef("EX1_029"),),
        hero_power_available=True, hero_power_damage=1,
    )
    solution = solve(scenario, cards)
    assert solution.feasible and solution.min_mana == 3
    assert [(a.kind, a.target) for a in solution.actions] == [("play", None), ("hero_power", "EX1_029")]
    assert replay(scenario, cards, solution.actions).correct


def test_windfury_cannot_attack_a_third_time(cards):
    state = game_state(BY_ID["windfury_charge"], cards)
    assert state.board[0].tags == {"Windfury"} and state.board[0].attacks_remaining == 2
    attack = Action("attack", "EX1_021", FACE)
    twice = apply_action(apply_action(state, attack), attack)
    assert twice.opponent_health == 7 and twice.board[0].attacks_remaining == 0
    assert apply_action(twice, attack) == twice


def test_all_five_v1_scenarios_with_original_ci_snapshot():
    cards = CardLibrary(HERE / "fixtures" / "classic_v1_cards.json")
    scenarios = load_scenarios(1)
    assert len(scenarios) == 5
    for scenario in scenarios:
        validate_scenario(scenario, cards)
        solution = solve(scenario, cards)
        assert solution.feasible is scenario.expected_feasible
        assert replay(scenario, cards, solution.actions).correct
