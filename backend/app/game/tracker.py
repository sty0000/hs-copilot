"""Public counters. Hidden zones contribute only anonymous timing and source."""
from __future__ import annotations

import time
from collections import Counter
from typing import TYPE_CHECKING, Any

from hearthstone.enums import CardType, GameTag as T, SpellSchool, Zone

from .mechanics import CONSTRUCTED_RACES, DETERMINISTIC_CREATED_CARDS, RAFAAM_CARD_IDS

if TYPE_CHECKING:
    from .engine import StreamingStateAdapter


# Trigger families, not identities or a claim about the active format's card pool.
TRIGGERS = ("spell", "minion", "attack", "other")
_CONSTRUCTED_SCHOOLS = {
    SpellSchool.ARCANE, SpellSchool.FIRE, SpellSchool.FROST,
    SpellSchool.NATURE, SpellSchool.HOLY, SpellSchool.SHADOW, SpellSchool.FEL,
}
_QUEST_TAGS = (T.QUEST, T.SIDE_QUEST, T.QUESTLINE)
_AURA_TAGS = (T.SIGIL, T.OBJECTIVE, T.OBJECTIVE_AURA, T.PALADIN_AURA, T.RITUAL)
_TITAN_USED_TAGS = (T.TITAN_ABILITY_USED_1, T.TITAN_ABILITY_USED_2, T.TITAN_ABILITY_USED_3)
_OLD_GOD_USED_TAGS = (*_TITAN_USED_TAGS, T.ACTIVATABLE_MINION_ABILITY_USED_4)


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
        herald = max(int(tags.get(T.HERALD, 0)), int(tags.get(T.HERALD_COLOSSAL_AMOUNT, 0)))
        imbue = max(int(tags.get(T.IMBUE, 0)), int(tags.get(T.IMBUE_SUB_COUNTER, 0)))
        # Also inspect public active hero power & player-owned PLAY/HAND entities for Herald/Imbue counters.
        hp_eid = tags.get(T.HERO_POWER_ENTITY)
        if isinstance(hp_eid, int):
            hp_tags = adapter._entity_tags.get(hp_eid, {})
            imbue = max(imbue, int(hp_tags.get(T.IMBUE, 0)), int(hp_tags.get(T.IMBUE_SUB_COUNTER, 0)))
        for ent_id, ent_tags in adapter._entity_tags.items():
            if ent_tags.get(T.CONTROLLER) != pid:
                continue
            ezone = ent_tags.get(T.ZONE)
            if ezone == Zone.PLAY or (side == "me" and ezone == Zone.HAND):
                herald = max(herald, int(ent_tags.get(T.HERALD_COLOSSAL_AMOUNT, 0)))
                if ent_tags.get(T.CARDTYPE) == CardType.HERO_POWER:
                    imbue = max(imbue, int(ent_tags.get(T.IMBUE, 0)), int(ent_tags.get(T.IMBUE_SUB_COUNTER, 0)))
        if herald > 0:
            bucket["herald"] = herald
        if imbue > 0:
            bucket["imbue"] = imbue
        max_res = int(tags.get(T.MAXRESOURCES, 0))
        if max_res > 0 and max_res != 10:
            bucket["max_mana_cap"] = max_res

    for side in ("me", "opponent"):
        bucket = result[side]
        if counters.spells_played[side] > 0:
            bucket["spells_played"] = counters.spells_played[side]
        schools = sorted(counters.spell_schools[side])
        if schools:
            bucket["spell_schools"] = schools
        school_counts = {k: v for k, v in sorted(counters.spell_school_counts[side].items()) if v > 0}
        if school_counts:
            bucket["spell_school_counts"] = school_counts
        if counters.dark_gift_entities[side]:
            bucket["dark_gifts"] = len(counters.dark_gift_entities[side])
        if counters.last_turn_tribes[side]:
            bucket["kindred_tribes"] = sorted(counters.last_turn_tribes[side])
        if counters.last_turn_schools[side]:
            bucket["kindred_schools"] = sorted(counters.last_turn_schools[side])
        if counters.minion_mana_spent[side] > 0:
            bucket["minion_mana_spent"] = counters.minion_mana_spent[side]
        if counters.deathrattles_summoned[side] > 0:
            bucket["deathrattles_summoned"] = counters.deathrattles_summoned[side]
        if counters.rafaam_played[side]:
            bucket["rafaam_played"] = len(counters.rafaam_played[side])
        if counters.true_shuffles[side] > 0:
            bucket["shuffles_in"] = counters.true_shuffles[side]
        pieces = counters.starship_pieces[side]
        if pieces:
            bucket["starship"] = {
                "count": len(pieces),
                "attack": sum(max(0, int(p["attack"])) for p in pieces),
                "health": sum(max(0, int(p["health"])) for p in pieces),
                "pieces": [p["card_id"] for p in pieces if p.get("card_id")],
            }
    return result


