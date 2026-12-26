from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class CardRef:
    card_id: str
    zone: str = "hand"
    can_attack: bool = True
    instance_id: str | None = None


@dataclass(frozen=True, slots=True)
class BenchmarkScenario:
    scenario_id: str
    category: str
    prompt: str
    mana: int
    opponent_health: int
    hand: tuple[CardRef, ...] = ()
    board: tuple[CardRef, ...] = ()
    opponent_board: tuple[CardRef, ...] = ()
    deck: tuple[CardRef, ...] = ()
    hero_power_name: str = ""
    hero_power_cost: int = 2
    hero_power_damage: int = 0
    hero_power_available: bool = False
    expected_feasible: bool = True
    expected_min_mana: int | None = None
    expected_min_solutions: int = 1

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BenchmarkScenario":
        def refs(name: str) -> tuple[CardRef, ...]:
            return tuple(CardRef(**item) if isinstance(item, dict) else CardRef(str(item)) for item in data.get(name, []))
        return cls(
            scenario_id=str(data["scenario_id"]), category=str(data["category"]), prompt=str(data["prompt"]),
            mana=int(data["mana"]), opponent_health=int(data["opponent_health"]),
            hand=refs("hand"), board=refs("board"), opponent_board=refs("opponent_board"), deck=refs("deck"),
            hero_power_name=str(data.get("hero_power_name", "")), hero_power_cost=int(data.get("hero_power_cost", 2)),
            hero_power_damage=int(data.get("hero_power_damage", 0)), hero_power_available=bool(data.get("hero_power_available", False)),
            expected_feasible=bool(data.get("expected_feasible", True)),
            expected_min_mana=data.get("expected_min_mana"), expected_min_solutions=int(data.get("expected_min_solutions", 1)),
        )


@dataclass(frozen=True, slots=True)
class CompletionLedger:
    scenario_id: str
    status: str
    input_tokens: int
    completion_tokens: int
    reasoning_tokens: int
    content: str | None = None
    finish_reason: str | None = None
    latency_ms: int | None = None
    http_status: int | None = None

    def __post_init__(self) -> None:
        if any(type(value) is not int or value < 0 for value in (self.input_tokens, self.completion_tokens, self.reasoning_tokens)):
            raise ValueError("token fields must be non-negative integers")


@dataclass(frozen=True, slots=True)
class EvaluationResult:
    scenario_id: str
    correct: bool
    reason: str
