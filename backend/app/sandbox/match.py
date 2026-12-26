from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from typing import Any, Callable, Protocol

from app.game.engine import Action, Card, GameState, apply_action, legal_actions
from app.game.risk_eval import phi


class ActionPolicy(Protocol):
    def choose_action(self, state: GameState, legal: list[Action]) -> int: ...


@dataclass(slots=True)
class SandboxMatch:
    winner: str
    turns: int
    trajectory: list[dict[str, Any]]
    termination: str = "draw"
    total_actions: int = 0
    action_turns: int = 0
    pass_actions: int = 0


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
            hits_face = action.target == "enemy_hero" and action.target_ref is None
            if action.kind == "play":
                if action.source_ref is not None:
                    card = state.hand[action.source_ref.position - 1]
                else:
                    copies = [item for item in state.hand if item.card_id == action.card_id]
                    card = copies[0] if len(copies) == 1 else None
                value += (card.attack + card.health * 0.25 if card else 0.0)
                # Preserve the old face bonus only for previously face-targetable AoEs.
                if card and action.target == "enemy_board" and "aoe" in card.effects:
                    hits_face = ({"direct_damage", "aoe_enemies"} <= card.effects
                                 and "minion_only" not in card.effects)
                if card and "direct_damage" in card.effects and hits_face:
                    value += 5.0 if self.strategy in {"快攻", "aggressive"} else 2.0
            if hits_face:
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
        secrets=[],
        my_hero_attack=state.opponent_hero_attack,
        opponent_hero_attack=state.my_hero_attack,
        current_player="me",
        match_id=state.match_id,
        game_over=state.game_over,
        game_mode=state.game_mode,
        ranked_deck_id=None,
        played_cards=[],
        hero_power_cost=state.hero_power_cost,
        hero_power_damage=state.hero_power_damage,
        hero_power_available=state.hero_power_available,
    )


def _select_index(policy: ActionPolicy | Callable[[GameState, list[Action]], int],
                  state: GameState, options: list[Action]) -> int:
    choose = getattr(policy, "choose_action", policy)
    # Never lend policies an engine-owned object, even during a callback. A
    # retained observation must stay redacted after the engine draws a card.
    actor_state = replace(state, deck=[]).copy()
    index = choose(actor_state, [replace(action) for action in options])
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(options):
        raise ValueError(f"Policy returned illegal action index {index!r}")
    return index


def _resolve_action(state: GameState, action: Action, decks: list[list[Card]], player: int) -> GameState:
    """Only the authoritative transition can draw an identified card."""
    changed = apply_action(replace(state, deck=decks[player]), action)
    decks[player], changed.deck = changed.deck, []
    return changed


class _PublicPlays:
    """Track confirmed original plays privately and expose only their card IDs."""

    def __init__(self, players: tuple[GameState, GameState]):
        self._originals: dict[str, tuple[int, str]] = {}
        self._played: list[list[str]] = [[], []]
        for player, state in enumerate(players):
            for card in (*state.hand, *state.deck):
                key = card.instance_id
                if not isinstance(key, str) or not key.strip() or key in self._originals:
                    raise ValueError("public history requires globally unique hand and deck instance IDs")
                self._originals[key] = player, card.card_id

    def record(self, player: int, action: Action, changed: GameState) -> None:
        if action.kind != "play" or action.source_ref is None:
            return
        key = action.source_ref.instance_id
        # A rejected action leaves the source in hand. A bounced replay has
        # already consumed its original observation, unlike a second copy.
        if not key or any(card.instance_id == key for card in changed.hand):
            return
        if self._originals.get(key) == (player, action.card_id):
            _, card_id = self._originals.pop(key)
            self._played[player].append(card_id)

    def opponent_of(self, player: int) -> list[str]:
        return self._played[1 - player].copy()


