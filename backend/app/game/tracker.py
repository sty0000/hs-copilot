"""Public counters. Hidden zones contribute only anonymous timing and source."""
from __future__ import annotations

import time
from collections import Counter
from typing import TYPE_CHECKING, Any

from hearthstone.enums import CardType, GameTag as T, SpellSchool, Zone

if TYPE_CHECKING:
    from .engine import StreamingStateAdapter


# Trigger families, not identities or a claim about the active format's card pool.
TRIGGERS = ("spell", "minion", "attack", "other")
_CONSTRUCTED_SCHOOLS = {
    SpellSchool.ARCANE, SpellSchool.FIRE, SpellSchool.FROST,
    SpellSchool.NATURE, SpellSchool.HOLY, SpellSchool.SHADOW, SpellSchool.FEL,
}


def _attack_summary(adapter: StreamingStateAdapter) -> tuple[list[int], list[int], list[dict[str, Any] | None]]:
    """Compute ready attack totals (minions + hero/weapon + windfury) and active weapons from public PLAY tags."""
    if adapter._my_player_id is None:
        return [0, 0], [0, 0], [None, None]
    eff = [0, 0]
    hero_atk = [0, 0]
    weapons: list[dict[str, Any] | None] = [None, None]
    for eid, tags in adapter._entity_tags.items():
        if tags.get(T.ZONE) != Zone.PLAY:
            continue
        controller = tags.get(T.CONTROLLER)
        if controller not in adapter._player_entities.values():
            continue
        idx = 0 if controller == adapter._my_player_id else 1
        kind = tags.get(T.CARDTYPE)
        if kind == CardType.WEAPON:
            atk = max(0, int(tags.get(T.ATK, 0)))
            dur_base = int(tags.get(T.DURABILITY) or tags.get(T.HEALTH) or 0)
            dur = max(0, dur_base - int(tags.get(T.DAMAGE, 0)))
            cid = None if (idx == 1 and eid in adapter._concealed_ids) else (adapter._entity_cards.get(eid) or None)
            if dur > 0 or atk > 0:
                weapons[idx] = {"card_id": cid, "attack": atk, "durability": dur}
            continue
        if kind not in (CardType.MINION, CardType.HERO):
            continue
        atk = max(0, int(tags.get(T.ATK, 0)))
        if kind == CardType.HERO:
            hero_atk[idx] = atk
        if atk <= 0 or tags.get(T.DORMANT) or tags.get(T.FROZEN) or tags.get(T.CANT_ATTACK):
            continue
        max_attacks = 4 if (tags.get(T.MEGA_WINDFURY) or int(tags.get(T.WINDFURY, 0)) >= 3) else 2 if tags.get(T.WINDFURY) else 1
        used = max(0, int(tags.get(T.NUM_ATTACKS_THIS_TURN, 0)))
        if tags.get(T.EXHAUSTED):
            remaining = 0
        else:
            remaining = max(0, max_attacks - used)
        # On the opponent's turn our minions/hero aren't exhausted; still show
        # full potential board attack when not frozen/dormant/cant-attack.
        active_side = adapter._turn_evidence
        is_side_turn = (idx == 0 and active_side == "me") or (idx == 1 and active_side == "opponent")
        multiplier = remaining if is_side_turn else max_attacks
        eff[idx] += atk * multiplier
    return eff, hero_atk, weapons


