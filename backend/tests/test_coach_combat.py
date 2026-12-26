"""Recompute public combat choices from synthetic completed logs."""

import pytest

from app.coach_log import selected_game
from test_powerlog_diff import block, change, entity, opening, record
from test_replay_coach import game


def review(lines, build=258741):
    lines = list(lines)
    if build is not None:
        lines.insert(1, record(f"BuildNumber={build}", "DebugPrintGame"))
    return selected_game("".join(lines).encode(), 1, lambda: True)


def statue(*, target=7, missing=3, shield=False, damage=0, extra=(), future=()):
    attacker = (entity(6, "EX1_008", ATK=1, HEALTH=1, DIVINE_SHIELD=1, NUM_TURNS_IN_PLAY=2, ZONE_POSITION=1)
                if shield else
                entity(6, "EX1_593", ATK=4, HEALTH=4, BATTLECRY=1, NUM_TURNS_IN_PLAY=2, ZONE_POSITION=1))
    return [
        *opening(), change(5, "DAMAGE", missing), change(5, "ARMOR", 2),
        *attacker,
        *entity(7, "CORE_ICC_214", 2, ATK=4, HEALTH=8, DAMAGE=damage, TAUNT=1, LIFESTEAL=1,
                DEATHRATTLE=1, ZONE_POSITION=1),
        *entity(8, "CS1_042", 2, ATK=1, HEALTH=2, TAUNT=1, ZONE_POSITION=2),
        *extra, *block("ATTACK", 6, target), *future, change(1, "STATE", "COMPLETE"),
    ]


@pytest.mark.parametrize("build", [None, 258742])
def test_unverified_build_keeps_v2_without_new_combat_rules(build):
    assert review(game(), build)["schema"] == "attack-coach-v2"
    report = review(statue(), build)
    assert not report["lessons"] and report["skipped"][0]["reason"] == "lifesteal"


@pytest.mark.parametrize("target", [7, 8])
@pytest.mark.parametrize("missing,shield,net", [(3, False, -3), (0, False, 0), (3, True, 0)])
def test_defender_lifesteal_heals_only_missing_health_on_unshielded_contact(target, missing, shield, net):
    report = review(statue(target=target, missing=missing, shield=shield))
    assert report["schema"] == "attack-coach-v3"
    lesson, = report["lessons"]
    assert lesson["actual"]["target"] == target - 6
    assert {r["target"]: r["damage"] for r in [lesson["actual"], *lesson["alternatives"]]} == {1: net, 2: 0}
    assert not report["skipped"] and not report["sequences"]


@pytest.mark.parametrize("args", [
    {"damage": 4},  # The statue would die and trigger a random destruction.
    {"extra": [change(3, "HEALING_DOES_DAMAGE", 1)]},
    {"extra": [change(5, "CANT_BE_HEALED", 1)]},
    {"extra": [change(7, "SILENCED", 1)]},
])
def test_ambiguous_or_triggered_healing_is_not_a_comparison(args):
    report = review(statue(**args))
    assert not report["lessons"] and len(report["skipped"]) == 1
    assert not report["sequences"]


def ordered_attacks(*, extra=(), future=()):
    return [
        *opening(),
        *entity(6, "CS2_172", ATK=3, HEALTH=2, NUM_TURNS_IN_PLAY=2, ZONE_POSITION=1),
        *entity(7, "EX1_008", ATK=1, HEALTH=1, DIVINE_SHIELD=0, NUM_TURNS_IN_PLAY=2, ZONE_POSITION=2),
        *entity(8, "EX1_008", 2, ATK=1, HEALTH=3, DIVINE_SHIELD=1, ZONE_POSITION=1),
        *entity(9, "CS2_004e", 2, kind="ENCHANTMENT", ATTACHED=8),
        *extra, *block("ATTACK", 6, 8), *future, change(1, "STATE", "COMPLETE"),
    ]


def test_reverse_order_breaks_the_shield_before_spending_the_stronger_attack():
    report = review(ordered_attacks())
    assert report["attacks"] == 1  # The second attack was never recorded.
    sequence, = report["sequences"]
    assert sequence == {
        "game": 1, "turn": 3, "player": 1, "attacker": 1, "target": 1,
        "other_attacker": 2, "other_target": 1,
        "forward": {"damage": 0, "board_margin": 2, "survivors": 1},
        "reverse": {"damage": 0, "board_margin": 3, "survivors": 1},
    }


@pytest.mark.parametrize("tag", ["EXHAUSTED", "FROZEN", "CANT_ATTACK"])
def test_both_orders_require_a_ready_second_attacker(tag):
    assert not review(ordered_attacks(extra=[change(7, tag, 1)]))["sequences"]


@pytest.mark.parametrize("scene", [statue, ordered_attacks])
def test_future_actions_and_private_identities_do_not_supply_combat_evidence(scene):
    hidden = entity(20, "PRIVATE", 2, zone="HAND", OVERHEAL=1) + entity(21, "UNSEEN", 1, zone="DECK")
    future = [change(5, "DAMAGE", 30), change(2, "PLAYSTATE", "WON"), change(3, "PLAYSTATE", "LOST")]
    assert review(scene(extra=hidden, future=future)) == review(scene())


def test_late_build_or_unexplained_stat_cannot_supply_proof():
    late = statue(future=[record("BuildNumber=258741", "DebugPrintGame")])
    assert review(late, None) == review(statue(), None)
    assert not review(statue(extra=[change(7, "HEALTH", 10)]))["lessons"]
    assert not review(statue(extra=[change(7, "LIFESTEAL", 2)]))["lessons"]


def test_setup_triggers_can_precede_build_evidence():
    lines = statue(extra=[*block("TRIGGER", 1, 0), record("BuildNumber=258741", "DebugPrintGame")])
    assert review(lines, None) == review(statue())


@pytest.mark.parametrize("first_block", [
    block("1", 6, 7)[0],
    record("ACTION_START SubType=ATTACK Entity=6 EffectCardId= EffectIndex=-1 Target=7"),
])
def test_attack_cannot_borrow_the_build_of_a_later_attack(first_block):
    lines = statue(future=[record("BuildNumber=258741", "DebugPrintGame"), *block("ATTACK", 6, 7)])
    first = lines.index(block("ATTACK", 6, 7)[0])
    lines[first] = first_block
    report = review(lines, None)
    assert report["schema"] == "attack-coach-v2"
    assert report["attacks"] == 2 and not report["lessons"]


@pytest.mark.parametrize("tag", ["LIFESTEAL", "DIVINE_SHIELD"])
def test_keyword_evidence_must_be_explicit(tag):
    lines = [line for line in statue(shield=True) if f"tag={tag} " not in line]
    assert not review(lines)["lessons"]
    assert not review(statue(extra=[change(7, "LIFESTEAL", 0)]))["lessons"]
    broken = review(statue(shield=True, extra=[change(6, "DIVINE_SHIELD", 0)]))
    assert broken["lessons"][0]["actual"]["damage"] == -3


def test_disappearing_target_and_unready_unit_make_reordering_illegal():
    assert not review(ordered_attacks(extra=[change(8, "DIVINE_SHIELD", 0)]))["sequences"]
    assert not review(ordered_attacks(extra=[change(7, "NUM_TURNS_IN_PLAY", 0)]))["sequences"]
