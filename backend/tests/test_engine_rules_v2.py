from app.game.engine import Action, Card, CardCoverage, GameState, apply_action, card_from_json, legal_actions, solve_lethal


def test_wild_pyromancer_with_buff_and_smite_is_infeasible_against_six_health():
    state = GameState(
        mana=2, opponent_health=6,
        board=[Card("pyro", "狂野炎术师", attack=3, health=2)],
        opponent_board=[Card("taunt", "护盾墙", attack=1, health=1, tags={"Taunt", "Divine Shield"})],
        hand=[
            Card("buff", "增益", cost=1, attack=3, effects={"buff"}, card_type="SPELL"),
            Card("smite", "惩击", cost=1, effects={"direct_damage"}, damage=1, card_type="SPELL"),
        ],
    )
    solution = solve_lethal(state)
    assert not solution.feasible
    assert solution.max_damage == 3
    after_first = apply_action(state, Action("play", "buff", "pyro"))
    after_second = apply_action(after_first, Action("play", "smite", "enemy_hero"))
    assert not after_second.board


def test_novice_engineer_draws_fireball_for_six_mana_lethal():
    state = GameState(
        mana=6, opponent_health=6,
        deck=[Card("fireball", "火球术", cost=4, effects={"direct_damage"}, damage=6, card_type="SPELL")],
        deck_size=1,
        hand=[Card("novice", "工程师学徒", cost=2, attack=1, health=1, effects={"draw"}, card_type="MINION")],
    )
    solution = solve_lethal(state)
    assert solution.feasible
    assert solution.min_mana == 6
    assert [action.card_id for action in solution.actions if action.kind == "play"] == ["novice", "fireball"]


def test_consecration_boar_and_recruit_have_two_legal_lethal_solutions():
    state = GameState(
        mana=5, opponent_health=3,
        hand=[
            Card("consecration", "奉献", cost=3, effects={"aoe", "aoe_enemies"}, damage=2, card_type="SPELL"),
            Card("boar", "石牙野猪", cost=1, attack=1, health=1, tags={"Charge"}, card_type="MINION"),
            Card("recruit", "白银之手新兵", cost=1, attack=1, health=1, card_type="MINION"),
        ],
    )
    solution = solve_lethal(state, max_solutions=8)
    assert solution.feasible
    assert len(solution.all_solutions) >= 2


def test_text_bearing_minion_is_playable_proxy_but_cannot_certify_lethal():
    card = card_from_json({
        "card_id": "MODERN_MINION", "name": "Unmodeled Minion", "cost": 2,
        "attack": 3, "health": 2, "type": "MINION",
        "text": "Battlecry: deal damage to a character.",
    })
    state = GameState(mana=2, opponent_health=3, hand=[card])

    assert card.coverage is CardCoverage.PARTIAL_PROXY
    assert any(action.kind == "play" and action.card_id == card.card_id for action in legal_actions(state))
    assert not solve_lethal(state).feasible


def test_text_bearing_minion_proxy_still_obeys_mana_and_board_capacity():
    card = card_from_json({
        "card_id": "MODERN_MINION", "name": "Unmodeled Minion", "cost": 2,
        "attack": 3, "health": 2, "type": "MINION", "text": "Has a card effect.",
    })
    low_mana = GameState(mana=1, hand=[card])
    full_board = GameState(mana=2, hand=[card], board=[Card(str(i), str(i)) for i in range(7)])

    assert not any(action.kind == "play" and action.card_id == card.card_id for action in legal_actions(low_mana))
    assert not any(action.kind == "play" and action.card_id == card.card_id for action in legal_actions(full_board))


def test_known_whiteboard_minion_is_exact_and_does_not_preprune_lethal():
    recruit = card_from_json({"card_id": "CS2_101t", "name": "白银之手新兵", "cost": 1, "attack": 1, "health": 1, "type": "MINION"})
    assert recruit.coverage is CardCoverage.EXACT
    state = GameState(mana=0, opponent_health=1, board=[Card("recruit", "白银之手新兵", attack=1, health=1, can_attack=True)])
    solution = solve_lethal(state)
    assert solution.feasible


def test_insufficient_mana_does_not_create_play_action_or_lethal():
    state = GameState(mana=1, opponent_health=3, hand=[Card("bolt", "直伤", cost=2, effects={"direct_damage"}, damage=3)])
    assert all(action.card_id != "bolt" for action in legal_actions(state))
    assert not solve_lethal(state).feasible


def test_taunt_blocks_minion_only_while_spell_and_hero_power_hit_face():
    state = GameState(
        mana=4, opponent_health=6, hero_power_damage=1, hero_power_available=True,
        board=[Card("attacker", "攻击者", attack=5, health=5)],
        opponent_board=[Card("taunt", "墙", attack=1, health=6, tags={"Taunt"})],
        hand=[Card("bolt", "直伤", cost=2, effects={"direct_damage"}, damage=3, card_type="SPELL")],
    )
    actions = legal_actions(state)
    assert not any(action.kind == "attack" and action.target == "enemy_hero" for action in actions)
    assert any(action.kind == "play" and action.target == "enemy_hero" for action in actions)
    assert any(action.kind == "hero_power" and action.target == "enemy_hero" for action in actions)
    after_spell = apply_action(state, Action("play", "bolt", "enemy_hero"))
    assert after_spell.opponent_health == 3
    assert apply_action(after_spell, Action("hero_power", target="enemy_hero")).opponent_health == 2


