"""Tier 0 golden transitions for the deterministic subset implemented by the engine."""
from app.game.engine import Action, Card, GameState, advance_turn, apply_action, legal_actions, state_signature
from app.sandbox.match import run_match


def unit(name, attack=2, health=2, *tags, **kwargs):
    return Card(name, name, attack=attack, health=health, tags=set(tags), card_type="MINION", **kwargs)


def spell(name, *effects, damage=0):
    return Card(name, name, card_type="SPELL", effects=set(effects), damage=damage)


def step(state, kind, card_id=None, target=None):
    matches = [a for a in legal_actions(state) if (a.kind, a.card_id, a.target) == (kind, card_id, target)]
    assert len(matches) == 1
    result = apply_action(state, matches[0])
    assert all(card.health > 0 for card in result.board + result.opponent_board)
    return result


def targets(state, attacker):
    return {a.target for a in legal_actions(state) if a.kind == "attack" and a.card_id == attacker}


def test_armor_absorbs_spell_power_and_deathrattle_in_order():
    state = GameState(mana=8, opponent_armor=6, hero_power_available=True, hero_power_damage=2,
                      hand=[spell("burn", "direct_damage", damage=3)],
                      board=[unit("leper", 1, 1, deathrattle_enemy_hero_damage=2)],
                      opponent_board=[unit("guard")])
    after = step(state, "play", "burn", "enemy_hero")
    assert (after.opponent_armor, after.opponent_health) == (3, 30)
    after = step(after, "hero_power", target="enemy_hero")
    after = step(after, "attack", "leper", "guard")
    assert (after.opponent_armor, after.opponent_health) == (0, 29)
    assert state.opponent_armor == 6


def test_lifesteal_counts_absorbed_armor_but_not_shield():
    state = GameState(hero_health=18, opponent_armor=2, board=[unit("drain", 3, 4, "Lifesteal")],
                      opponent_board=[unit("shield", 1, 2, "Divine Shield")])
    assert step(state, "attack", "drain", "shield").hero_health == 18
    after = step(state, "attack", "drain", "enemy_hero")
    assert (after.hero_health, after.opponent_health, after.opponent_armor) == (21, 29, 0)


def test_weapon_attack_respects_taunt_retaliation_and_durability():
    state = GameState(hero_armor=1, hero_weapon_attack=3, hero_weapon_durability=2,
                      opponent_board=[unit("taunt", 4, 3, "Taunt")])
    assert apply_action(state, Action("hero_attack", target="enemy_hero")) == state
    after = step(state, "hero_attack", target="taunt")
    assert (after.hero_health, after.hero_armor, after.hero_weapon_durability) == (27, 0, 1)
    assert not after.hero_can_attack and not after.opponent_board
    assert apply_action(after, Action("hero_attack", target="enemy_hero")) == after
    final = step(advance_turn(after), "hero_attack", target="enemy_hero")
    assert (final.opponent_health, final.hero_weapon_attack, final.hero_weapon_durability) == (27, 0, 0)


def test_defending_hero_never_hits_back_or_consumes_durability():
    state = GameState(hero_weapon_attack=2, hero_weapon_durability=1, board=[unit("attacker")],
                      opponent_weapon_attack=9, opponent_weapon_durability=3)
    result = step(step(state, "hero_attack", target="enemy_hero"), "attack", "attacker", "enemy_hero")
    assert result.hero_health == 30 and result.board[0].health == 2
    assert result.opponent_health == 26 and result.opponent_weapon_durability == 3


def test_advance_turn_refreshes_incoming_view_and_burns_on_full_hand():
    state = GameState(mana=0, max_mana=9, hero_can_attack=False, hero_attacks_remaining=0,
                      hand=[unit(str(i)) for i in range(10)], deck=[unit("burn")], deck_size=1,
                      board=[unit("rush", 1, 3, "Rush", "Windfury", can_attack_face=False,
                                  attacks_remaining=0, can_attack=False), unit("sleep", can_attack=False)])
    after = advance_turn(state)
    assert (after.turn, after.current_player, after.mana, after.max_mana) == (2, "opponent", 10, 10)
    assert after.hero_can_attack and after.hero_attacks_remaining == 1 and after.hero_power_available
    assert all(c.can_attack and c.can_attack_face for c in after.board)
    assert [c.attacks_remaining for c in after.board] == [2, 1]
    assert not after.deck and not after.deck_size and after.hand == state.hand
    assert state.deck_size == 1 and not state.board[0].can_attack


