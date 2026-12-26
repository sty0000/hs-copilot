"""Compare immediate attack outcomes from the public board at decision time."""
from __future__ import annotations

from hearthstone.enums import CardType, GameTag as T, Zone

from .engine import GameState, apply_action, legal_actions
from .live_projection import BUILD
from .replay_combat import combat_supported, compare_order, strike
from .replay_diff import Replay, Snapshot, STATIC_BUFFS, _card, _has_deathrattle, _mechanic, _stat_metadata


UNMODELED_DAMAGE = (
    T.HEALTH_MINIMUM, T.CANT_DAMAGE, T.CANT_BE_DESTROYED, T.HERO_CANT_BE_DESTROYED,
    T.INCOMING_DAMAGE_CAP, T.OUTGOING_COMBAT_DAMAGE_CAP, T.INCOMING_COMBAT_DAMAGE_CAP,
)


def _ordinary_board(pre: Snapshot, me: int, other: int) -> bool:
    for owner in (me, other):
        board = pre.board(owner)
        if len(board) > 7 or [e.tag(T.ZONE_POSITION) for e in board] != list(range(1, len(board) + 1)):
            return False
    for e in pre.entities.values():
        if e.zone == Zone.SECRET:
            return False
        if e.zone != Zone.PLAY or e.kind in (CardType.GAME, CardType.PLAYER):
            continue
        if e.owner not in (me, other) or e.tag(T.AURA) or e.tag(T.SECRET):
            return False
        if e.kind == CardType.ENCHANTMENT:
            unit = pre.entities.get(e.tag(T.ATTACHED))
            if (not unit or unit.zone != Zone.PLAY or unit.kind != CardType.MINION or unit.owner != e.owner
                    or e.card_id not in STATIC_BUFFS or not _stat_metadata(e)):
                return False
        elif e.kind == CardType.WEAPON:
            if e.card_id not in {"CS2_082", "CS2_080"} or e.tag(T.TRIGGER_VISUAL) or _has_deathrattle(e):
                return False
        elif e.kind in (CardType.MINION, CardType.HERO):
            if (not e.card_id or e.hp <= 0 or _mechanic(e) or e.tag(T.UNTOUCHABLE)
                    or any(e.tag(t) for t in UNMODELED_DAMAGE)
                    or (e.kind == CardType.HERO and e.tag(T.DIVINE_SHIELD))
                    or e.tag(T.CANT_BE_ATTACKED) or e.tag(T.IMMUNE_WHILE_ATTACKING)
                    or (e.tag(T.TRIGGER_VISUAL) and e.card_id not in {"CORE_ICC_210", "CORE_CFM_790"})):
                return False
            if e.kind == CardType.MINION and (T.ATK not in e.tags or e.tag(T.ATK) < 0):
                return False
        elif e.kind != CardType.HERO_POWER:
            return False
    return True


