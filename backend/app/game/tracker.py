"""Public counters. Hidden zones contribute only anonymous timing and source."""
from __future__ import annotations

import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .engine import StreamingStateAdapter


# Trigger families, not identities or a claim about the active format's card pool.
TRIGGERS = ("spell", "minion", "attack", "other")


class TrackerCounters:
    def __init__(self) -> None:
        self.turn_started: float | None = None
        self.numbered_turn: int | None = None
        # One row per resolved use, not per instance. Never retain event payloads.
        self.plays: list[tuple[int | None, str, str]] = []
        self.deaths: list[tuple[int | None, str, str | None]] = []
        self.returns: list[tuple[int | None, str, str | None, str]] = []
        self.enemy_fatigue = 0
        # Keep non-quest effects in the existing analysis safety gate. None
        # means a public non-secret effect, {} an untested anonymous slot.
        self.secrets: dict[int, dict[str, int] | None] = {}

    def start_turn(self, turn: int, *, numbered: bool = True) -> None:
        confirmed = turn if numbered and turn > 0 else None
        if self.numbered_turn is not None and (confirmed is None or confirmed < self.numbered_turn):
            for evidence in self.secrets.values():
                if evidence is not None:
                    evidence.clear()
        if self.numbered_turn != confirmed:
            self.numbered_turn = confirmed
            self.turn_started = time.monotonic() if confirmed is not None else None

    def secret(self, eid: int, active: bool, *, other_effect: bool = False) -> None:
        if not active:
            self.secrets.pop(eid, None)
        elif other_effect:
            self.secrets[eid] = None
        elif self.secrets.get(eid) is None:
            self.secrets[eid] = {}

    def single_secret(self) -> dict[str, int] | None:
        candidates = [row for row in self.secrets.values() if row is not None]
        return candidates[0] if len(candidates) == 1 else None

    def secret_revision(self) -> tuple:
        return tuple((eid, tuple(sorted(row.items())) if row is not None else None)
                     for eid, row in self.secrets.items())

    def snapshot(self, adapter: StreamingStateAdapter) -> dict:
        state = adapter.state
        held, ordered = adapter.opponent_hand_slots()
        counts = adapter.zone_counts()
        if counts["opponent_hand"] is None:
            held, ordered = [], False
        elapsed = None
        # A temporary gap in one zone must not hide the rest of a live game.
        visible = adapter.has_zone_snapshot
        if visible and self.turn_started is not None and not state.game_over:
            elapsed = max(0, int(time.monotonic() - self.turn_started))
        held_cards = []
        for card in held:
            slot = {"turns": max(0, state.turn - card.entered_turn), "source": card.source}
            arrival = adapter.hand_arrival(card.entity_id)
            if arrival is not None:
                slot["arrival"] = arrival
            held_cards.append(slot)
        return {
            "has_snapshot": visible,
            "turn_number": self.numbered_turn if visible else None,
            "zone_counts": counts,
            "hand_order_known": ordered,
            "elapsed_seconds": elapsed,
            "play_history": [
                {"turn": turn, "side": side, "card_id": card_id}
                for turn, side, card_id in self.plays
            ],
            "death_history": [
                {"turn": turn, "side": side, "card_id": card_id}
                for turn, side, card_id in self.deaths
            ],
            "return_history": [
                {"turn": turn, "side": side, "card_id": card_id, "destination": destination}
                for turn, side, card_id, destination in self.returns
            ],
            "graveyard_history": [row.copy() for row in adapter.graveyard.rows],
            "board_attack": [sum(max(0, card.attack) for card in side)
                             for side in (state.board, state.opponent_board)],
            "fatigue": [state.fatigue, self.enemy_fatigue],
            "held_cards": held_cards,
            "secret_slots": [
                {"candidates": [key for key in TRIGGERS if key not in excluded],
                 "excluded": sorted(excluded), "excluded_at": excluded.copy()}
                for excluded in self.secrets.values() if excluded is not None
            ],
        }
