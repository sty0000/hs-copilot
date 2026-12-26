from dataclasses import replace

import pytest

from app.game import engine
from app.game.engine import Action, Card, GameState, apply_action, legal_actions, replay_turn


def twins():
    return [Card("t", "双子", attack=1, health=h) for h in (1, 3)]


def removal():
    return GameState(hand=[Card("kill", "刺杀", cost=1, effects={"single_removal"})],
                     opponent_board=twins())


def rejected(state, action):
    assert apply_action(state, action) == state
    assert replay_turn(state, [action]) is None


def test_removal_enumerates_and_removes_exactly_one_offline_target():
    state = removal()
    options = [a for a in legal_actions(state) if a.kind == "play"]
    assert [a.target for a in options] == ["t", "t"]
    assert len({engine._action_key(a) for a in options}) == 2
    for i, action in enumerate(options):
        assert action.target_ref == engine.ActionRef(None, "opponent", "PLAY", i + 1)
        assert f"对方第{i + 1}" in action.description
        after = replay_turn(state, [action])
        assert after.mana == 0 and not after.hand
        assert after.opponent_board == [state.opponent_board[1 - i]]
    assert state == removal()


@pytest.mark.parametrize("target", [None, "enemy_board", "enemy_hero", "missing", "t"])
def test_removal_invalid_or_ambiguous_target_keeps_card_and_mana(target):
    state = removal()
    rejected(state, Action("play", "kill", target))
    state.opponent_board.clear()
    assert not any(a.kind == "play" for a in legal_actions(state))


def test_explicit_reference_must_match_every_field_and_be_unique():
    state = removal()
    state.opponent_board[0].instance_id = "a"
    state.opponent_board[1].instance_id = "b"
    action = next(a for a in legal_actions(state) if a.kind == "play")
    for change in (dict(instance_id=None), dict(instance_id="b"), dict(position=2),
                   dict(controller="me"), dict(zone="HAND"), dict(position=True)):
        rejected(state, replace(action, target_ref=replace(action.target_ref, **change)))
    state.opponent_board[1].instance_id = "a"
    rejected(state, action)
    assert not any(a.kind == "play" for a in legal_actions(state))


def test_instance_source_preserved_across_hand_play_and_attack():
    expensive = Card("c", "冲锋", cost=2, attack=2, health=3, tags={"Charge"}, instance_id="a")
    state = GameState(hand=[expensive, replace(expensive, cost=1, instance_id="b")])
    rejected(state, Action("play", "c"))
    play, = [a for a in legal_actions(state) if a.kind == "play"]
    assert "手牌第2" in play.description
    after = apply_action(state, play)
    assert after.hand == [expensive] and after.board[0].instance_id == "b"
    attack, = [a for a in legal_actions(after) if a.kind == "attack"]
    assert attack.source_ref == engine.ActionRef("b", "me", "PLAY", 1)
    rejected(after, replace(attack, source_ref=play.source_ref))
    assert replay_turn(state, [play, attack]).opponent_health == 28


@pytest.mark.parametrize("kind", ["hero_attack", "attack", "hero_power", "play"])
def test_targeted_damage_selects_second_enemy_and_ready_attacker(kind):
    state = GameState(mana=2, board=twins(), opponent_board=twins(),
                      hero_weapon_attack=1, hero_weapon_durability=1,
                      hero_power_available=True, hero_power_damage=1,
                      hand=[Card("bolt", "飞弹", effects={"direct_damage"})])
    state.board[0].can_attack = False
    state.board[1].deathrattle_draw = 1
    action, = [a for a in legal_actions(state) if a.kind == kind and a.target == "t"
               and a.target_ref.controller == "opponent" and a.target_ref.position == 2]
    after = apply_action(state, action)
    assert [c.health for c in after.opponent_board] == [1, 2]
    if kind == "attack":
        assert [c.health for c in after.board] == [1, 2]
        assert "我方第2" in action.description
        rejected(state, replace(action, source_ref=None))
    if kind in ("play", "hero_power"):
        friendly = replace(action, target_ref=engine.ActionRef(None, "me", "PLAY", 2))
        after = apply_action(state, friendly)
        assert after.opponent_board == state.opponent_board
        assert after.board[1].health == 2


def test_buff_and_legacy_equivalence_respect_controller():
    state = GameState(board=twins(), opponent_board=twins(),
                      hand=[Card("buff", "强化", effects={"buff"}, buff_attack=3)])
    buff = [a for a in legal_actions(state) if a.kind == "play"][1]
    after = apply_action(state, buff)
    assert [c.attack for c in after.board] == [1, 4]
    assert after.opponent_board == state.opponent_board
    state.board = [Card("t", "双子", health=1, instance_id=i) for i in ("a", "b")]
    assert apply_action(state, Action("play", "buff", "t")).board[0].attack == 3
    state.hand = [Card("bolt", "飞弹", effects={"direct_damage", "minion_only"})]
    state.opponent_board = [replace(state.board[0], instance_id="c")]
    rejected(state, Action("play", "bolt", "t"))


@pytest.mark.parametrize("alias", [None, "enemy_board", "enemy_hero"])
def test_legacy_aoe_aliases(alias):
    state = GameState(hand=[Card("wave", "风暴", effects={"aoe"})], opponent_board=twins())
    after = replay_turn(state, [Action("play", "wave", alias)])
    assert [c.health for c in after.opponent_board] == [2]


def test_unknown_positions_do_not_invent_numbers_or_bypass_taunts():
    state = removal()
    for card in state.opponent_board:
        card.position_known = False
        card.tags.add("Taunt")
    state.board = [Card("t", "双子", attack=1, health=1, position_known=False)]
    state.hero_weapon_attack = state.hero_weapon_durability = 1
    assert [a.kind for a in legal_actions(state)] == ["pass"]
    state.opponent_board.pop()
    attack, = [a for a in legal_actions(state) if a.kind == "attack"]
    assert not attack.target_ref.position_known and not attack.source_ref.position_known
    assert "我方" in attack.description and "对方" in attack.description and "第" not in attack.description
    assert not apply_action(state, attack).opponent_board


def test_old_hand_position_or_controller_cannot_bind_to_replacement():
    state = removal()
    state.mana = 2
    state.hand = [replace(state.hand[0], instance_id=i) for i in ("a", "b")]
    state.opponent_board[0].instance_id = "c"
    state.opponent_board[1].instance_id = "d"
    first, _, _, second = [a for a in legal_actions(state) if a.kind == "play"]
    after = apply_action(state, first)
    rejected(after, second)
    refreshed, = [a for a in legal_actions(after) if a.kind == "play"]
    assert refreshed.source_ref.instance_id == "b" and refreshed.target_ref.instance_id == "d"
    assert not replay_turn(state, [first, refreshed]).opponent_board
    after.board = after.opponent_board
    after.opponent_board = [replace(after.board[0], instance_id="e")]
    rejected(after, refreshed)


def test_legacy_damage_does_not_retarget_when_one_side_has_unknown_positions():
    state = GameState(hand=[Card("bolt", "飞弹", effects={"direct_damage", "minion_only"})],
                      board=twins(), opponent_board=twins()[:1])
    for card in state.board:
        card.position_known = False
    rejected(state, Action("play", "bolt", "t"))
