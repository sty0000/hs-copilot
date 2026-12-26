"""Single-target Smite checks use the state visible before the PLAY block."""
import pytest

from test_powerlog_diff import block, change, entity, opening, result


def smite(*, owner=2, health=4, damage=3, target=7, flags=None, cost=1, destination="GRAVEYARD",
          before=(), extra=(), hidden="", bystander=False):
    lines = opening() + entity(6, "CORE_CS1_130", kind="SPELL", zone="HAND",
                               **({"COST": cost} if cost is not None else {}))
    lines += entity(7, "SOLDIER", owner, ATK=2, HEALTH=health, ZONE_POSITION=1, **(flags or {}))
    lines += entity(8, hidden, owner=2, zone="HAND") + entity(9, hidden, owner=2, zone="DECK")
    if bystander:
        lines += entity(10, "CORE_BAR_310", owner=1, ATK=1, HEALTH=1, DEATHRATTLE=1,
                        ZONE_POSITION=2 if owner == 1 else 1)
    lines += before
    cast = [change(6, "ZONE", destination)] if destination else []
    deaths = block("DEATHS", 1, 0, change(7, "ZONE", "GRAVEYARD")) if damage >= health else []
    return lines + block("PLAY", 6, target, change(2, "RESOURCES_USED", 2), *cast,
                         *block("POWER", 6, target, change(7, "DAMAGE", damage)), *deaths, *extra)


@pytest.mark.parametrize("owner", [1, 2])
@pytest.mark.parametrize("health", [4, 2])
def test_smite_both_sides_with_and_without_a_death(owner, health):
    report = result(smite(owner=owner, health=health))
    assert report["matched"] == 1
    assert report == result(smite(owner=owner, health=health, hidden="PRIVATE"))


def test_smite_leaves_nonparticipating_deathrattle_alone():
    assert result(smite(health=2, bystander=True))["matched"] == 1


def test_inconsistent_nested_target_is_not_a_verified_cast():
    lines = [line.replace("Target=7", "Target=5") if "BlockType=POWER" in line else line
             for line in smite()]
    assert result(lines)["skipped_count"] == 1


@pytest.mark.parametrize("owner", [1, 2])
def test_smite_does_not_copy_observed_damage_into_the_prediction(owner):
    report = result(smite(owner=owner, damage=2))
    assert report["divergence_count"] == 1


def test_same_death_does_not_mask_wrong_damage_and_cleanup_does_not_erase_hit():
    report = result(smite(health=2, damage=2))
    assert report["divergences"][0]["fields"]["target.damage_dealt"] == {"predicted": 3, "actual": 2}
    assert result(smite(health=2, extra=[change(7, "DAMAGE", 0)]))["matched"] == 1


@pytest.mark.parametrize("changes", [
    {"target": 0}, {"target": 4}, {"target": 5}, {"target": 99},
    {"flags": {"CANT_BE_TARGETED_BY_SPELLS": 1}}, {"flags": {"ELUSIVE": 1}},
    {"flags": {"IMMUNE": 1}}, {"flags": {"DEATHRATTLE": 1}, "health": 2},
    {"cost": None}, {"cost": 2}, {"destination": None}, {"destination": "PLAY"},
    {"before": [change(2, "SPELLPOWER", 1)]},
    {"damage": 2, "extra": [change(7, "HEALTH", 3)]},
    {"flags": {"DIVINE_SHIELD": 1}},
    {"extra": [change(7, "CONTROLLER", 1), change(7, "CONTROLLER", 2)]},
    {"extra": block("TRIGGER", 7, 0, change(5, "ARMOR", 1))},
])
def test_smite_skips_unsupported_or_unconfirmed_casts(changes):
    assert result(smite(**changes))["skipped_count"] == 1