def _mechanic_counters(adapter: StreamingStateAdapter, counters: TrackerCounters) -> dict[str, dict[str, Any]]:
    """Collect active public mechanic counters per side; omit inactive zero fields."""
    if adapter._my_player_id is None:
        return {"me": {}, "opponent": {}}
    result: dict[str, dict[str, Any]] = {"me": {}, "opponent": {}}
    classes = {
        "me": adapter.matchup.public_class(adapter, adapter._my_player_id),
        "opponent": None,
    }
    opp_pid = next((pid for pid in adapter._player_entities.values() if pid != adapter._my_player_id), None)
    if opp_pid is not None:
        classes["opponent"] = adapter.matchup.public_class(adapter, opp_pid)

    for eid, pid in adapter._player_entities.items():
        side = "me" if pid == adapter._my_player_id else "opponent"
        tags = adapter._entity_tags.get(eid, {})
        bucket = result[side]
        corpses_total = int(tags.get(T.CORPSES, 0))
        corpses_spent = int(tags.get(T.CORPSES_SPENT_THIS_GAME, 0))
        corpses = max(0, corpses_total - corpses_spent)
        if corpses_total > 0 or classes[side] == "DEATHKNIGHT":
            bucket["corpses"] = corpses
        played_turn = int(tags.get(T.NUM_CARDS_PLAYED_THIS_TURN, 0))
        if played_turn > 0 and adapter._turn_evidence == side:
            bucket["cards_played_this_turn"] = played_turn
        excavate = max(int(tags.get(T.EXCAVATE_COUNTER, 0)), int(tags.get(T.CURRENT_EXCAVATE_TIER, 0)))
        if excavate > 0:
            bucket["excavate"] = excavate
        jade = int(tags.get(T.JADE_GOLEM, 0))
        if jade > 0:
            bucket["jade_golem"] = jade
        cthun_atk = int(tags.get(T.CTHUN_ATTACK_BUFF, 0))
        cthun_hp = int(tags.get(T.CTHUN_HEALTH_BUFF, 0))
        if cthun_atk > 0 or cthun_hp > 0:
            bucket["cthun"] = [6 + cthun_atk, 6 + cthun_hp]
        hp_uses = int(tags.get(T.NUM_TIMES_HERO_POWER_USED_THIS_GAME, 0))
        if hp_uses > 0:
            bucket["hero_power_uses"] = hp_uses
        if tags.get(T.ELEMENTAL_POWERED_UP):
            bucket["elemental_active"] = True

    for side in ("me", "opponent"):
        bucket = result[side]
        if counters.spells_played[side] > 0:
            bucket["spells_played"] = counters.spells_played[side]
        schools = sorted(counters.spell_schools[side])
        if schools:
            bucket["spell_schools"] = schools
    return result


