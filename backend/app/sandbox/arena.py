from __future__ import annotations

import asyncio
import json
import math
import random
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

from app.game import Action, Card, GameState, Route, legal_actions, plan_routes
from app.game.risk_eval import LinearValue
from app.game.scenario_eval import _builtin_value_model, _default_value_model, evaluate_routes_with_cvar
from app.llm.gating import gate_and_rerank
from app.sandbox.match import StrategyPolicy, run_match


@dataclass(frozen=True, slots=True)
class AgentDecision:
    action_index: int
    latency_ms: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    gate: str = "local"
    fallback_reason: str | None = None


class ArenaAgent(Protocol):
    name: str

    def select_action(
        self,
        state: GameState,
        legal_actions: list[Action],
    ) -> AgentDecision: ...


_DECK_TEMPLATES: dict[str, tuple[Card, ...]] = {
    "快攻": tuple(
        Card(f"aggro-{i}", f"快攻随从{i}", cost=1 + i % 3, attack=2 + i % 2,
             health=1 + i % 2, card_type="MINION")
        for i in range(20)
    ),
    "中速节奏": tuple(
        Card(f"tempo-{i}", f"节奏随从{i}", cost=1 + i % 5, attack=2 + i % 3,
             health=2 + i % 3, card_type="MINION")
        for i in range(20)
    ),
    "控场清场": tuple(
        Card(
            f"control-{i}",
            f"控场牌{i}",
            cost=1 + i % 6,
            attack=0 if i % 3 else 2,
            health=0 if i % 3 else 3,
            damage=2 + i % 4,
            effects={"aoe", "aoe_enemies"} if i % 4 == 0 else ({"direct_damage"} if i % 2 else set()),
            card_type="SPELL" if i % 3 else "MINION",
        )
        for i in range(20)
    ),
    "法伤直伤": tuple(
        Card(
            f"spell-{i}",
            f"法伤直伤牌{i}",
            cost=1 + i % 5,
            attack=1 if i % 4 == 0 else 0,
            health=2 if i % 4 == 0 else 0,
            damage=2 + i % 5,
            spell_damage=1 if i % 5 == 0 else 0,
            effects={"direct_damage"} if i % 4 else set(),
            card_type="MINION" if i % 4 == 0 else "SPELL",
        )
        for i in range(20)
    ),
}


def _copy_card(card: Card, card_id: str | None = None) -> Card:
    return Card(
        card_id=card.card_id if card_id is None else card_id,
        name=card.name,
        cost=card.cost,
        attack=card.attack,
        health=card.health,
        tags=set(card.tags),
        effects=set(card.effects),
        card_class=card.card_class,
        damage=card.damage,
        spell_damage=card.spell_damage,
        can_attack=card.can_attack,
        attacks_remaining=card.attacks_remaining,
        card_type=card.card_type,
        buff_attack=card.buff_attack,
        buff_health=card.buff_health,
        is_spell=card.is_spell,
        can_attack_face=card.can_attack_face,
    )


def predefined_decks() -> dict[str, list[Card]]:
    """Return fresh instances of four deterministic 20-card Mini-HS decks."""
    return {
        name: [_copy_card(card) for card in cards]
        for name, cards in _DECK_TEMPLATES.items()
    }


def _legal_index(route_action: Action | None, legal: Sequence[Action]) -> int:
    if not legal:
        return 0
    if route_action is None:
        return next((i for i, action in enumerate(legal) if action.kind == "pass"), 0)
    for index, action in enumerate(legal):
        if (
            action.kind == route_action.kind
            and action.card_id == route_action.card_id
            and action.target == route_action.target
        ):
            return index
    return next((i for i, action in enumerate(legal) if action.kind == "pass"), 0)


class StrategyAgent:
    def __init__(self, strategy: str = "节奏", *, name: str | None = None):
        self.strategy = strategy
        self.name = name or strategy
        self._policy = StrategyPolicy(strategy)

    def select_action(self, state: GameState, legal_actions: list[Action]) -> AgentDecision:
        decision = self._policy.choose_action(state, legal_actions)
        return AgentDecision(decision, 0.0, gate="strategy")