def _run_mini_hs_match(
    left: GameState,
    right: GameState | None,
    max_turns: int,
    policies: tuple[ActionPolicy | Callable[[GameState, list[Action]], int], ...],
    max_actions_per_turn: int,
    public_history: bool,
) -> SandboxMatch:
    """Run deterministic per-player turns with draw, fatigue, refresh, and hero power."""
    initial_a = left.copy()
    initial_b = (right or GameState()).copy()
    history = _PublicPlays((initial_a, initial_b)) if public_history else None
    if history is not None:
        for initial in (initial_a, initial_b):
            initial.match_id = initial.ranked_deck_id = None
    start_turn = max(1, initial_a.turn)
    health = [initial_a.hero_health, initial_b.hero_health]
    hands = [initial_a.hand, initial_b.hand]
    boards = [initial_a.board, initial_b.board]
    decks = [initial_a.deck.copy(), initial_b.deck.copy()]
    deck_sizes = [
        len(decks[0]) if decks[0] else max(0, initial_a.deck_size),
        len(decks[1]) if decks[1] else max(0, initial_b.deck_size),
    ]
    fatigue = [initial_a.fatigue, initial_b.fatigue]
    max_mana = [
        min(10, initial_a.mana if initial_a.mana > 0 else start_turn),
        min(10, initial_b.mana if initial_b.mana > 0 else start_turn),
    ]
    mana = list(max_mana)
    hero_attack = [initial_a.my_hero_attack, initial_b.my_hero_attack]
    secrets = [list(initial_a.secrets), list(initial_b.secrets)]
    played_cards: list[list[str]] = [[], []]
    hero_power = [
        (initial_a.hero_power_cost, initial_a.hero_power_damage or 1, initial_a.hero_power_available),
        (initial_b.hero_power_cost, initial_b.hero_power_damage or 1, initial_b.hero_power_available),
    ]
    trajectory: list[dict[str, Any]] = []
    total_actions = action_turns = pass_actions = 0

    def make_view(player: int, turn: int) -> GameState:
        opponent = 1 - player
        return GameState(
            turn=turn,
            mana=mana[player],
            hero_health=health[player],
            opponent_health=health[opponent],
            hand=hands[player],
            board=boards[player],
            opponent_board=boards[opponent],
            deck=[],
            deck_size=deck_sizes[player],
            opponent_deck_size=deck_sizes[opponent],
            fatigue=fatigue[player],
            secrets=secrets[player],
            my_hero_attack=hero_attack[player],
            opponent_hero_attack=hero_attack[opponent],
            current_player="me",
            match_id=initial_a.match_id,
            game_over=health[player] <= 0 or health[opponent] <= 0,
            game_mode=initial_a.game_mode,
            ranked_deck_id=initial_a.ranked_deck_id if player == 0 else initial_b.ranked_deck_id,
            played_cards=played_cards[player],
            opponent_played_cards=history.opponent_of(player) if history is not None else [],
            hero_power_cost=hero_power[player][0],
            hero_power_damage=hero_power[player][1],
            hero_power_available=hero_power[player][2],
        )

    def finish(winner: str, turn: int, termination: str) -> SandboxMatch:
        return SandboxMatch(
            winner,
            turn,
            trajectory,
            termination,
            total_actions=total_actions,
            action_turns=action_turns,
            pass_actions=pass_actions,
        )

    def begin_turn(player: int, turn: int) -> str | None:
        actor = make_view(player, turn)
        if decks[player]:
            drawn = decks[player].pop(0)
            deck_sizes[player] = len(decks[player])
            if len(hands[player]) < 10:
                hands[player].append(drawn)
        elif deck_sizes[player] > 0:
            # A count without card identities denotes an unknown non-fatigue draw.
            deck_sizes[player] -= 1
        else:
            fatigue[player] += 1
            health[player] -= fatigue[player]
            if health[player] <= 0:
                return "fatigue"
        for minion in actor.board:
            minion.attacks_remaining = 2 if "Windfury" in minion.tags else 1
            minion.can_attack = True
            minion.can_attack_face = True
        hero_power[player] = (hero_power[player][0], hero_power[player][1], True)
        mana[player] = min(10, max_mana[player])
        return None

    for round_index in range(max_turns):
        turn = start_turn + round_index
        for player in (0, 1):
            if health[0] <= 0 or health[1] <= 0:
                return finish("A" if health[0] > 0 else "B", turn - 1, "lethal")
            if round_index:
                max_mana[player] = min(10, max_mana[player] + 1)
            mana[player] = max_mana[player]

            termination = begin_turn(player, turn)
            if termination:
                return finish("B" if player == 0 else "A", turn - 1, termination)

            action_turns += 1
            opponent = 1 - player
            for action_number in range(max_actions_per_turn):
                actor_state = make_view(player, turn)
                options = legal_actions(actor_state)
                if not options:
                    break
                phi_before = list(phi(actor_state))
                # A forced pass ends the turn without consuming a policy decision.
                forced_pass = all(action.kind == "pass" for action in options)
                index = 0 if forced_pass else _select_index(policies[player], actor_state, options)
                action = options[index]
                changed = _resolve_action(actor_state, action, decks, player)
                if history is not None:
                    history.record(player, action, changed)
                health[player] = changed.hero_health
                health[opponent] = changed.opponent_health
                hands[player] = changed.hand
                boards[player] = changed.board
                boards[opponent] = changed.opponent_board
                deck_sizes[player] = changed.deck_size
                fatigue[player] = changed.fatigue
                mana[player] = changed.mana
                hero_attack[player] = changed.my_hero_attack
                hero_attack[opponent] = changed.opponent_hero_attack
                secrets[player] = changed.secrets
                played_cards[player] = changed.played_cards
                hero_power[player] = (
                    changed.hero_power_cost,
                    changed.hero_power_damage,
                    changed.hero_power_available,
                )
                total_actions += 1
                pass_actions += int(action.kind == "pass")
                lethal = health[0] <= 0 or health[1] <= 0
                turn_end = lethal or action.kind == "pass" or action_number + 1 == max_actions_per_turn
                trajectory.append({
                    "turn": turn,
                    "player": "A" if player == 0 else "B",
                    "action_number": action_number + 1,
                    "legal_action_index": index,
                    "legal_action_count": len(options),
                    "action": asdict(action),
                    "phi_30d": phi_before,
                    "phi_after_30d": list(phi(changed)),
                    "is_turn_end": turn_end,
                    "hero_health": health[player],
                    "opponent_health": health[opponent],
                    "fatigue": fatigue[player],
                })
                if lethal:
                    return finish("A" if health[0] > 0 else "B", turn, "lethal")
                if turn_end:
                    break

    return finish("draw", start_turn + max_turns - 1, "truncated_draw")



