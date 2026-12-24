"""Hero power checks run through the same GameState parser as other replays."""
import pytest

from test_powerlog_diff import block, change, entity, opening, result


def activate(cid, target, *effects, before=(), after=(), cost=2, exhausted=0, used=3, ready=False):
    return [
        *opening(), *before,
        *entity(8, cid, kind="HERO_POWER", COST=cost, EXHAUSTED=exhausted),
        *block("PLAY", 8, target, change(2, "RESOURCES_USED", used),
               *block("POWER", 8, target, *effects), *after,
               *([] if ready else [change(8, "EXHAUSTED", 1)])),
    ]


@pytest.mark.parametrize("cid", ["HERO_09dbp", "HERO_09blhp"])
@pytest.mark.parametrize("target", [4, 5, 6, 7])
def test_lesser_heal_caps_health_and_works_for_both_sides(cid, target):
    before = entity(6, "A", ATK=2, HEALTH=4, DAMAGE=3) + entity(7, "B", 2, ATK=1, HEALTH=3, DAMAGE=1)
    lines = activate(cid, target, change(target, "DAMAGE", int(target == 6)), before=before)
    assert result(lines)["matched"] == 1


def test_lesser_heal_on_undamaged_minion_can_have_no_damage_change():
    lines = activate("HERO_09dbp", 6, before=entity(6, "CORE_EX1_096", ATK=2, HEALTH=1, DEATHRATTLE=1))
    assert result(lines)["matched"] == 1


@pytest.mark.parametrize("damage,used,ready", [(1, 3, False), (0, 4, False), (0, 3, True)])
def test_lesser_heal_compares_outcome_mana_and_exhaustion(damage, used, ready):
    lines = activate("HERO_09dbp", 4, change(4, "DAMAGE", damage), used=used, ready=ready)
    assert result(lines)["divergence_count"] == 1


@pytest.mark.parametrize("restriction", ["CANT_BE_TARGETED_BY_HERO_POWERS", "CANT_BE_HEALED", "ELUSIVE",
                                         "CANT_BE_TARGETED_BY_OPPONENTS", "UNTOUCHABLE", "OVERHEAL"])
def test_lesser_heal_rejects_restricted_target(restriction):
    before = entity(6, "B", 2, ATK=2, HEALTH=4, DAMAGE=2, **{restriction: 1})
    assert result(activate("HERO_09dbp", 6, change(6, "DAMAGE", 0), before=before))["skipped_count"] == 1


@pytest.mark.parametrize("effects", [
    block("TRIGGER", 4, 0),
    block("POWER", 8, 4),
    [change(8, "TRANSFORM", 1), change(8, "TRANSFORM", 0)],
    [change(4, "CONTROLLER", 2), change(4, "CONTROLLER", 1)],
    [change(4, "DAMAGE", 3), change(4, "DAMAGE", 0)],
    [change(7, "ZONE", "DECK"), change(7, "ZONE", "HAND")],
    entity(9, "UNEXPECTED", ATK=1, HEALTH=1),
])
def test_lesser_heal_rejects_additional_effects_and_transient_changes(effects):
    lines = activate("HERO_09dbp", 4, *effects, change(4, "DAMAGE", 0), before=entity(7, "", 2, zone="HAND"))
    assert result(lines)["skipped_count"] == 1


@pytest.mark.parametrize("kwargs", [
    {"cost": 1}, {"exhausted": 1}, {"before": [change(2, "RESOURCES_USED", 5)]},
    {"before": [change(2, "HEALING_DOES_DAMAGE", 1)]},
])
def test_modified_or_unavailable_power_is_out_of_scope(kwargs):
    assert result(activate("HERO_09dbp", 4, change(4, "DAMAGE", 0), **kwargs))["skipped_count"] == 1


def dagger(attack=1, durability=2, creator=8, owner=1, **flags):
    return entity(9, "CS2_082", owner, "WEAPON", CREATOR=creator, ATK=attack, DURABILITY=durability, **flags)


@pytest.mark.parametrize("attack,durability,metric", [(1, 2, "matched"), (2, 2, "divergence_count"),
                                                     (1, 1, "divergence_count")])
def test_dagger_mastery_predicts_stats_independently(attack, durability, metric):
    assert result(activate("HERO_03bp", 0, *dagger(attack, durability)))[metric] == 1


def test_dagger_mastery_requires_explicit_retirement_of_the_old_weapon():
    old = entity(7, "CS2_082", kind="WEAPON", ATK=1, DURABILITY=2, DAMAGE=1)
    retirement = block("DEATHS", 1, 0, change(7, "ZONE", "GRAVEYARD"))
    assert result(activate("HERO_03bp", 0, *dagger(), before=old, after=retirement))["matched"] == 1
    assert result(activate("HERO_03bp", 0, *dagger(), before=old))["skipped_count"] == 1
    old = entity(7, "CS2_082", kind="WEAPON", ATK=1, DURABILITY=2, DEATHRATTLE=1)
    assert result(activate("HERO_03bp", 0, *dagger(), before=old, after=retirement))["skipped_count"] == 1


def test_dagger_mastery_accepts_health_as_durability_but_rejects_conflicting_tags():
    old = entity(7, "CS2_082", kind="WEAPON", ATK=1, HEALTH=2, DAMAGE=1)
    retirement = block("DEATHS", 1, 0, change(7, "ZONE", "GRAVEYARD"))
    fresh = entity(9, "CS2_082", kind="WEAPON", ATK=1, HEALTH=2, CREATOR=8)
    assert result(activate("HERO_03bp", 0, *fresh, before=old, after=retirement))["matched"] == 1
    assert result(activate("HERO_03bp", 0, *dagger(HEALTH=2)))["matched"] == 1
    assert result(activate("HERO_03bp", 0, *dagger(HEALTH=3)))["skipped_count"] == 1
    bad = entity(7, "CS2_082", kind="WEAPON", ATK=1, HEALTH=3, DURABILITY=2)
    assert result(activate("HERO_03bp", 0, *fresh, before=bad, after=retirement))["skipped_count"] == 1


def test_dagger_mastery_requires_direct_power_block():
    old = entity(7, "CS2_082", kind="WEAPON", ATK=1, DURABILITY=2, DAMAGE=1)
    nested = block("DEATHS", 1, 0, change(7, "ZONE", "GRAVEYARD"), *block("POWER", 8, 0, *dagger()))
    lines = opening() + old + entity(8, "HERO_03bp", kind="HERO_POWER", COST=2)
    lines += block("PLAY", 8, 0, change(2, "RESOURCES_USED", 3), *nested, change(8, "EXHAUSTED", 1))
    assert result(lines)["skipped_count"] == 1


@pytest.mark.parametrize("effects", [
    [], dagger(creator=4), dagger(owner=2), dagger(POISONOUS=1),
    dagger() + entity(10, "EXTRA", ATK=2, HEALTH=1),
    dagger() + block("TRIGGER", 9, 0),
    dagger() + [change(4, "ATK", 99)],
])
def test_dagger_mastery_rejects_unconfirmed_weapon_creation(effects):
    assert result(activate("HERO_03bp", 0, *effects))["skipped_count"] == 1