def test_turn_draw_then_empty_deck_fatigue_and_mana_cap():
    state = GameState(max_mana=10, deck_size=1, deck=[unit("top")], hero_armor=2)
    state = advance_turn(state)
    assert state.hand[0].card_id == "top" and state.mana == 10
    state = advance_turn(advance_turn(state))
    assert (state.fatigue, state.hero_armor, state.hero_health) == (2, 0, 29)


def test_armor_and_hero_action_state_are_distinct_in_search():
    state = GameState()
    for key in ("hero_armor", "opponent_armor", "hero_weapon_attack", "hero_weapon_durability",
                "opponent_weapon_attack", "opponent_weapon_durability", "hero_attacks_remaining",
                "hero_can_attack", "max_mana"):
        other = state.copy()
        setattr(other, key, 0 if getattr(state, key) else 2)
        assert state_signature(other) != state_signature(state)
        assert other.copy() == other


def test_divine_shield_absorbs_exactly_one_hit_but_not_retaliation():
    state = GameState(board=[unit("first", 9, 4), unit("second")],
                      opponent_board=[unit("shield", 1, 3, "Divine Shield")])
    after = step(state, "attack", "first", "shield")
    assert after.board[0].health == 3
    assert after.opponent_board[0].health == 3 and "Divine Shield" not in after.opponent_board[0].tags
    assert "Divine Shield" in state.opponent_board[0].tags
    assert step(after, "attack", "second", "shield").opponent_board[0].health == 1


def test_zero_attack_retaliation_does_not_pop_divine_shield():
    # Combat with a passive defender reaches the real zero-damage path.
    state = GameState(board=[unit("shield", 2, 2, "Divine Shield")], opponent_board=[unit("wall", 0, 4)])
    after = step(state, "attack", "shield", "wall")
    assert after.board[0].health == 2 and "Divine Shield" in after.board[0].tags
    assert after.opponent_board[0].health == 2


def test_poisonous_hits_a_shield_without_killing():
    state = GameState(board=[unit("p", 1, 2, "Poisonous")],
                      opponent_board=[unit("shield", 1, 9, "Divine Shield")])
    after = step(state, "attack", "p", "shield")
    assert after.opponent_board[0].health == 9 and "Divine Shield" not in after.opponent_board[0].tags


def test_poisonous_kills_even_if_the_attacker_also_dies():
    state = GameState(board=[unit("p", 1, 1, "Poisonous")], opponent_board=[unit("giant", 8, 12)])
    after = step(state, "attack", "p", "giant")
    assert not after.board and not after.opponent_board


def test_zero_attack_poisonous_neither_attacks_nor_poisons_on_defense():
    poison = unit("p", 0, 4, "Poisonous")
    state = GameState(board=[poison], opponent_board=[unit("a")])
    assert not targets(state, "p")
    assert apply_action(state, Action("attack", "p", "a")) == state
    reverse = GameState(board=state.opponent_board, opponent_board=state.board)
    after = step(reverse, "attack", "a", "p")
    assert after.board[0].health == 2 and after.opponent_board[0].health == 2


def test_rush_cannot_bypass_face_restriction_on_replay():
    state = GameState(hand=[unit("rush", 3, 4, "Rush")], opponent_board=[unit("foe")])
    ready = step(state, "play", "rush")
    assert targets(ready, "rush") == {"foe"}
    assert apply_action(ready, Action("attack", "rush", "enemy_hero")) == ready
    after = step(ready, "attack", "rush", "foe")
    assert not after.opponent_board and after.board[0].health == 2