def run_match(
    left: GameState,
    right: GameState | None = None,
    max_turns: int = 10,
    policy_a: ActionPolicy | Callable[[GameState, list[Action]], int] | None = None,
    policy_b: ActionPolicy | Callable[[GameState, list[Action]], int] | None = None,
    *,
    mini_hs: bool = False,
    public_history: bool = False,
    max_actions_per_turn: int = 12,
) -> SandboxMatch:
    """Run an alternating, headless match; a policy can only return a legal index.

    The compact game engine represents a single side's view. The ``right`` state
    supplies player B's private opening hand/deck; public health and boards remain
    synchronized by flipping the active player's perspective after each move.
    Opt-in mini-HS public history requires opaque instance IDs assigned
    independently of shuffle order, seed and deck selection by the caller.
    """
    if max_turns < 1:
        raise ValueError("max_turns must be at least 1")
    if isinstance(max_actions_per_turn, bool) or not isinstance(max_actions_per_turn, int) or max_actions_per_turn < 1:
        raise ValueError("max_actions_per_turn must be a positive integer")
    policies = (policy_a or StrategyPolicy("快攻"), policy_b or StrategyPolicy("控场"))
    if public_history and not mini_hs:
        raise ValueError("public_history requires mini_hs")
    if mini_hs:
        return _run_mini_hs_match(left, right, max_turns, policies, max_actions_per_turn, public_history)
    state_a = left.copy()
    start_turn = max(1, state_a.turn)
    state_a.turn = start_turn
    state_a.mana = min(state_a.mana if state_a.mana > 0 else start_turn, 10)
    state_b_private = (right or GameState()).copy()
    state_a.opponent_health = state_b_private.hero_health
    state_a.opponent_board = state_b_private.board
    decks = [state_a.deck, state_b_private.deck]
    state_a.deck = []
    state_a.deck_size = len(decks[0]) or state_a.deck_size
    state_a.opponent_deck_size = len(decks[1]) or state_b_private.deck_size
    state_b_hand = state_b_private.hand
    state_b_deck = state_a.opponent_deck_size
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
            changed = _resolve_action(actor_state, action, decks, player)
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
                "phi_after_30d": list(phi(changed)),
                "is_turn_end": True,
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
