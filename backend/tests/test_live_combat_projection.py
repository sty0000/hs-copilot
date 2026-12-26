"""Public combat evidence on synthetic Wild logs."""

import pytest

from app.game import apply_action, solve_lethal
from test_live_logs import entity, record
from test_live_projection import consume, scene, view


def wild(**kwargs):
    return [line.replace("FT_STANDARD", "FT_WILD") for line in scene(**kwargs)]


def dagger(*, source=5, target=4, attack=1, damage=0, exhausted=1, hidden="", creator=10,
           equipped=9, power_creator=5, hero_used=0, conflict=None, **durability):
    extra = [
        record(f"TAG_CHANGE Entity=5 tag=ATK value={attack}"),
        record(f"TAG_CHANGE Entity=5 tag=NUM_ATTACKS_THIS_TURN value={hero_used}"),
        record(f"TAG_CHANGE Entity=3 tag=MAIN_HAND_WEAPON_ENTITY value={equipped}"),
        *entity(9, "CS2_082", CONTROLLER=2, ZONE="PLAY", CARDTYPE="WEAPON", ATK=1,
                DAMAGE=damage, CREATOR=creator, **durability),
        *entity(10, "HERO_03bp", CONTROLLER=2, ZONE="PLAY", CARDTYPE="HERO_POWER",
                COST=2, EXHAUSTED=exhausted, CREATOR=power_creator),
    ]
    if conflict:
        extra.append(record("TAG_CHANGE " + conflict))
    lines = wild(card="CS2_172", cost=2, target=None, extra=extra, health=1, hidden=hidden)
    lines = [line.replace("CardID=HERO_08", "CardID=HERO_03") for line in lines]
    lines += [record(f"option 2 type=POWER mainEntity={source}", "DebugPrintOptions"),
              record(f"target 1 entity={target}", "DebugPrintOptions")]
    return view(consume(lines))


@pytest.mark.parametrize("capacity", [{"DURABILITY": 2}, {"HEALTH": 2}, {"HEALTH": 2, "DURABILITY": 2}])
@pytest.mark.parametrize("damage", [0, 1])
def test_dagger_strike_uses_current_durability_and_public_hero(capacity, damage):
    state = dagger(damage=damage, **capacity)
    assert state.live_evidence["status"] == "verified_scope"
    assert (state.hero_weapon_attack, state.hero_weapon_durability) == (1, 2 - damage)
    result = solve_lethal(state)
    assert result.feasible and [action.kind for action in result.actions] == ["hero_attack"]
    assert result.actions == solve_lethal(dagger(damage=damage, hidden="PRIVATE", **capacity)).actions
    after = apply_action(state, result.actions[0])
    assert after.opponent_health == 0 and not after.hero_can_attack
    assert (after.hero_weapon_attack, after.hero_weapon_durability) == (1 - damage, 1 - damage)


@pytest.mark.parametrize("fields", [
    {}, {"HEALTH": 1, "DURABILITY": 2}, {"HEALTH": 2, "DURABILITY": 1},
    {"HEALTH": 2, "damage": 2}, {"HEALTH": 2, "damage": -1}, {"HEALTH": 2, "attack": 2},
    {"HEALTH": 2, "source": 9}, {"HEALTH": 2, "target": 5}, {"HEALTH": 2, "exhausted": 0},
    {"HEALTH": 2, "creator": 0}, {"HEALTH": 2, "equipped": 11}, {"HEALTH": 2, "power_creator": 4},
    {"HEALTH": 2, "power_creator": 0},
    {"HEALTH": 2, "COPIED_FROM_ENTITY_ID": 6}, {"HEALTH": 2, "IMMUNE_WHILE_ATTACKING": 1},
    {"HEALTH": 2, "conflict": "Entity=4 tag=CANT_BE_ATTACKED value=1"},
    {"HEALTH": 2, "conflict": "Entity=4 tag=HERO_CANT_BE_DESTROYED value=1"},
    {"HEALTH": 2, "conflict": "Entity=3 tag=HERO_POWER_ENTITY value=11"},
    {"HEALTH": 2, "conflict": "Entity=5 tag=HERO_POWER_ENTITY value=11"},
])
def test_dagger_requires_unambiguous_stats_and_hero_option(fields):
    state = dagger(**fields)
    assert state.live_evidence["status"] != "verified_scope"
    assert not solve_lethal(state).feasible


def test_hero_cannot_strike_twice_even_with_a_positive_weapon_balance():
    assert not solve_lethal(dagger(HEALTH=2, hero_used=1)).feasible


def gnome(*, controller=2, deathrattle=1, hidden="", **tags):
    extra = entity(9, "EX1_029", CONTROLLER=controller, ZONE="PLAY", CARDTYPE="MINION",
                   ZONE_POSITION=1, COST=1, ATK=2, HEALTH=1, DEATHRATTLE=deathrattle, EXHAUSTED=1, **tags)
    lines = wild(card="HERO_08bp", cost=2, health=2, hidden=hidden, extra=extra)
    return view(consume(lines + [record("target 2 entity=9", "DebugPrintOptions")]))


def test_fireblast_can_trigger_only_the_verified_friendly_deathrattle():
    state = gnome()
    assert state.live_evidence["status"] == "verified_scope"
    result = solve_lethal(state)
    assert result.feasible and len(result.actions) == 1
    assert result.actions == solve_lethal(gnome(hidden="PRIVATE")).actions
    action = result.actions[0]
    assert action.kind == "hero_power" and action.target_ref.instance_id == "9"
    after = apply_action(state, action)
    assert after.opponent_health == 0 and not after.board


def test_gnome_can_die_trading_into_a_taunt_to_deal_the_last_two_damage():
    extra = [
        *entity(9, "EX1_029", CONTROLLER=2, ZONE="PLAY", CARDTYPE="MINION", ZONE_POSITION=1,
                COST=1, ATK=2, HEALTH=1, DEATHRATTLE=1, EXHAUSTED=0),
        *entity(10, "CS1_042", CONTROLLER=1, ZONE="PLAY", CARDTYPE="MINION", ZONE_POSITION=1,
                COST=1, ATK=1, HEALTH=2, TAUNT=1),
    ]
    lines = wild(card="CS2_172", cost=2, target=None, health=2, extra=extra)
    lines += [record("option 2 type=POWER mainEntity=9", "DebugPrintOptions"),
              record("target 1 entity=10", "DebugPrintOptions")]
    state = view(consume(lines))
    result = solve_lethal(state)
    assert result.feasible and [action.kind for action in result.actions] == ["attack"]
    assert result.actions[0].target_ref.instance_id == "10"
    after = apply_action(state, result.actions[0])
    assert after.opponent_health == 0 and not after.board and not after.opponent_board


@pytest.mark.parametrize("changes", [{"deathrattle": 0}, {"controller": 1}, {"TRIGGER_VISUAL": 1},
                                     {"CANT_TRIGGER_DEATHRATTLE": 1}, {"EXTRA_DEATHRATTLES_BASE": 1},
                                     {"DEATH_SPELL_OVERRIDE": 999}, {"TO_BE_DESTROYED": 1}])
def test_unsupported_deathrattle_evidence_downgrades_the_entire_projection(changes):
    state = gnome(**changes)
    assert state.live_evidence["status"] == "unsupported_state"
    assert not solve_lethal(state).feasible