class CVaRAgent:
    def __init__(
        self,
        value_model: LinearValue | None = None,
        *,
        beta_max: float = 0.5,
        kappa: float = 1.0,
        tau_lead: float = 0.0,
        strategy: str = "节奏",
        name: str = "CVaR",
    ):
        self.value_model = value_model or _default_value_model()
        self.beta_max = beta_max
        self.kappa = kappa
        self.tau_lead = tau_lead
        self.strategy = strategy
        self.name = name
        self._fallback = StrategyAgent(strategy, name=f"{name}-fallback")

    def select_action(self, state: GameState, legal_actions: list[Action]) -> AgentDecision:
        started = time.perf_counter()
        if not legal_actions:
            return AgentDecision(0, 0.0, gate="empty")
        routes = plan_routes(state, self.strategy, max_routes=3)
        if not routes:
            decision = self._fallback.select_action(state, legal_actions)
            return AgentDecision(
                decision.action_index,
                (time.perf_counter() - started) * 1000,
                gate="cvar_fallback",
                fallback_reason="no_routes",
            )
        anchors = evaluate_routes_with_cvar(
            state,
            routes,
            value_model=self.value_model,
            beta_max=self.beta_max,
            kappa=self.kappa,
            tau_lead=self.tau_lead,
        )
        best_index = max(anchors, key=lambda index: (anchors[index].j_risk, -index))
        route = routes[best_index]
        action = route.actions[0] if route.actions else None
        index = _legal_index(action, legal_actions)
        return AgentDecision(
            index,
            (time.perf_counter() - started) * 1000,
            gate="cvar",
        )


class _BudgetRouter:
    def __init__(self, router: Any, owner: "GatedLLMAgent"):
        self.router = router
        self.owner = owner

    async def complete(self, request: Any, endpoint: str) -> Any:
        if self.owner.api_calls >= self.owner.max_api_calls:
            self.owner.budget_exceeded = True
            raise RuntimeError("budget_exceeded")
        self.owner.api_calls += 1
        return await self.router.complete(request, endpoint)


class GatedLLMAgent:
    def __init__(
        self,
        router: Any,
        endpoint: str,
        *,
        name: str = "GatedLLM",
        strategy: str = "节奏",
        max_api_calls: int = 0,
        timeout: float = 1.0,
    ):
        if isinstance(max_api_calls, bool) or not isinstance(max_api_calls, int) or max_api_calls < 0:
            raise ValueError("max_api_calls must be a non-negative integer")
        self.router = router
        self.endpoint = endpoint
        self.name = name
        self.strategy = strategy
        self.max_api_calls = max_api_calls
        self.timeout = timeout
        self.api_calls = 0
        self.budget_exceeded = False
        self._fallback = StrategyAgent(strategy, name=f"{name}-fallback")
        self._cvar_fallback = CVaRAgent(
            _builtin_value_model(),
            strategy=strategy,
            name=f"{name}-cvar-fallback",
        )

    def select_action(self, state: GameState, legal_actions: list[Action]) -> AgentDecision:
        started = time.perf_counter()
        if not legal_actions:
            return AgentDecision(0, 0.0, gate="fallback", fallback_reason="budget_exceeded")
        if self.api_calls >= self.max_api_calls:
            decision = self._cvar_fallback.select_action(state, legal_actions)
            return AgentDecision(
                decision.action_index,
                0.0,
                gate="fallback",
                fallback_reason="budget_exceeded",
            )
        if not legal_actions:
            return AgentDecision(
                0,
                (time.perf_counter() - started) * 1000,
                gate="fallback",
                fallback_reason="budget_exceeded",
            )

        routes = plan_routes(state, self.strategy, max_routes=3)
        if not routes:
            decision = self._fallback.select_action(state, legal_actions)
            return AgentDecision(
                decision.action_index,
                (time.perf_counter() - started) * 1000,
                gate="fallback",
                fallback_reason="no_routes",
            )
        anchors = evaluate_routes_with_cvar(state, routes)
        budget_router = _BudgetRouter(self.router, self)
        try:
            result = asyncio.run(
                gate_and_rerank(
                    state,
                    routes,
                    budget_router,
                    self.endpoint,
                    risk_by_line=anchors,
                    top_k=3,
                    timeout=self.timeout,
                )
            )
        except RuntimeError as exc:
            if "asyncio.run() cannot be called" in str(exc):
                decision = self._fallback.select_action(state, legal_actions)
                return AgentDecision(
                    decision.action_index,
                    (time.perf_counter() - started) * 1000,
                    gate="fallback",
                    fallback_reason="running_event_loop",
                )
            decision = self._fallback.select_action(state, legal_actions)
            reason = "budget_exceeded" if self.budget_exceeded else "router_error"
            return AgentDecision(
                decision.action_index,
                (time.perf_counter() - started) * 1000,
                gate="fallback",
                fallback_reason=reason,
            )
        chosen = result.get("chosen_line_id", 0)
        if result.get("fallback_reason") == "budget_exceeded":
            decision = self._cvar_fallback.select_action(state, legal_actions)
            return AgentDecision(
                decision.action_index,
                (time.perf_counter() - started) * 1000,
                gate="fallback",
                fallback_reason="budget_exceeded",
            )
        chosen_route = routes[chosen] if isinstance(chosen, int) and 0 <= chosen < len(routes) else routes[0]
        route_action = chosen_route.actions[0] if chosen_route.actions else None
        action_index = _legal_index(route_action, legal_actions)
        usage = result.get("token_usage") or {}
        return AgentDecision(
            action_index,
            0.0,
            prompt_tokens=int(usage.get("prompt_tokens", 0) or 0),
            completion_tokens=int(usage.get("completion_tokens", 0) or 0),
            gate=str(result.get("gate", "unknown")),
            fallback_reason=result.get("fallback_reason"),
        )