def test_rush_windfury_second_attack_still_cannot_hit_face():
    state = GameState(hand=[unit("rush", 2, 5, "Rush", "Windfury")],
                      opponent_board=[unit("a"), unit("b")])
    first = step(step(state, "play", "rush"), "attack", "rush", "a")
    assert targets(first, "rush") == {"b"}
    assert apply_action(first, Action("attack", "rush", "enemy_hero")) == first
    assert not step(first, "attack", "rush", "b").opponent_board


def test_charge_can_hit_face_immediately():
    ready = step(GameState(hand=[unit("quick", 3, 2, "Charge")]), "play", "quick")
    assert targets(ready, "quick") == {"enemy_hero"}
    assert step(ready, "attack", "quick", "enemy_hero").opponent_health == 27


def test_ordinary_minion_cannot_attack_on_summon():
    ready = step(GameState(hand=[unit("slow")], opponent_board=[unit("foe")]), "play", "slow")
    assert not targets(ready, "slow")
    for target in ("enemy_hero", "foe"):
        assert apply_action(ready, Action("attack", "slow", target)) == ready


def test_all_taunts_must_be_cleared_before_attacking_other_targets():
    state = GameState(board=[unit("a"), unit("b"), unit("c")],
                      opponent_board=[unit("t1", 1, 2, "Taunt"), unit("t2", 1, 2, "Taunt"), unit("free")])
    assert targets(state, "c") == {"t1", "t2"}
    assert apply_action(state, Action("attack", "c", "free")) == state
    first = step(state, "attack", "a", "t1")
    assert targets(first, "c") == {"t2"}
    assert apply_action(first, Action("attack", "c", "enemy_hero")) == first
    second = step(first, "attack", "b", "t2")
    assert targets(second, "c") == {"free", "enemy_hero"}
    assert step(second, "attack", "c", "enemy_hero").opponent_health == 28


def test_windfury_has_exactly_two_attacks_and_refreshes_next_turn():
    ready = step(GameState(hand=[unit("wind", 2, 3, "Charge", "Windfury")]), "play", "wind")
    for remaining in (1, 0):
        ready = step(ready, "attack", "wind", "enemy_hero")
        assert ready.board[0].attacks_remaining == remaining
    assert ready.opponent_health == 26 and not targets(ready, "wind")
    assert apply_action(ready, Action("attack", "wind", "enemy_hero")) == ready

    def attack_or_pass(state, legal):
        return next((i for i, a in enumerate(legal) if a.kind == "attack"), 0)

    match = run_match(ready, GameState(), max_turns=2, mini_hs=True, policy_a=attack_or_pass)
    hits = [row for row in match.trajectory if row["player"] == "A" and row["action"]["kind"] == "attack"]
    assert [(row["turn"], row["opponent_health"]) for row in hits] == [(1, 28), (1, 26), (2, 24), (2, 22)]


def test_seventh_minion_fits_but_an_eighth_cannot_spend_mana_or_leave_hand():
    state = GameState(board=[unit(str(i)) for i in range(6)], hand=[unit("seven"), unit("eight", cost=1)])
    full = step(state, "play", "seven")
    assert len(full.board) == 7 and full.mana == 1
    assert not any(a.kind == "play" for a in legal_actions(full))
    assert apply_action(full, Action("play", "eight")) == full


def test_full_board_blocks_draw_minion_and_implicit_minion_but_allows_spells():
    state = GameState(board=[unit(str(i)) for i in range(7)], deck=[unit("top")], deck_size=1,
                      hand=[unit("battlecry", effects={"draw"}), Card("plain", "plain", health=1),
                            spell("cycle", "draw")])
    assert [a.card_id for a in legal_actions(state) if a.kind == "play"] == ["cycle"]
    for name in ("battlecry", "plain"):
        assert apply_action(state, Action("play", name)) == state
    after = step(state, "play", "cycle")
    assert len(after.board) == 7 and after.hand[-1].card_id == "top" and after.deck_size == 0