def _resurrect_pool(deaths: list[tuple[int | None, str, str | None]]) -> dict[str, dict[str, Any]]:
    """Group confirmed public minion deaths per side into a resurrect pool summary."""
    out: dict[str, dict[str, Any]] = {}
    for side in ("me", "opponent"):
        counts: Counter[str] = Counter()
        unknown = 0
        for _, row_side, cid in deaths:
            if row_side != side:
                continue
            if cid:
                counts[cid] += 1
            else:
                unknown += 1
        total = sum(counts.values()) + unknown
        distinct = len(counts)
        minions = [
            {
                "card_id": cid,
                "count": count,
                "chance": round(count / total, 4) if total else 0.0,
                "distinct_chance": round(1 / distinct, 4) if distinct and not unknown else None,
            }
            for cid, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        out[side] = {
            "total": total,
            "known_total": sum(counts.values()),
            "distinct": distinct,
            "unknown_deaths": unknown,
            "minions": minions,
        }
    return out


class TrackerCounters:
    def __init__(self) -> None:
        self.turn_started: float | None = None
        self.numbered_turn: int | None = None
        # One row per resolved use, not per instance. Never retain event payloads.
        self.plays: list[tuple[int | None, str, str]] = []
        self.deaths: list[tuple[int | None, str, str | None]] = []
        self.returns: list[tuple[int | None, str, str | None, str]] = []
        self.shuffles: list[tuple[int | None, str, str | None, str]] = []
        self.spells_played: dict[str, int] = {"me": 0, "opponent": 0}
        self.spell_schools: dict[str, set[str]] = {"me": set(), "opponent": set()}
        self.enemy_fatigue = 0
        # Keep non-quest effects in the existing analysis safety gate. None
        # means a public non-secret effect, {} an untested anonymous slot.
        self.secrets: dict[int, dict[str, int] | None] = {}
        self.secret_probes: dict[int, list[dict[str, Any]]] = {}

    def start_turn(self, turn: int, *, numbered: bool = True) -> None:
        confirmed = turn if numbered and turn > 0 else None
        if self.numbered_turn is not None and (confirmed is None or confirmed < self.numbered_turn):
            for eid, evidence in self.secrets.items():
                if evidence is not None:
                    evidence.clear()
                    self.secret_probes.setdefault(eid, []).clear()
        if self.numbered_turn != confirmed:
            self.numbered_turn = confirmed
            self.turn_started = time.monotonic() if confirmed is not None else None

    def secret(self, eid: int, active: bool, *, other_effect: bool = False) -> None:
        if not active:
            self.secrets.pop(eid, None)
            self.secret_probes.pop(eid, None)
        elif other_effect:
            self.secrets[eid] = None
            self.secret_probes.pop(eid, None)
        elif self.secrets.get(eid) is None:
            self.secrets[eid] = {}
            self.secret_probes[eid] = []

    def single_secret(self) -> dict[str, int] | None:
        candidates = [row for row in self.secrets.values() if row is not None]
        return candidates[0] if len(candidates) == 1 else None

    def active_secret_ids(self) -> frozenset[int]:
        return frozenset(eid for eid, row in self.secrets.items() if row is not None)

    def record_probe(self, eids: frozenset[int], probe: dict[str, Any]) -> None:
        """Append a clean public probe to every stably active secret in eids."""
        action = probe.get("action")
        key = (
            action,
            probe.get("opp_board_space"),
            probe.get("own_has_minion"),
            probe.get("attacker_is_minion"),
            probe.get("any_minion_on_board"),
        )
        for eid in eids:
            if self.secrets.get(eid) is None:
                continue
            existing = self.secret_probes.setdefault(eid, [])
            if not any((
                p.get("action"),
                p.get("opp_board_space"),
                p.get("own_has_minion"),
                p.get("attacker_is_minion"),
                p.get("any_minion_on_board"),
            ) == key for p in existing):
                existing.append(probe.copy())

    def record_spell(self, side: str, school_val: int | None) -> None:
        self.spells_played[side] += 1
        if school_val:
            try:
                school = SpellSchool(school_val)
            except ValueError:
                return
            if school in _CONSTRUCTED_SCHOOLS:
                self.spell_schools[side].add(school.name)

    def secret_revision(self) -> tuple:
        return tuple(
            (
                eid,
                tuple(sorted(row.items())) if row is not None else None,
                tuple((p.get("action"), p.get("turn")) for p in self.secret_probes.get(eid, ())),
            )
            for eid, row in self.secrets.items()
        )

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
            slot: dict[str, Any] = {"turns": adapter.hand_turns(card), "source": card.source}
            arrival = adapter.hand_arrival(card.entity_id)
            if arrival is not None:
                slot["arrival"] = arrival
            known = adapter._public_hand_cards.get(card.entity_id)
            if known:
                slot["known_card_id"] = known
            creator_cid, creator_dbf = adapter.public_creator(card.entity_id)
            if creator_cid:
                slot["creator_card_id"] = creator_cid
            elif creator_dbf:
                slot["creator_dbf_id"] = creator_dbf
            held_cards.append(slot)

        eff_atk, hero_atk, weapons = _attack_summary(adapter)
        if adapter._my_player_id is not None:
            own_class = adapter.matchup.public_class(adapter, adapter._my_player_id)
            opp_pid = next((pid for pid in adapter._player_entities.values() if pid != adapter._my_player_id), None)
            opp_class = adapter.matchup.public_class(adapter, opp_pid) if opp_pid is not None else None
        else:
            own_class = None
            opp_class = None

        secret_slots = []
        for eid, excluded in self.secrets.items():
            if excluded is None:
                continue
            slot_data: dict[str, Any] = {
                "candidates": [key for key in TRIGGERS if key not in excluded],
                "excluded": sorted(excluded),
                "excluded_at": excluded.copy(),
            }
            probes = self.secret_probes.get(eid)
            if probes:
                slot_data["probes"] = [p.copy() for p in probes]
            creator_cid, creator_dbf = adapter.public_creator(eid)
            if creator_cid:
                slot_data["creator_card_id"] = creator_cid
            elif creator_dbf:
                slot_data["creator_dbf_id"] = creator_dbf
            secret_slots.append(slot_data)

        return {
            "has_snapshot": visible,
            "turn_number": self.numbered_turn if visible else None,
            "active_turn_side": adapter._turn_evidence if visible and not state.game_over else "unknown",
            "turn_timeout": adapter.turn_timeout if visible and not state.game_over else None,
            "format_type": adapter.format_type,
            "game_type": adapter.game_type,
            "own_class": own_class,
            "opponent_class": opp_class,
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
            "shuffle_history": [
                {"turn": turn, "side": side, "card_id": card_id, "source": source}
                for turn, side, card_id, source in self.shuffles
            ],
            "resurrect_pool": _resurrect_pool(self.deaths),
            "mechanic_counters": _mechanic_counters(adapter, self) if visible else {"me": {}, "opponent": {}},
            "board_attack": [sum(max(0, card.attack) for card in side)
                             for side in (state.board, state.opponent_board)],
            "effective_attack": eff_atk,
            "hero_attack": hero_atk,
            "weapons": weapons,
            "fatigue": [state.fatigue, self.enemy_fatigue],
            "next_fatigue": [state.fatigue + 1, self.enemy_fatigue + 1],
            "held_cards": held_cards,
            "secret_slots": secret_slots,
        }