def _active_effects(adapter: StreamingStateAdapter) -> dict[str, list[dict[str, Any]]]:
    """Collect public active Quests, Auras/Rituals, Locations, Titans/Old Gods, and Dormant minions."""
    out: dict[str, list[dict[str, Any]]] = {"me": [], "opponent": []}
    if adapter._my_player_id is None:
        return out
    for eid, tags in sorted(adapter._entity_tags.items()):
        controller = tags.get(T.CONTROLLER)
        if controller not in adapter._player_entities.values():
            continue
        side = "me" if controller == adapter._my_player_id else "opponent"
        zone = tags.get(T.ZONE)
        kind = tags.get(T.CARDTYPE)
        cid = adapter._entity_cards.get(eid) or None
        if side == "opponent" and eid in adapter._concealed_ids:
            cid = None
        if cid and cid.strip().upper() in {"", "?", "UNKNOWN", "UNKNOWN_CARD"}:
            cid = None

        if zone == Zone.SECRET:
            if any(tags.get(tag) for tag in _QUEST_TAGS):
                if not cid:
                    continue
                row: dict[str, Any] = {
                    "kind": "quest",
                    "card_id": cid,
                    "progress": max(0, int(tags.get(T.QUEST_PROGRESS, 0))),
                    "total": max(0, int(tags.get(T.QUEST_PROGRESS_TOTAL, 0))),
                }
                reward_dbf = tags.get(T.QUEST_REWARD_DATABASE_ID)
                if isinstance(reward_dbf, int) and 0 < reward_dbf < 2**31:
                    row["reward_dbf_id"] = reward_dbf
                elif cid in DETERMINISTIC_CREATED_CARDS:
                    row["reward_card_id"] = DETERMINISTIC_CREATED_CARDS[cid]
                out[side].append(row)
            elif any(tags.get(tag) for tag in _AURA_TAGS):
                if not cid:
                    continue
                turns_left = int(tags.get(T.OBJECTIVE_COUNTDOWN, 0))
                if turns_left <= 0:
                    raw_sd = int(tags.get(T.TAG_SCRIPT_DATA_NUM_1, 0))
                    if 0 < raw_sd <= 10:
                        turns_left = raw_sd
                row = {"kind": "aura", "card_id": cid}
                if turns_left > 0:
                    row["turns_left"] = turns_left
                out[side].append(row)
            continue

        if zone != Zone.PLAY or not cid:
            continue
        if kind == CardType.LOCATION:
            dur_base = int(tags.get(T.DURABILITY) or tags.get(T.HEALTH) or 0)
            dur = max(0, dur_base - int(tags.get(T.DAMAGE, 0)))
            cd = max(0, int(tags.get(T.LOCATION_ACTION_COOLDOWN, 0)))
            if dur > 0:
                out[side].append({"kind": "location", "card_id": cid, "durability": dur, "cooldown": cd})
        elif kind == CardType.MINION:
            if tags.get(T.OLD_GOD):
                used = sum(1 for tag in _OLD_GOD_USED_TAGS if tags.get(tag))
                out[side].append({
                    "kind": "old_god", "card_id": cid,
                    "remaining_abilities": max(0, 4 - used), "total_abilities": 4,
                })
            elif tags.get(T.TITAN):
                used = sum(1 for tag in _TITAN_USED_TAGS if tags.get(tag))
                out[side].append({
                    "kind": "titan", "card_id": cid,
                    "remaining_abilities": max(0, 3 - used), "total_abilities": 3,
                })
            if tags.get(T.DORMANT):
                raw_sd = int(tags.get(T.TAG_SCRIPT_DATA_NUM_1, 0))
                row = {"kind": "dormant", "card_id": cid}
                if 0 < raw_sd <= 10:
                    row["turns_left"] = raw_sd
                out[side].append(row)
    return out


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
        self.true_shuffles: dict[str, int] = {"me": 0, "opponent": 0}
        self.spells_played: dict[str, int] = {"me": 0, "opponent": 0}
        self.spell_schools: dict[str, set[str]] = {"me": set(), "opponent": set()}
        self.spell_school_counts: dict[str, Counter[str]] = {"me": Counter(), "opponent": Counter()}
        self.minion_mana_spent: dict[str, int] = {"me": 0, "opponent": 0}
        self.deathrattles_summoned: dict[str, int] = {"me": 0, "opponent": 0}
        self.rafaam_played: dict[str, set[str]] = {"me": set(), "opponent": set()}
        self.dark_gift_entities: dict[str, set[int]] = {"me": set(), "opponent": set()}
        self.last_turn_tribes: dict[str, set[str]] = {"me": set(), "opponent": set()}
        self.current_turn_tribes: dict[str, set[str]] = {"me": set(), "opponent": set()}
        self.last_turn_schools: dict[str, set[str]] = {"me": set(), "opponent": set()}
        self.current_turn_schools: dict[str, set[str]] = {"me": set(), "opponent": set()}
        self.starship_pieces: dict[str, list[dict[str, Any]]] = {"me": [], "opponent": []}
        self.launched_starships: set[int] = set()
        self.opponent_known_deck: dict[int, str] = {}
        self.deck_order: dict[str, dict[str, list[tuple[int | None, str]]]] = {
            "me": {"top": [], "bottom": []},
            "opponent": {"top": [], "bottom": []},
        }
        self.enemy_fatigue = 0
        # Keep non-quest effects in the existing analysis safety gate. None
        # means a public non-secret effect, {} an untested anonymous slot.
        self.secrets: dict[int, dict[str, int] | None] = {}
        self.secret_probes: dict[int, list[dict[str, Any]]] = {}

    def checkpoint(self) -> dict[str, Any]:
        """Take a lightweight rollback snapshot before a Rewind card resolves."""
        return {
            "plays": list(self.plays),
            "deaths": list(self.deaths),
            "returns": list(self.returns),
            "shuffles": list(self.shuffles),
            "true_shuffles": self.true_shuffles.copy(),
            "spells_played": self.spells_played.copy(),
            "spell_schools": {k: set(v) for k, v in self.spell_schools.items()},
            "spell_school_counts": {k: Counter(v) for k, v in self.spell_school_counts.items()},
            "minion_mana_spent": self.minion_mana_spent.copy(),
            "deathrattles_summoned": self.deathrattles_summoned.copy(),
            "rafaam_played": {k: set(v) for k, v in self.rafaam_played.items()},
            "dark_gift_entities": {k: set(v) for k, v in self.dark_gift_entities.items()},
            "last_turn_tribes": {k: set(v) for k, v in self.last_turn_tribes.items()},
            "current_turn_tribes": {k: set(v) for k, v in self.current_turn_tribes.items()},
            "last_turn_schools": {k: set(v) for k, v in self.last_turn_schools.items()},
            "current_turn_schools": {k: set(v) for k, v in self.current_turn_schools.items()},
            "starship_pieces": {k: [row.copy() for row in v] for k, v in self.starship_pieces.items()},
            "launched_starships": set(self.launched_starships),
            "opponent_known_deck": self.opponent_known_deck.copy(),
            "deck_order": {s: {"top": list(d["top"]), "bottom": list(d["bottom"])} for s, d in self.deck_order.items()},
            "enemy_fatigue": self.enemy_fatigue,
            "secrets": {eid: (row.copy() if row is not None else None) for eid, row in self.secrets.items()},
            "secret_probes": {eid: [p.copy() for p in rows] for eid, rows in self.secret_probes.items()},
        }

    def restore(self, saved: dict[str, Any]) -> None:
        """Restore pre-Rewind counters so a rewound timeline branch never double-counts."""
        self.plays = list(saved["plays"])
        self.deaths = list(saved["deaths"])
        self.returns = list(saved["returns"])
        self.shuffles = list(saved["shuffles"])
        self.true_shuffles = saved["true_shuffles"].copy()
        self.spells_played = saved["spells_played"].copy()
        self.spell_schools = {k: set(v) for k, v in saved["spell_schools"].items()}
        self.spell_school_counts = {k: Counter(v) for k, v in saved["spell_school_counts"].items()}
        self.minion_mana_spent = saved["minion_mana_spent"].copy()
        self.deathrattles_summoned = saved["deathrattles_summoned"].copy()
        self.rafaam_played = {k: set(v) for k, v in saved["rafaam_played"].items()}
        self.dark_gift_entities = {k: set(v) for k, v in saved["dark_gift_entities"].items()}
        self.last_turn_tribes = {k: set(v) for k, v in saved["last_turn_tribes"].items()}
        self.current_turn_tribes = {k: set(v) for k, v in saved["current_turn_tribes"].items()}
        self.last_turn_schools = {k: set(v) for k, v in saved["last_turn_schools"].items()}
        self.current_turn_schools = {k: set(v) for k, v in saved["current_turn_schools"].items()}
        self.starship_pieces = {k: [row.copy() for row in v] for k, v in saved["starship_pieces"].items()}
        self.launched_starships = set(saved["launched_starships"])
        self.opponent_known_deck = saved["opponent_known_deck"].copy()
        self.deck_order = {s: {"top": list(d["top"]), "bottom": list(d["bottom"])} for s, d in saved["deck_order"].items()}
        self.enemy_fatigue = saved["enemy_fatigue"]
        self.secrets = {eid: (row.copy() if row is not None else None) for eid, row in saved["secrets"].items()}
        self.secret_probes = {eid: [p.copy() for p in rows] for eid, rows in saved["secret_probes"].items()}

    def begin_side_turn(self, side: str) -> None:
        """Rotate current-turn tribes & spell schools into last-turn Kindred window."""
        self.last_turn_tribes[side] = self.current_turn_tribes[side]
        self.current_turn_tribes[side] = set()
        self.last_turn_schools[side] = self.current_turn_schools[side]
        self.current_turn_schools[side] = set()

    def record_minion_play(self, side: str, eid: int, card_id: str | None, cost: int | None,
                           race_val: int | None, has_deathrattle: bool) -> None:
        if cost is not None and cost > 0:
            self.minion_mana_spent[side] += int(cost)
        if race_val and int(race_val) in CONSTRUCTED_RACES:
            self.current_turn_tribes[side].add(CONSTRUCTED_RACES[int(race_val)])
        if card_id and card_id in RAFAAM_CARD_IDS:
            self.rafaam_played[side].add(card_id)

    def record_starship_piece_death(self, side: str, eid: int, card_id: str | None, attack: int, health: int) -> None:
        if not any(row["entity_id"] == eid for row in self.starship_pieces[side]):
            self.starship_pieces[side].append({
                "entity_id": eid, "card_id": card_id,
                "attack": max(0, int(attack)), "health": max(0, int(health)),
            })

    def launch_starship(self, side: str, eid: int) -> None:
        if eid not in self.launched_starships:
            self.launched_starships.add(eid)
            self.starship_pieces[side].clear()

    def push_deck_order(self, side: str, position: str, card_id: str, entity_id: int | None = None) -> None:
        if position not in ("top", "bottom") or not card_id:
            return
        if entity_id is not None:
            for key in ("top", "bottom"):
                self.deck_order[side][key] = [
                    entry for entry in self.deck_order[side][key] if entry[0] != entity_id
                ]
        bucket = self.deck_order[side][position]
        if position == "top":
            bucket.insert(0, (entity_id, card_id))
        else:
            bucket.append((entity_id, card_id))
        if len(bucket) > 6:
            if position == "top":
                del bucket[6:]
            else:
                del bucket[:-6]

    def consume_deck_leave(self, side: str, entity_id: int | None = None, card_id: str | None = None) -> None:
        top = self.deck_order[side]["top"]
        bottom = self.deck_order[side]["bottom"]
        if entity_id is not None:
            for bucket in (top, bottom):
                for idx, (eid, _) in enumerate(bucket):
                    if eid == entity_id:
                        bucket.pop(idx)
                        return
        cid = card_id or None
        if cid:
            for bucket in (top, bottom):
                for idx, (eid, known_cid) in enumerate(bucket):
                    if (entity_id is None or eid is None) and known_cid == cid:
                        bucket.pop(idx)
                        return

    def trim_deck_order(self, side: str, remaining_size: int) -> None:
        """Reconcile known top/bottom markers when remaining deck size shrinks below marker count."""
        size = max(0, int(remaining_size))
        if size == 0:
            self.clear_deck_order(side)
            return
        top = self.deck_order[side]["top"]
        bottom = self.deck_order[side]["bottom"]
        if len(top) > size:
            del top[size:]
        overflow = len(top) + len(bottom) - size
        if overflow > 0:
            del bottom[:overflow]

    def clear_deck_order(self, side: str) -> None:
        self.deck_order[side]["top"].clear()
        self.deck_order[side]["bottom"].clear()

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
                self.spell_school_counts[side][school.name] += 1
                self.current_turn_schools[side].add(school.name)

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
        adapter._flush_pending_starships()
        adapter._flush_staged_deck_reveals()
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
            htags = adapter._entity_tags.get(card.entity_id, {})
            if htags.get(T.PREPARED) or htags.get(T.PREPARE_REVEALED):
                slot["prepared"] = True
            if htags.get(T.ASSEMBLED_MINION):
                slot["assembled"] = True
            if htags.get(T.HAS_DARK_GIFT):
                slot["dark_gift"] = True
            if htags.get(T.SHATTERED):
                slot["shattered"] = True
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

        opp_known_counts = Counter(
            cid for eid, cid in self.opponent_known_deck.items()
            if cid and adapter._entity_tags.get(eid, {}).get(T.ZONE) == Zone.DECK
            and adapter._entity_tags.get(eid, {}).get(T.CONTROLLER) != adapter._my_player_id
        )
        opponent_known_deck = [
            {"card_id": cid, "count": count}
            for cid, count in sorted(opp_known_counts.items())
        ]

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
            "active_effects": _active_effects(adapter) if visible else {"me": [], "opponent": []},
            "opponent_known_deck": opponent_known_deck if visible else [],
            "deck_order": {
                side: {
                    "top": [cid for _, cid in self.deck_order[side]["top"]],
                    "bottom": [cid for _, cid in self.deck_order[side]["bottom"]],
                }
                for side in ("me", "opponent")
            } if visible else {"me": {"top": [], "bottom": []}, "opponent": {"top": [], "bottom": []}},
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
