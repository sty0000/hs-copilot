"""Extra attack comparisons for a small set of verified public board effects."""
from __future__ import annotations

from hearthstone.enums import CardType, GameTag as T, Zone

from .engine import Action, GameState, apply_action, legal_actions
from .replay_diff import STATIC_BUFFS, Snapshot, _has_deathrattle


# Base statistics and combat keywords. Battlecries and end-turn effects
# cannot fire between two attacks on this subset.
_BODIES = {
    "CS2_172": (3, 2, set()), "CS2_120": (2, 3, set()), "CS2_200": (6, 7, set()),
    "CS1_042": (1, 2, {"Taunt"}), "EX1_008": (1, 1, set()), "EX1_032": (4, 5, {"Taunt"}),
    "EX1_593": (4, 4, set()), "CS2_147": (2, 4, set()), "EX1_025": (2, 4, set()),
    "EX1_025t": (2, 1, set()), "CORE_EX1_193": (1, 2, set()),
    "CORE_ICC_210": (2, 3, set()), "CORE_ULD_271": (2, 6, {"Taunt"}),
    "CORE_ICC_214": (4, 8, {"Taunt", "Deathrattle", "Lifesteal"}),
}
_BLOCK = {
    T.CANT_HEAL, T.CANT_BE_HEALED, T.HEALING_DOES_DAMAGE, T.AFFECTED_BY_HEALING_DOES_DAMAGE,
    T.ALL_HEALING_DOUBLE, T.LIFESTEAL_DAMAGES_OPPOSING_HERO, T.CURRENT_HEALING_POWER,
    T.OVERHEAL, T.IGNORE_DAMAGE, T.SILENCED, T.TO_BE_DESTROYED, T.DEATH_SPELL_OVERRIDE,
    T.EXTRA_ATTACKS_THIS_TURN, T.AUTO_ATTACK, T.ALL_TARGETS_RANDOM, T.FORGETFUL,
}
_BLOCK.update(t for t in T if t.name.startswith(("INCOMING_", "OUTGOING_"))
              and ("HEALING" in t.name or "DAMAGE" in t.name))


def combat_supported(pre: Snapshot, me: int, other: int) -> bool:
    # The caller has already checked owners, visibility, positions, auras,
    # secret slots, active player and the static enchantment metadata.
    effects = {}
    for e in pre.entities.values():
        if e.zone in (Zone.DECK, Zone.HAND):
            continue
        if e.zone != Zone.PLAY and e.eid not in pre.players and e.kind != CardType.GAME:
            continue
        if any(e.tag(t) for t in _BLOCK):
            return False
        if e.kind == CardType.ENCHANTMENT:
            effects.setdefault(e.tag(T.ATTACHED), []).append(STATIC_BUFFS[e.card_id])
    for owner in (me, other):
        hero = pre.hero(owner)
        if hero.tag(T.HEALTH) != 30 or hero.hp > 30 or hero.tag(T.ARMOR) < 0 or hero.tag(T.TRIGGER_VISUAL):
            return False
        for unit in pre.board(owner):
            if (unit.card_id not in _BODIES or unit.tag(T.DAMAGE) < 0
                    or any(unit.tag(t) not in (0, 1) for t in (T.LIFESTEAL, T.DIVINE_SHIELD, T.TAUNT, T.DEATHRATTLE))):
                return False
            attack, health, keywords = _BODIES[unit.card_id]
            for bonus, life in effects.get(unit.eid, ()):
                attack += bonus
                health += life
            if (unit.tag(T.ATK), unit.tag(T.HEALTH)) != (attack, health):
                return False
            current = unit.keywords - {"Battlecry"}
            if unit.card_id in ("EX1_008", "EX1_032"):
                if T.DIVINE_SHIELD not in unit.tags:
                    return False
                current.discard("Divine Shield")  # May already have been consumed.
            if current != keywords or _has_deathrattle(unit) != ("Deathrattle" in keywords):
                return False
            if owner == me and unit.tag(T.LIFESTEAL):
                return False
    return True


def strike(state: GameState, action: Action) -> GameState:
    """Resolve the defender's simultaneous return damage on this coach copy only."""
    after = apply_action(state, action)
    if action.target_ref is not None:
        defender = state.opponent_board[action.target_ref.position - 1]
        attacker = state.board[action.source_ref.position - 1]
        if "Lifesteal" in defender.tags and "Divine Shield" not in attacker.tags:
            after.opponent_health = min(30, after.opponent_health + defender.attack)
    return after


def compare_order(state, actor, recorded, friends, targets, pending) -> dict | None:
    """Swap two currently available attacks, rebinding each target by entity."""
    def simulate(first, second):
        board = state
        for source, target in (first, second):
            if min(board.hero_health, board.opponent_health) <= 0:
                return None
            action = next((a for a in legal_actions(board)
                           if a.kind == "attack" and (a.card_id, a.target) == (source, target)), None)
            if not action:
                return None
            board = strike(board, action)
            if not pending.issubset({c.card_id for c in board.board + board.opponent_board}):
                return None
        return {
            "damage": state.opponent_health + state.opponent_armor - board.opponent_health - board.opponent_armor,
            "board_margin": sum(c.attack for c in board.board) - sum(c.attack for c in board.opponent_board),
            "survivors": len(board.board),
        }

    first = str(actor.eid), recorded
    if actor.tag(T.NUM_TURNS_IN_PLAY) <= 0:
        return None
    for unit in friends:
        if unit.eid == actor.eid or unit.tag(T.NUM_TURNS_IN_PLAY) <= 0 or unit.tag(T.CANT_ATTACK):
            continue
        for target, position in targets.items():
            second = str(unit.eid), target
            forward = simulate(first, second)
            if forward is None:
                continue
            reverse = simulate(second, first)
            if reverse is not None and reverse != forward:
                return dict(attacker=actor.position + 1, target=targets[recorded],
                            other_attacker=unit.position + 1, other_target=position,
                            forward=forward, reverse=reverse)
    return None