def test_full_hand_burns_exactly_the_top_card_on_deathrattle_draw():
    state = GameState(hand=[unit(str(i)) for i in range(10)], board=[unit("loot", 2, 1, deathrattle_draw=1)],
                      deck=[unit("burn"), unit("next")], deck_size=2,
                      mana=2, hero_power_available=True, hero_power_damage=1)
    after = step(state, "hero_power", target="loot")
    assert not after.board and after.hand == state.hand and after.fatigue == 0
    assert after.deck_size == 1 and [c.card_id for c in after.deck] == ["next"]


def test_empty_deck_fatigue_increments_and_health_stops_at_zero():
    state = GameState(hero_health=5, deck_size=0, hand=[spell(str(i), "draw") for i in range(3)])
    for i, health in enumerate((4, 2, 0)):
        state = step(state, "play", str(i))
        assert (state.fatigue, state.hero_health, state.deck_size) == (i + 1, health, 0)


def test_last_known_draw_precedes_fatigue_and_only_next_draw_hurts():
    state = GameState(deck_size=1, deck=[unit("last")], hand=[spell("a", "draw"), spell("b", "draw")])
    first = step(state, "play", "a")
    assert (first.fatigue, first.hero_health, first.hand[-1].card_id, first.deck_size) == (0, 30, "last", 0)
    second = step(first, "play", "b")
    assert (second.fatigue, second.hero_health) == (1, 29)


def test_leper_deathrattle_resolves_once_after_mutual_combat_deaths():
    leper = unit("leper", 2, 1, deathrattle_enemy_hero_damage=2)
    state = GameState(board=[leper], opponent_board=[unit("wall", 1, 2, "Taunt")], opponent_health=3)
    after = step(state, "attack", "leper", "wall")
    assert not after.board and not after.opponent_board and after.opponent_health == 1
    assert step(after, "pass").opponent_health == 1


def test_deathrattle_draw_can_be_played_immediately_without_dead_spell_bonus():
    mage = unit("mage", 1, 1, spell_damage=1, deathrattle_draw=1)
    state = GameState(board=[mage], opponent_board=[unit("wall", 1, 1)], opponent_health=4,
                      deck_size=1, deck=[spell("bolt", "direct_damage", damage=3)])
    after = step(state, "attack", "mage", "wall")
    assert not after.board and after.deck_size == 0 and after.hand[0].card_id == "bolt"
    assert step(after, "play", "bolt", "enemy_hero").opponent_health == 1


def test_aoe_cleans_both_boards_and_resolves_friendly_deathrattles_before_next_action():
    state = GameState(
        board=[unit("a", 1, 1, deathrattle_draw=1), unit("b", 1, 1, deathrattle_enemy_hero_damage=2),
               unit("c", 1, 1, deathrattle_draw=1), unit("alive")],
        opponent_board=[unit("foe", 1, 1), unit("shield", 1, 1, "Divine Shield")],
        hand=[spell("wave", "aoe", "aoe_all_minions", damage=1)], deck=[unit("first"), unit("second")], deck_size=2,
    )
    after = step(state, "play", "wave", "enemy_board")
    assert [c.card_id for c in after.hand] == ["first", "second"]
    assert after.deck_size == 0 and after.opponent_health == 28
    assert [(c.card_id, c.health) for c in after.board] == [("alive", 1)]
    assert [(c.card_id, c.tags) for c in after.opponent_board] == [("shield", set())]


def test_spell_casualties_are_removed_before_after_cast_triggers():
    # A dead Pyromancer cannot fire. A surviving one triggers a second wave of deaths.
    for health in (1, 2):
        state = GameState(
            board=[unit("Wild Pyromancer", 3, health), unit("leper", 1, 2, deathrattle_enemy_hero_damage=2)],
            opponent_board=[unit("enemy", 1, 2)], hand=[spell("wave", "aoe", "aoe_all_minions", damage=1)],
        )
        after = step(state, "play", "wave", "enemy_board")
        if health == 1:
            assert after.opponent_health == 30
            assert [c.card_id for c in after.board] == ["leper"] and after.opponent_board[0].health == 1
        else:
            assert after.opponent_health == 28 and not after.board and not after.opponent_board
