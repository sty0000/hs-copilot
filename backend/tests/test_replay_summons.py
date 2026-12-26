"""Synthetic PLAY blocks separate fixed public tokens from opaque hand generation."""
import pytest

from app.game.replay_diff import parse_powerlog, verify_replay
from test_powerlog_diff import block, change, entity, opening, record


def hunter(*, token="CS2_boar", creator=8, attack=1, health=1, position=2, exhausted=1,
           battlecry=1, board_size=0, extra=(), hidden=""):
    lines = opening() + entity(6, hidden, owner=2, zone="HAND") + entity(7, hidden, owner=2, zone="DECK")
    for i in range(board_size):
        lines += entity(20 + i, "SOLDIER", ATK=1, HEALTH=2, ZONE_POSITION=i + 1)
    lines += entity(8, "CS2_196", zone="HAND", COST=3, ATK=2, HEALTH=3, BATTLECRY=battlecry, ZONE_POSITION=1)
    lines += [record(f"selectedOption=1 selectedSubOption=-1 selectedTarget=0 selectedPosition={board_size + 1}",
                     "SendOption")]
    created = entity(9, token, CREATOR=creator, ATK=attack, HEALTH=health,
                     ZONE_POSITION=position + board_size, EXHAUSTED=exhausted)
    return lines + block("PLAY", 8, 0, change(2, "RESOURCES_USED", 4), change(8, "ZONE", "PLAY"),
                         change(8, "ZONE_POSITION", board_size + 1), change(8, "EXHAUSTED", 1),
                         *block("POWER", 8, 0, *created, *extra))


def check(lines):
    replay = parse_powerlog(lines)
    assert not replay.errors and len(replay.checkpoints) == 1
    return verify_replay(replay, include_skip_details=True)


def test_hunter_matches_right_hand_boar_without_reading_hidden_zones():
    original = check(hunter())
    assert original["matched"] == 1
    assert original == check(hunter(hidden="PRIVATE"))
    assert check(hunter(board_size=5))["matched"] == 1


@pytest.mark.parametrize("change_to", [{"attack": 2}, {"health": 2}, {"position": 3}, {"exhausted": 0}])
def test_token_effect_comes_from_the_rule_not_the_final_entity(change_to):
    report = check(hunter(**change_to))
    assert report["divergence_count"] == 1


@pytest.mark.parametrize("change_to", [
    {"creator": 5}, {"token": "EX1_025t"}, {"battlecry": 0}, {"board_size": 6},
    {"extra": entity(10, "CS2_boar", CREATOR=8, ATK=1, HEALTH=1, ZONE_POSITION=3, EXHAUSTED=1)},
    {"extra": block("TRIGGER", 4, 0, change(4, "ARMOR", 1))},
])
def test_unconfirmed_or_unmodeled_summon_stays_out_of_scope(change_to):
    assert check(hunter(**change_to))["skipped_count"] == 1


def test_unsupported_hunter_revision_does_not_inherit_summon_certificate():
    changed = [line.replace("tag=COST value=3", "tag=COST value=2") for line in hunter()]
    assert check(changed)["skipped_count"] == 1


@pytest.mark.parametrize("card_id", ["CORE_EX1_193", "CORE_KAR_069"])
def test_opaque_generation_never_promotes_a_hidden_result(card_id):
    def play(hidden):
        lines = opening() + entity(8, card_id, zone="HAND", COST=1, ATK=1, HEALTH=2, BATTLECRY=1)
        generated = entity(9, hidden, zone="HAND", CREATOR=8, ZONE_POSITION=1)
        return check(lines + block("PLAY", 8, 0, change(2, "RESOURCES_USED", 2),
                                   change(8, "ZONE", "PLAY"), change(8, "ZONE_POSITION", 1),
                                   change(8, "EXHAUSTED", 1), *block("POWER", 8, 0, *generated)))

    report = play("")
    assert report["skipped_count"] == 1
    assert report["checkpoints"][0]["skip_detail"] == "block.opaque_hand_generation"
    assert report == play("PRIVATE")
