from __future__ import annotations

from .cards import CardLibrary
from .engine_adapter import solve
from .schema import BenchmarkScenario


def validate_scenario(scenario: BenchmarkScenario, cards: CardLibrary) -> None:
    if scenario.mana < 0 or scenario.opponent_health <= 0:
        raise ValueError("mana must be non-negative and opponent_health must be positive")
    if scenario.hero_power_cost < 0 or scenario.hero_power_damage < 0:
        raise ValueError("hero power values must be non-negative")
    seen = set()
    for ref in (*scenario.hand, *scenario.board, *scenario.opponent_board, *scenario.deck):
        cards.get(ref.card_id)
        if ref.instance_id is not None:
            if not isinstance(ref.instance_id, str) or not ref.instance_id.strip() or ref.instance_id in seen:
                raise ValueError("expected distinct nonempty instance IDs")
            seen.add(ref.instance_id)
    solution = solve(scenario, cards)
    if solution.feasible != scenario.expected_feasible:
        raise ValueError(f"{scenario.scenario_id}: feasibility does not match expected")
    if scenario.expected_min_mana is not None and solution.min_mana != scenario.expected_min_mana:
        raise ValueError(f"{scenario.scenario_id}: min mana does not match expected")
    if solution.feasible and len(solution.all_solutions) < scenario.expected_min_solutions:
        raise ValueError(f"{scenario.scenario_id}: insufficient legal solutions")
