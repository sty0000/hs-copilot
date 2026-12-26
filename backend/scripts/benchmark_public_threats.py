"""CPU-only paired Mini-HS evaluation with an in-memory reference catalog."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, replace
import json
from pathlib import Path
import random
import sys
from time import perf_counter

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.game import Card, GameState, Route
from app.game.public_threats import assess_threats
from app.game.scenario_eval import evaluate_routes_with_cvar, prior_event_probabilities
from app.knowledge import KnowledgeStore
from app.sandbox.match import StrategyPolicy, run_match


CONTEXT = {"GameType": "GT_VS_AI", "FormatType": "FT_WILD", "BuildNumber": "1"}
EVENTS = ("face", "clear", "develop", "none")


def fixtures():
    """Synthetic effects and independent scoring labels. No draw or shuffle effects."""
    catalog = {}
    for i in range(11):
        cid = f"body{i}"
        catalog[cid] = ("develop", Card(cid, cid, cost=1 + i % 5, attack=2 + i % 4,
                                        health=2 + i % 3, card_type="MINION"))
    for i in range(4):
        cid = f"heal{i}"
        catalog[cid] = ("none", Card(cid, cid, cost=2 + i % 3, damage=3, effects={"heal"}, card_type="SPELL"))
    burn = ["CS2_029", "CS2_024", "EX1_238", "CS2_075", "EX1_539"]
    clear = ["CS2_093", "CS2_032", "EX1_400", "CS2_062", "CS1_112"]
    for i, cid in enumerate(burn):
        catalog[cid] = ("face", Card(cid, cid, cost=1 + i, damage=2 + i,
                                     effects={"direct_damage"}, card_type="SPELL"))
    for i, cid in enumerate(clear):
        catalog[cid] = ("clear", Card(cid, cid, cost=2 + i, damage=2 + i, effects={"aoe"}, card_type="SPELL"))
    shared = [f"body{i}" for i in range(8)] + ["heal0", "heal1"]
    extra = ["body8", "body9", "body10", "heal2", "heal3"]
    decks = [(shared + extension + family) * 2 for extension in ([], extra) for family in (burn, clear)]
    return catalog, decks


def references(store, catalog, decks):
    ids = {key: index for index, key in enumerate(sorted(catalog), 1)}
    store.import_cards([{"id": key, "dbfId": ids[key], "type": card.card_type}
                        for key, (_, card) in catalog.items()], patch="1")
    for index, deck in enumerate(decks):
        store.upsert_archetype(f"sample{index}", {"build": 1, "format": "wild",
                                                "cards": [ids[key] for key in deck]})


def deal(catalog, keys, side, rng):
    # Assign per-type copy IDs before shuffling. The same public card carries
    # the same ID scheme in every reference deck, independent of its position.
    copies = Counter()
    cards = []
    for key in keys:
        copies[key] += 1
        cards.append(replace(catalog[key][1], instance_id=f"{side}.{key}.{copies[key]}"))
    rng.shuffle(cards)
    return GameState(hand=cards[:3], deck=cards[3:], deck_size=len(cards) - 3)


@dataclass(frozen=True)
class Observation:
    turn: int
    remaining: int
    prior: dict[str, float]
    posterior: dict[str, float] | None
    changed: bool
    lookup_ms: float
    base_ms: float
    posterior_ms: float


class PairedPolicy:
    """Score the same legal moves twice, returning just one arm's decision."""

    def __init__(self, store, enabled):
        self.store = store
        self.enabled = enabled
        self.observations = []

    def choose_action(self, state, legal):
        # All legal first actions, including pass. No wall-clock search cutoff.
        routes = [Route(str(i), [action], 0) for i, action in enumerate(legal)]

        def select(matrix):
            anchors = evaluate_routes_with_cvar(state, routes, threat_matrix=matrix)
            return max(anchors, key=lambda i: (anchors[i].j_risk, -i))

        start = perf_counter()
        baseline = select(None)
        before = perf_counter()
        matrix, _ = assess_threats(self.store, tuple(state.opponent_played_cards),
                                   state.opponent_deck_size, None, CONTEXT)
        after = perf_counter()
        candidate = select(matrix) if matrix else baseline
        end = perf_counter()
        posterior = {e.threat: e.probability for e in matrix.estimates} if matrix else None
        self.observations.append(Observation(
            state.turn, state.opponent_deck_size, prior_event_probabilities(state), posterior,
            baseline != candidate, (after - before) * 1000, (before - start) * 1000,
            ((end - after) if matrix else (before - start)) * 1000,
        ))
        return candidate if self.enabled else baseline


