"""Paired Mini-HS scores against one fixed opponent, without match traces."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from itertools import pairwise

from app.game import Action, GameState
from app.sandbox.arena import AgentDecision, StrategyAgent, predefined_decks, run_mirrored_tournament

Chooser = Callable[[str, GameState], Action | None]
GameKey = tuple[str, int, str]  # deck, match seed, candidate seat


@dataclass
class _Candidate:
    name: str
    choose: Chooser

    def select_action(self, state: GameState, legal_actions: list[Action]) -> AgentDecision:
        # The sandbox supplies the actor's redacted copy. None ends the turn.
        action = self.choose(self.name, state)
        if action is None:
            action = Action("pass")
        for index, legal in enumerate(legal_actions):
            if (action.kind, action.card_id, action.target, action.attack) == (
                legal.kind, legal.card_id, legal.target, legal.attack
            ):
                return AgentDecision(index)
        raise ValueError(f"{self.name} chose an illegal sandbox action")


def _scores(matches: list[dict], name: str, decks: list[str], pairs: int) -> dict[GameKey, float]:
    scores = {}
    seats = {(name, "baseline"): "A", ("baseline", name): "B"}
    for match in matches:
        seat = seats.get((match["agent_a"], match["agent_b"]))
        deck = match["deck_a"]
        winner = match["winner"]
        if not seat or deck != match["deck_b"] or deck not in decks or winner not in ("A", "B", "draw"):
            raise ValueError("invalid sandbox matchup or winner")
        key = deck, match["seed"], seat
        if key in scores:
            raise ValueError("duplicate sandbox game")
        scores[key] = 0.5 if winner == "draw" else float(winner == seat)
    for deck in decks:
        seeds = {seed for d, seed, _ in scores if d == deck}
        if len(seeds) != pairs or any(
            (deck, seed, seat) not in scores for seed in seeds for seat in ("A", "B")
        ):
            raise ValueError("incomplete mirrored sandbox pairs")
    return scores


def mirror_report(choose: Chooser, *, pairs: int, seed: int) -> dict:
    """Score each policy on the same schedule. Draws earn half a point."""
    decks = list(predefined_decks())
    max_turns = 30
    baseline = StrategyAgent("节奏", name="baseline")
    results = {}
    policies = {}
    # Separate two-agent tournaments keep the arena's matchup seed offset fixed.
    for name in ("rules", "beam", "cvar"):
        tournament = run_mirrored_tournament(
            {name: _Candidate(name, choose), baseline.name: baseline},
            num_pairs=pairs, seed=seed, max_turns=max_turns, mini_hs=True, same_deck=True,
        )
        scores = _scores(tournament["matches"], name, decks, pairs)
        results[name] = scores
        games = len(scores)
        wins = sum(score == 1 for score in scores.values())
        policies[name] = {
            "games": games,
            "wins": wins,
            "draws": sum(score == 0.5 for score in scores.values()),
            "losses": sum(score == 0 for score in scores.values()),
            "win_rate": wins / games,
            "score_rate": sum(scores.values()) / games,
        }

    deltas = []
    for before, after in pairwise(results):
        old, new = results[before], results[after]
        if old.keys() != new.keys():
            raise ValueError("sandbox schedules differ across policies")
        changes = [new[key] - old[key] for key in old]
        deltas.append({
            "before": before,
            "after": after,
            "games": len(changes),
            "improved": sum(change > 0 for change in changes),
            "unchanged": changes.count(0),
            "regressed": sum(change < 0 for change in changes),
            "score_delta": sum(changes) / len(changes),
            "win_rate_delta": policies[after]["win_rate"] - policies[before]["win_rate"],
        })
    return {
        "scope": "mini_hs_sandbox",
        "baseline": f"StrategyAgent({baseline.strategy})",
        "seed": seed,
        "pairs_per_deck": pairs,
        "decks": decks,
        "max_turns": max_turns,
        "policies": policies,
        "paired_deltas": deltas,
    }
