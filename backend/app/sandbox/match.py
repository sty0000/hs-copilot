from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Callable, Protocol

from app.game.engine import Action, GameState, apply_action, legal_actions


class ActionPolicy(Protocol):
    def choose_action(self, state: GameState, legal: list[Action]) -> int: ...


@dataclass(slots=True)
class SandboxMatch:
    winner: str
    turns: int
    trajectory: list[dict[str, Any]]


@dataclass(slots=True)
class StrategyPolicy:
    """Small deterministic CPU policy; it may only select an allowed index."""

    strategy: str = "节奏"

    def choose_action(self, state: GameState, legal: list[Action]) -> int:
        if not legal:
            raise ValueError("A policy cannot choose from an empty legal-action list")

        def score(action: Action) -> tuple[float, int]:
            if action.kind == "pass":
                return (0.0, 0)
            value = float(action.attack)
            if action.kind == "play":
                card = next((item for item in state.hand if item.card_id == action.card_id), None)
                value += (card.attack + card.health * 0.25 if card else 0.0)
                if card and "direct_damage" in card.effects and action.target == "enemy_hero":
                    value += 5.0 if self.strategy in {"快攻", "aggressive"} else 2.0
            if action.target == "enemy_hero":
                value += 3.0 if self.strategy in {"快攻", "aggressive"} else 1.0
            return (value, -legal.index(action))

        return max(range(len(legal)), key=lambda index: score(legal[index]))


@dataclass(slots=True)
class MockModel:
    """Deterministic model-shaped stub returning a legal action-list index."""

    preferred_kind: str = "play"

    def predict_action_index(self, state: GameState, legal_actions: list[Action]) -> int:
        return next((index for index, action in enumerate(legal_actions)
                     if action.kind == self.preferred_kind), 0)

    def choose_action(self, state: GameState, legal: list[Action]) -> int:
        return self.predict_action_index(state, legal)


def _flip_perspective(state: GameState, next_turn: int | None = None) -> GameState:
    """View the same public game state from the other player's perspective."""
    turn = next_turn if next_turn is not None else state.turn
    return GameState(
        turn=turn,
        mana=min(turn, 10),
        hero_health=state.opponent_health,
        opponent_health=state.hero_health,
        hand=[],
        board=[card for card in state.opponent_board],
        opponent_board=[card for card in state.board],
        deck_size=state.opponent_deck_size,
        opponent_deck_size=state.deck_size,
        fatigue=state.fatigue,
        current_player="me",
        match_id=state.match_id,
        game_over=state.game_over,
        game_mode=state.game_mode,
        ranked_deck_id=None,
    )


def _select_index(policy: ActionPolicy | Callable[[GameState, list[Action]], int],
                  state: GameState, options: list[Action]) -> int:
    choose = getattr(policy, "choose_action", policy)
    index = choose(state, options)
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(options):
        raise ValueError(f"Policy returned illegal action index {index!r}")
    return index


def run_match(
    left: GameState,
    right: GameState | None = None,
    max_turns: int = 10,
    policy_a: ActionPolicy | Callable[[GameState, list[Action]], int] | None = None,
    policy_b: ActionPolicy | Callable[[GameState, list[Action]], int] | None = None,
) -> SandboxMatch:
    """Run an alternating, headless match; a policy can only return a legal index.

    The compact game engine represents a single side's view. The ``right`` state
    supplies player B's private opening hand/deck; public health and boards remain
    synchronized by flipping the active player's perspective after each move.
    """
    if max_turns < 1:
        raise ValueError("max_turns must be at least 1")
    policies = (policy_a or StrategyPolicy("快攻"), policy_b or StrategyPolicy("控场"))
    state_a = left.copy()
    state_a.turn = max(1, state_a.turn)
    state_a.mana = min(state_a.turn, 10)
    state_b_private = (right or GameState()).copy()
    state_a.opponent_health = state_b_private.hero_health
    state_a.opponent_board = state_b_private.board
    state_a.opponent_deck_size = state_b_private.deck_size
    state_b_hand = state_b_private.hand
    state_b_deck = state_b_private.deck_size
    trajectory: list[dict[str, Any]] = []

    for turn in range(1, max_turns + 1):
        state_a.turn = turn
        state_a.mana = min(turn, 10)
        for player, policy in enumerate(policies):
            if state_a.hero_health <= 0 or state_a.opponent_health <= 0:
                winner = "B" if state_a.hero_health <= 0 else "A"
                return SandboxMatch(winner, turn - 1, trajectory)

            if player == 0:
                actor_state = state_a
            else:
                actor_state = _flip_perspective(state_a, turn)
                actor_state.hand = state_b_hand
                actor_state.deck_size = state_b_deck
                actor_state.mana = min(turn, 10)

            options = legal_actions(actor_state)
            index = _select_index(policy, actor_state, options)
            action = options[index]
            changed = apply_action(actor_state, action)
            if player == 0:
                state_a = changed
            else:
                state_b_hand = changed.hand
                state_b_deck = changed.deck_size
                # Convert B's post-action view back to A's canonical view, retaining A's hand/mana.
                canonical = _flip_perspective(changed, turn)
                canonical.hand = state_a.hand
                canonical.mana = state_a.mana
                canonical.deck_size = state_a.deck_size
                canonical.opponent_deck_size = changed.deck_size
                state_a = canonical

            trajectory.append({
                "turn": turn,
                "player": "A" if player == 0 else "B",
                "legal_action_index": index,
                "legal_action_count": len(options),
                "action": asdict(action),
                "hero_health": state_a.hero_health,
                "opponent_health": state_a.opponent_health,
            })
            if state_a.hero_health <= 0 or state_a.opponent_health <= 0:
                winner = "B" if state_a.hero_health <= 0 else "A"
                return SandboxMatch(winner, turn, trajectory)

    return SandboxMatch("draw", max_turns, trajectory)


def run_batch(
    games: int = 10,
    max_turns: int = 10,
    policy_a: ActionPolicy | Callable[[GameState, list[Action]], int] | None = None,
    policy_b: ActionPolicy | Callable[[GameState, list[Action]], int] | None = None,
) -> dict[str, Any]:
    if games < 1:
        raise ValueError("games must be at least 1")
    matches = [run_match(GameState(match_id=f"sandbox-{index}"), GameState(), max_turns,
                         policy_a, policy_b) for index in range(games)]
    wins_a = sum(match.winner == "A" for match in matches)
    wins_b = sum(match.winner == "B" for match in matches)
    return {
        "games": games,
        "wins_a": wins_a,
        "wins_b": wins_b,
        "draws": games - wins_a - wins_b,
        "win_rate_a": wins_a / games,
        "win_rate_b": wins_b / games,
        "matches": [asdict(match) for match in matches],
    }