def test_divine_shield_absorbs_first_damage_and_empty_deck_causes_fatigue():
    shielded = GameState(mana=1, hand=[Card("bolt", "直伤", cost=1, effects={"direct_damage"}, damage=3, card_type="SPELL")], opponent_board=[Card("shield", "圣盾", health=2, tags={"Divine Shield"})])
    after_damage = apply_action(shielded, Action("play", "bolt", "shield"))
    assert "bolt" not in [card.card_id for card in after_damage.hand]
    assert [(card.card_id, card.health, card.tags) for card in after_damage.opponent_board] == [("shield", 2, set())]
    empty_deck = GameState(mana=1, deck_size=0, hand=[Card("draw", "过牌", cost=1, effects={"draw"}, card_type="SPELL")])
    after_draw = apply_action(empty_deck, Action("play", "draw"))
    assert (after_draw.deck_size, after_draw.fatigue, after_draw.hero_health) == (0, 1, 29)


def test_draw_reads_known_deck_in_order():
    first = Card("first", "牌库首张")
    second = Card("second", "牌库次张")
    state = GameState(mana=1, deck=[first, second], deck_size=2,
                      hand=[Card("draw", "过牌", cost=1, effects={"draw"}, card_type="SPELL")])
    after_draw = apply_action(state, Action("play", "draw"))
    assert [card.card_id for card in after_draw.hand] == ["first"]
    assert [card.card_id for card in after_draw.deck] == ["second"]
    assert after_draw.deck_size == 1


def test_charge_requires_attack_action_and_taunt_blocks_face():
    charge = Card("charge", "冲锋随从", cost=1, attack=4, health=3, tags={"Charge"}, can_attack=False)
    state = GameState(mana=1, opponent_health=10, hand=[charge],
                      opponent_board=[Card("taunt", "嘲讽墙", health=4, tags={"Taunt"})])
    played = apply_action(state, Action("play", "charge"))
    assert played.opponent_health == 10
    assert played.board[0].can_attack
    assert not any(action.kind == "attack" and action.target == "enemy_hero" for action in legal_actions(played))
    attacked = apply_action(played, Action("attack", "charge", "taunt", attack=4))
    assert attacked.opponent_health == 10
    assert not attacked.opponent_board
    assert [(card.card_id, card.health) for card in attacked.board] == [("charge", 3)]


def test_buff_changes_attack_and_health():
    state = GameState(mana=1, board=[Card("minion", "随从", attack=2, health=3)],
                      hand=[Card("buff", "增益", cost=1, attack=2, health=1,
                                 effects={"buff"}, card_type="SPELL")])
    buffed = apply_action(state, Action("play", "buff", "minion"))
    assert [(card.attack, card.health) for card in buffed.board] == [(4, 4)]


def test_spell_damage_applies_to_spells_but_not_hero_power():
    state = GameState(mana=3, opponent_health=10, hero_power_damage=1, hero_power_available=True,
                      board=[Card("aura", "法强", spell_damage=2)],
                      hand=[Card("bolt", "法术", cost=1, effects={"direct_damage"}, damage=2, card_type="SPELL")])
    spell = apply_action(state, Action("play", "bolt", "enemy_hero"))
    assert spell.opponent_health == 6
    power = apply_action(spell, Action("hero_power", target="enemy_hero"))
    assert power.opponent_health == 5


def test_solve_lethal_keeps_multiple_solutions_and_reports_minimum_mana():
    state = GameState(
        mana=2, opponent_health=2,
        hand=[
            Card("first", "第一发", cost=1, effects={"direct_damage"}, damage=2, card_type="SPELL"),
            Card("second", "第二发", cost=1, effects={"direct_damage"}, damage=2, card_type="SPELL"),
        ],
    )
    solution = solve_lethal(state, max_solutions=1)
    assert solution.feasible
    assert len(solution.all_solutions) == 1
    assert solution.min_mana == 1
    assert solution.max_damage == 2


def test_rush_generates_enemy_minion_attack_but_not_face_attack():
    state = GameState(
        mana=1,
        hand=[Card("rush", "突袭者", cost=1, attack=2, health=2, tags={"Rush"}, card_type="MINION")],
        opponent_board=[Card("enemy", "敌方随从", attack=1, health=2)],
    )
    played = apply_action(state, Action("play", "rush"))
    attacks = [action for action in legal_actions(played) if action.kind == "attack"]
    assert [(action.card_id, action.target) for action in attacks] == [("rush", "enemy")]