def _diagnose(pre: Snapshot, source: int, target: int, *, sequences=None) -> dict | str:
    """No post-state, recorded outcome, skip reason, hand or future draw is an input."""
    actor = pre.entities.get(source)
    if (not actor or actor.zone != Zone.PLAY or actor.kind != CardType.MINION
            or actor.tag(T.CANT_ATTACK) or actor.tag(T.AUTO_ATTACK) or actor.tag(T.RUSH) or actor.tag(T.FORGETFUL)
            or actor.tag(T.ALL_TARGETS_RANDOM) or actor.owner not in (1, 2)):
        return "source"
    me, other = actor.owner, 3 - actor.owner
    if (pre.turn <= 0 or len(pre.players) != 2 or not pre.player(me) or not pre.player(other)
            or not pre.player(me).tag(T.CURRENT_PLAYER) or pre.player(other).tag(T.CURRENT_PLAYER)):
        return "turn"
    if not _ordinary_board(pre, me, other):
        return "board"
    hero, enemy = pre.hero(me), pre.hero(other)
    if any(not h or h.kind != CardType.HERO or h.zone != Zone.PLAY or h.owner != owner
           for h, owner in ((hero, me), (enemy, other))):
        return "hero"
    friends, enemies = pre.board(me), pre.board(other)
    advanced = sequences is not None and combat_supported(pre, me, other)
    state = GameState(
        turn=pre.turn, hero_health=hero.hp, hero_armor=hero.tag(T.ARMOR),
        opponent_health=enemy.hp, opponent_armor=enemy.tag(T.ARMOR),
        board=[_card(e) for e in friends], opponent_board=[_card(e) for e in enemies],
        deck_size=0, opponent_deck_size=0, hero_power_available=False,
    )
    # This projection has no draws or triggered effects. Discard any branch
    # where a deathrattle would need to resolve, including the recorded target.
    for card in state.board + state.opponent_board:
        card.deathrattle_enemy_hero_damage = card.deathrattle_draw = 0
    pending = {str(e.eid) for e in friends + enemies if _has_deathrattle(e)}
    targets = {str(e.eid): e.position + 1 for e in enemies}
    # The engine heals the attacking minion's hero only.
    defending_lifesteal = {
        str(e.eid) for e in enemies
        if e.tag(T.LIFESTEAL) or (sequences is not None and e.card_id == "CORE_ICC_214")
    }
    targets["enemy_hero"] = 0
    recorded = "enemy_hero" if target == enemy.eid else str(target)
    actual, alternatives = None, []
    blocked = {}
    for action in legal_actions(state):
        if action.kind != "attack" or action.card_id != str(source):
            continue
        if action.target in defending_lifesteal and not advanced:
            blocked[action.target] = "lifesteal"
            continue
        after = strike(state, action) if advanced else apply_action(state, action)
        if not pending.issubset({c.card_id for c in after.board + after.opponent_board}):
            blocked[action.target] = "deathrattle"
            continue
        result = {
            "target": targets[action.target],
            "damage": enemy.hp + enemy.tag(T.ARMOR) - after.opponent_health - after.opponent_armor,
            "board_margin": sum(c.attack for c in after.board) - sum(c.attack for c in after.opponent_board),
        }
        if action.target == recorded:
            actual = result
        else:
            alternatives.append(result)
    if actual is None:
        return blocked.get(recorded, "target" if alternatives or blocked else "source")
    if advanced:
        order = compare_order(state, actor, recorded, friends, targets, pending)
        if order:
            sequences.append({"turn": pre.turn, "player": me, **order})
    if not alternatives:
        # Prefer the first unsupported legal trade in public board order.
        return next(iter(blocked.values()), "no_alternative")
    return {"turn": pre.turn, "player": me, "attacker": actor.position + 1,
            "actual": actual, "alternatives": alternatives}


def _compare(pre: Snapshot, source: int, target: int) -> dict | None:
    result = _diagnose(pre, source, target)
    return result if isinstance(result, dict) else None


def detailed_coach(replay: Replay, *, game: int, check=lambda: None, build="unknown") -> dict:
    """Map one complete, independently parsed game back to its selected ordinal."""
    if (type(game) is not int or game < 1 or replay.games != 1
            or replay.completed_games != {1} or replay.errors):
        raise ValueError("expected one complete game")
    lessons, skipped = [], []
    sequences = [] if build == str(BUILD) else None
    for cp in replay.checkpoints:
        check()
        if cp.game != 1:
            raise ValueError("unexpected game boundary")
        if cp.kind != "ATTACK":
            continue
        result = _diagnose(cp.pre, cp.source, cp.target, sequences=sequences)
        if isinstance(result, dict):
            lessons.append({"game": game, **result})
        else:
            actor = cp.pre.entities.get(cp.source)
            player = actor.owner if actor and actor.zone == Zone.PLAY and actor.owner in (1, 2) else 0
            skipped.append({"game": game, "turn": max(0, cp.pre.turn), "player": player, "reason": result})
    report = {"schema": "attack-coach-v2", "game": game, "completed_games": 1,
              "attacks": len(lessons) + len(skipped), "lessons": lessons, "skipped": skipped}
    if sequences is not None:
        report.update(schema="attack-coach-v3", sequences=[{"game": game, **row} for row in sequences])
    return report


def coach(replay: Replay) -> dict:
    completed = replay.completed_games - {error.get("game") for error in replay.errors}
    report = {"schema": "attack-coach-v1", "completed_games": len(completed), "attacks": 0, "lessons": []}
    for cp in replay.checkpoints:
        if cp.game not in completed or cp.kind != "ATTACK":
            continue
        report["attacks"] += 1
        if lesson := _compare(cp.pre, cp.source, cp.target):
            report["lessons"].append({"game": cp.game, **lesson})
    return report