def _opening_state(deck_name: str, match_seed: int, *, second_player: bool) -> GameState:
    rng = random.Random(f"{match_seed}:{deck_name}")
    deck = predefined_decks()[deck_name]
    rng.shuffle(deck)
    opening = [_copy_card(card) for card in deck[:3]]
    remaining = [
        _copy_card(card, f"{deck_name}-{match_seed}-{index}-{card.card_id}")
        for index, card in enumerate(deck[3:], start=3)
    ]
    side = "B" if second_player else "A"
    return GameState(
        turn=1,
        mana=1,
        hero_health=30,
        opponent_health=30,
        hand=[_copy_card(card, f"{deck_name}-{match_seed}-{side}-hand-{i}-{card.card_id}") for i, card in enumerate(opening)],
        deck=remaining,
        deck_size=len(remaining),
        hero_power_damage=1,
        hero_power_available=True,
    )


def _result_score(winner: str, player: str) -> float:
    if winner == "draw":
        return 0.5
    return 1.0 if winner == player else 0.0


def _agent_match(
    left_agent: ArenaAgent,
    right_agent: ArenaAgent,
    left_deck: str,
    right_deck: str,
    *,
    match_seed: int,
    max_turns: int,
    mini_hs: bool,
    left_label: str | None = None,
    right_label: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    left = _opening_state(left_deck, match_seed, second_player=False)
    right = _opening_state(right_deck, match_seed, second_player=True)
    decisions: list[dict[str, Any]] = []

    class RecordingAgent:
        def __init__(self, agent: ArenaAgent, label: str):
            self.agent = agent
            self.label = label

        def choose_action(self, state: GameState, legal: list[Action]) -> int:
            decision = self.agent.select_action(state, legal)
            if not 0 <= decision.action_index < max(1, len(legal)):
                raise ValueError("arena agent returned an invalid action index")
            decisions.append({"agent": self.label, "player": state.current_player, "decision": asdict(decision)})
            return decision.action_index

    left_label = left_label or left_agent.name
    right_label = right_label or right_agent.name
    left_recorder = RecordingAgent(left_agent, left_label)
    right_recorder = RecordingAgent(right_agent, right_label)
    match = run_match(
        left,
        right,
        max_turns=max_turns,
        policy_a=left_recorder,
        policy_b=right_recorder,
        mini_hs=mini_hs,
    )
    left_player = "A"
    match_record = {
        "match_id": f"arena-{match_seed}-{left_agent.name}-vs-{right_agent.name}",
        "seed": match_seed,
        "agent_a": left_label,
        "agent_b": right_label,
        "deck_a": left_deck,
        "deck_b": right_deck,
        "winner": match.winner,
        "turns": match.turns,
        "termination": match.termination,
        "total_actions": match.total_actions,
        "action_turns": match.action_turns,
        "pass_actions": match.pass_actions,
        "score_a": _result_score(match.winner, left_player),
        "decisions": decisions,
    }
    trajectories = []
    for step in match.trajectory:
        player = str(step.get("player", "A"))
        is_left = player == "A"
        trajectories.append({
            "match_id": match_record["match_id"],
            "turn": step["turn"],
            "player": player,
            "action_number": step.get("action_number", 1),
            "agent": left_label if is_left else right_label,
            "phi_30d": step.get("phi_30d"),
            "outcome_z": _result_score(match.winner, player),
            "termination": match.termination,
            "chosen_action": step.get("action"),
        })
    return match_record, trajectories


def run_mirrored_tournament(
    agents: Mapping[str, ArenaAgent],
    *,
    num_pairs: int,
    seed: int,
    max_turns: int = 30,
    mini_hs: bool = True,
    same_deck: bool = True,
    deck_by_agent: Mapping[str, str] | None = None,
    matches_path: str | Path | None = None,
    trajectories_path: str | Path | None = None,
) -> dict[str, Any]:
    if len(agents) < 2:
        raise ValueError("at least two agents are required")
    if isinstance(num_pairs, bool) or not isinstance(num_pairs, int) or num_pairs < 1:
        raise ValueError("num_pairs must be a positive integer")
    if max_turns < 1:
        raise ValueError("max_turns must be positive")
    if not same_deck and deck_by_agent is None:
        raise ValueError("deck_by_agent is required when same_deck is false")
    deck_names = tuple(_DECK_TEMPLATES)
    names = tuple(agents)
    assignments = {
        name: (deck_by_agent or {}).get(name, deck_names[index % len(deck_names)])
        for index, name in enumerate(names)
    }
    if any(deck not in _DECK_TEMPLATES for deck in assignments.values()):
        raise ValueError("deck_by_agent contains an unknown deck")

    output_paths = [Path(path) for path in (matches_path, trajectories_path) if path is not None]
    if len(set(output_paths)) != len(output_paths):
        raise ValueError("matches and trajectories outputs must use different paths")
    for path in output_paths:
        if path.exists():
            raise FileExistsError(path)

    match_records: list[dict[str, Any]] = []
    trajectory_records: list[dict[str, Any]] = []
    ratings = {name: 1000.0 for name in names}
    totals = {
        name: {
            "wins": 0.0,
            "losses": 0.0,
            "draws": 0,
            "decisive": 0,
            "score": 0.0,
            "latencies": [],
            "tokens": 0,
            "fallbacks": 0,
            "decisions": 0,
            "actions": 0,
            "action_turns": 0,
            "first_actions": 0,
            "first_passes": 0,
        }
        for name in names
    }
    deck_stats = {
        deck: {
            name: {"wins": 0.0, "losses": 0.0, "draws": 0, "score": 0.0, "games": 0}
            for name in names
        }
        for deck in deck_names
    }
    pairs = [(names[i], names[j]) for i in range(len(names)) for j in range(i + 1, len(names))]
    for matchup_index, (agent_a_name, agent_b_name) in enumerate(pairs):
        agent_a, agent_b = agents[agent_a_name], agents[agent_b_name]
        matchup_decks = deck_names if same_deck else (assignments[agent_a_name],)
        for deck_index, deck_name in enumerate(matchup_decks):
            for pair_index in range(num_pairs):
                base_seed = seed * 1_000_003 + (matchup_index * len(matchup_decks) + deck_index) * num_pairs + pair_index
                for swap in (False, True):
                    if swap:
                        left_agent, right_agent = agent_b, agent_a
                        left_deck = right_deck = deck_name if same_deck else assignments[agent_b_name]
                    else:
                        left_agent, right_agent = agent_a, agent_b
                        left_deck = right_deck = deck_name if same_deck else assignments[agent_a_name]
                    record, trajectories = _agent_match(
                        left_agent,
                        right_agent,
                        left_deck,
                        right_deck,
                        match_seed=base_seed,
                        max_turns=max_turns,
                        mini_hs=mini_hs,
                        left_label=agent_a_name if not swap else agent_b_name,
                        right_label=agent_b_name if not swap else agent_a_name,
                    )
                    match_records.append(record)
                    trajectory_records.extend(trajectories)
                    score_left = _result_score(record["winner"], "A")
                    score_right = 1.0 - score_left
                    score_a, score_b = (score_left, score_right) if not swap else (score_right, score_left)
                    expected_a = 1.0 / (1.0 + 10.0 ** ((ratings[agent_b_name] - ratings[agent_a_name]) / 400.0))
                    delta = 32.0 * (score_a - expected_a)
                    ratings[agent_a_name] += delta
                    ratings[agent_b_name] -= delta
                    for name, score in ((agent_a_name, score_a), (agent_b_name, score_b)):
                        totals[name]["score"] += score
                        totals[name]["wins"] += float(score == 1.0)
                        totals[name]["losses"] += float(score == 0.0)
                        totals[name]["draws"] += int(score == 0.5)
                        totals[name]["decisive"] += int(score != 0.5)
                        deck_stats[deck_name][name]["score"] += score
                        deck_stats[deck_name][name]["wins"] += float(score == 1.0)
                        deck_stats[deck_name][name]["losses"] += float(score == 0.0)
                        deck_stats[deck_name][name]["draws"] += int(score == 0.5)
                        deck_stats[deck_name][name]["games"] += 1
                    for item in record["decisions"]:
                        name = item["agent"]
                        decision = item["decision"]
                        totals[name]["decisions"] += 1
                        totals[name]["latencies"].append(float(decision["latency_ms"]))
                        totals[name]["tokens"] += int(decision["prompt_tokens"]) + int(decision["completion_tokens"])
                        totals[name]["fallbacks"] += int(decision["fallback_reason"] is not None)
                    for step in trajectories:
                        name = step["agent"]
                        totals[name]["actions"] += 1
                        if step.get("action_number") == 1:
                            totals[name]["action_turns"] += 1
                            totals[name]["first_actions"] += 1
                            totals[name]["first_passes"] += int(step["chosen_action"]["kind"] == "pass")

    leaderboard = []
    for name, stats in totals.items():
        games = int(stats["wins"] + stats["losses"] + stats["draws"])
        decisions = max(1, stats["decisions"])
        leaderboard.append({
            "agent": name,
            "wins": int(stats["wins"]),
            "losses": int(stats["losses"]),
            "draws": int(stats["draws"]),
            "win_rate": stats["score"] / games if games else 0.0,
            "decisive_rate": stats["decisive"] / games if games else 0.0,
            "elo": round(ratings[name], 2),
            "mean_latency_ms": sum(stats["latencies"]) / len(stats["latencies"]) if stats["latencies"] else 0.0,
            "tokens": int(stats["tokens"]),
            "fallback_rate": stats["fallbacks"] / decisions,
            "mean_actions_per_turn": stats["actions"] / stats["action_turns"] if stats["action_turns"] else 0.0,
            "first_action_pass_rate": stats["first_passes"] / stats["first_actions"] if stats["first_actions"] else 0.0,
        })
    leaderboard.sort(key=lambda row: (-row["elo"], row["agent"]))

    deck_leaderboard = {
        deck: [
            {
                "agent": name,
                "wins": int(stats["wins"]),
                "losses": int(stats["losses"]),
                "draws": int(stats["draws"]),
                "win_rate": stats["score"] / stats["games"] if stats["games"] else 0.0,
                "games": stats["games"],
            }
            for name, stats in by_agent.items()
        ]
        for deck, by_agent in deck_stats.items()
    }
    for rows in deck_leaderboard.values():
        rows.sort(key=lambda row: (-row["win_rate"], row["agent"]))

    if matches_path is not None:
        Path(matches_path).write_text(
            "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in match_records),
            encoding="utf-8",
        )
    if trajectories_path is not None:
        Path(trajectories_path).write_text(
            "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in trajectory_records),
            encoding="utf-8",
        )
    return {
        "matches": match_records,
        "leaderboard": leaderboard,
        "num_matches": len(match_records),
        "num_pairs": num_pairs,
        "same_deck": same_deck,
        "deck_leaderboard": deck_leaderboard,
    }


__all__ = [
    "ArenaAgent",
    "AgentDecision",
    "CVaRAgent",
    "GatedLLMAgent",
    "StrategyAgent",
    "predefined_decks",
    "run_mirrored_tournament",
]
