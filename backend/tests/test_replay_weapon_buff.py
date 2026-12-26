"""A fixed weapon enchantment must follow from public pre-cast evidence."""
import pytest

from app.game.replay_diff import parse_powerlog, verify_replay
from test_powerlog_diff import block, change, entity, opening, tags


def poison(*, weapon_attack=3, hero_attack=3, damage=1, creator=8, attached=6, target=0,
           has_weapon=True, visible_attack=True, hero_known=True, current=True, existing=False,
           weapon_tags=None, extra=(), hidden="", cost=1, destination="GRAVEYARD"):
    lines = opening()
    if not current:
        lines.remove(tags(CURRENT_PLAYER=1)[0])
    if hero_known:
        lines.append(change(4, "ATK", 1))
    if has_weapon:
        stats = {"ATK": 1} if visible_attack else {}
        lines += entity(6, "CS2_082", kind="WEAPON", HEALTH=2, DAMAGE=1, **stats, **(weapon_tags or {}))
    if existing:
        lines += entity(7, "OLD_BUFF", kind="ENCHANTMENT", CREATOR=4, ATTACHED=6)
    lines += entity(10, hidden, owner=2, zone="HAND") + entity(11, hidden, owner=2, zone="DECK")
    lines += entity(8, "CS2_074", kind="SPELL", zone="HAND", COST=cost, ZONE_POSITION=1)
    created = entity(9, "CS2_074e", kind="ENCHANTMENT", CREATOR=creator, ATTACHED=attached)
    updates = [change(6, "ATK", weapon_attack)] if has_weapon else []
    if has_weapon and damage != 1:
        updates.append(change(6, "DAMAGE", damage))
    return lines + block("PLAY", 8, target, change(2, "RESOURCES_USED", 2),
                         *block("POWER", 8, 0, *created, *updates, *extra),
                         change(8, "ZONE", destination), change(4, "ATK", hero_attack))


def check(**changes):
    replay = parse_powerlog(poison(**changes))
    assert not replay.errors and len(replay.checkpoints) == 1
    return verify_replay(replay, include_skip_details=True)


def test_poison_buff_is_independent_of_hidden_cards():
    report = check()
    assert report["matched"] == 1
    assert report == check(hidden="PRIVATE")


@pytest.mark.parametrize("amount,expected", [(2, 1), (1, 0), (3, 0)])
def test_only_the_observed_poison_metadata_is_in_scope(amount, expected):
    lines = poison()
    lines.insert(lines.index(change(6, "ATK", 3)), tags(**{"1037": amount})[0])
    replay = parse_powerlog(lines)
    assert not replay.errors and verify_replay(replay)["matched"] == expected


def test_ambiguous_current_player_cannot_certify_weapon_buff():
    lines = poison()
    lines.insert(lines.index(tags(RESOURCES=4)[0]), tags(CURRENT_PLAYER=1)[0])
    replay = parse_powerlog(lines)
    assert not replay.errors and verify_replay(replay)["skipped_count"] == 1


@pytest.mark.parametrize("tag", ["EXHAUSTED", "FROZEN", "NUM_ATTACKS_THIS_TURN", "CANNOT_ATTACK_HEROES"])
def test_poison_does_not_consume_or_restore_hero_attacks(tag):
    assert check(extra=[change(4, tag, 1), change(4, tag, 0)])["skipped_count"] == 1


@pytest.mark.parametrize("changes", [{"weapon_attack": 4}, {"hero_attack": 2}, {"damage": 0}])
def test_poison_predicts_attack_and_preserves_remaining_durability(changes):
    assert check(**changes)["divergence_count"] == 1


def test_poison_requires_consistent_maximum_durability_before_cast():
    assert check(weapon_tags={"DURABILITY": 2})["matched"] == 1
    assert check(weapon_tags={"DURABILITY": 3})["skipped_count"] == 1


@pytest.mark.parametrize("tag", ["HEALTH", "DURABILITY"])
def test_poison_verifies_both_durability_sources_when_present(tag):
    report = check(weapon_tags={"DURABILITY": 2}, extra=[change(6, tag, 3)])
    assert report["divergence_count"] == 1
    assert report["divergences"][0]["fields"]["actor.weapon_max_" + tag.lower()] == {
        "predicted": 2, "actual": 3}


@pytest.mark.parametrize("changes", [
    {"creator": 4}, {"attached": 4}, {"target": 6}, {"existing": True},
    {"has_weapon": False}, {"visible_attack": False}, {"hero_known": False}, {"current": False},
    {"weapon_tags": {"WINDFURY": 1}}, {"weapon_tags": {"DEATHRATTLE": 1}},
    {"cost": 2}, {"destination": "HAND"},
    {"extra": [change(6, "AURA", 1), change(6, "AURA", 0)]},
    {"extra": block("TRIGGER", 4, 0, change(4, "ARMOR", 1))},
    {"extra": entity(12, "CS2_074e", kind="ENCHANTMENT", CREATOR=8, ATTACHED=6)},
])
def test_poison_skips_unconfirmed_or_interacting_plays(changes):
    assert check(**changes)["skipped_count"] == 1