def expected_brier(prediction, truth):
    """Expected multi-class Brier under a random draw from the actual remaining multiset."""
    return 1 + sum(prediction[k] ** 2 - 2 * prediction[k] * truth[k] for k in EVENTS)


def score_draws(observations, hidden_categories):
    # The fixture only removes from the top. Use the scorer's unobserved
    # suffix, once per turn, never the opponent's next public play.
    scores = []
    used = set()
    for row in observations:
        if row.turn in used or row.remaining == 0 or row.posterior is None:
            continue
        if not 0 < row.remaining <= len(hidden_categories):
            raise ValueError("inconsistent draw count")
        used.add(row.turn)
        counts = Counter(hidden_categories[-row.remaining:])
        truth = {k: counts[k] / row.remaining for k in EVENTS}
        scores.append((expected_brier(row.prior, truth), expected_brier(row.posterior, truth)))
    return scores


def _play(store, hero, other, seat, enabled):
    policy = PairedPolicy(store, enabled)
    players = [(hero, policy), (other, StrategyPolicy())]
    (left, a), (right, b) = players[seat], players[1 - seat]
    match = run_match(left, right, max_turns=60, mini_hs=True, public_history=True, policy_a=a, policy_b=b)
    if match.termination == "truncated_draw":
        raise RuntimeError("unfinished pair")
    score = 0.5 if match.winner == "draw" else float(match.winner == "AB"[seat])
    return score, policy.observations


def summarize(rows, scores, pairs):
    n = len(rows)
    hits = sum(r.posterior is not None for r in rows)
    valid = sum(active for _, _, active in pairs)
    base = sum(a for a, _, _ in pairs)
    adapted = sum(b for _, b, _ in pairs)
    prior = sum(a for a, _ in scores) / len(scores) if scores else None
    posterior = sum(b for _, b in scores) / len(scores) if scores else None
    return {
        "decisions": n, "active": hits, "fallback": n - hits,
        "activation_rate": hits / n if n else None, "fallback_rate": (n - hits) / n if n else None,
        "changed": sum(r.changed for r in rows),
        "mean_lookup_ms": sum(r.lookup_ms for r in rows) / n if n else None,
        "mean_base_ms": sum(r.base_ms for r in rows) / n if n else None,
        "mean_adapted_ms": sum(r.lookup_ms + r.posterior_ms for r in rows) / n if n else None,
        "draw_pairs": len(scores), "prior_brier": prior, "posterior_brier": posterior,
        "brier_reduction": prior - posterior if scores else None,
        "game_pairs": len(pairs), "active_pairs": valid, "base_points": base, "adapted_points": adapted,
        "base_draws": sum(a == 0.5 for a, _, _ in pairs), "adapted_draws": sum(b == 0.5 for _, b, _ in pairs),
        "net_points": adapted - base if valid and hits else None,
    }


def benchmark(seeds: int) -> dict:
    if not 1 <= seeds <= 100:
        raise ValueError("expected 1..100 seeds")
    catalog, decks = fixtures()
    store = KnowledgeStore(":memory:")
    rows, scores, pairs = [], [], []
    try:
        references(store, catalog, decks)
        for seed in range(seeds):
            for index, deck in enumerate(decks):
                hero = deal(catalog, decks[0], "x", random.Random(f"player/{seed}"))
                other = deal(catalog, deck, "y", random.Random(f"opponent/{seed}/{index}"))
                hidden = [catalog[card.card_id][0] for card in other.deck]
                for seat in (0, 1):
                    baseline, trace = _play(store, hero, other, seat, False)
                    adapted, _ = _play(store, hero, other, seat, True)
                    pairs.append((baseline, adapted, any(row.posterior for row in trace)))
                    rows.extend(trace)
                    scores.extend(score_draws(trace, hidden))
    finally:
        store.connection.close()
    return {"schema_version": 1, "synthetic": True, "seeds": seeds,
            "reference_sizes": [len(deck) for deck in decks], **summarize(rows, scores, pairs)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=int, default=2)
    print(json.dumps(benchmark(parser.parse_args().seeds), allow_nan=False, sort_keys=True))
