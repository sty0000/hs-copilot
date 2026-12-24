"""Counterfactual attack choices must depend only on the public decision point."""
from dataclasses import replace

import pytest

from app.game.replay_coach import coach
from app.game.replay_diff import OutcomeTape, Reason, parse_powerlog
from test_powerlog_diff import block, change, entity, opening, record


def game(*, target=5, before=(), after=(), complete=True):
    return [
        *opening(),
        *entity(6, "SOLDIER", ATK=3, HEALTH=4, ZONE_POSITION=1),
        *entity(7, "WALL", 2, ATK=2, HEALTH=2, ZONE_POSITION=1),
        *before,
        *block("ATTACK", 6, target, change(5, "DAMAGE", 4)),
        *after,
        *([change(1, "STATE", "COMPLETE")] if complete else []),
    ]


def report(**kwargs):
    replay = parse_powerlog(game(**kwargs))
    assert not replay.errors
    return coach(replay)


def test_attack_coach_compares_face_with_trade_using_board_positions():
    assert report() == {
        "schema": "attack-coach-v1", "completed_games": 1, "attacks": 1,
        "lessons": [{
            "game": 1, "turn": 3, "player": 1, "attacker": 1,
            "actual": {"target": 0, "damage": 3, "board_margin": 1},
            "alternatives": [{"target": 1, "damage": 0, "board_margin": 3}],
        }],
    }


def test_actual_trade_and_face_alternative_include_armor_and_cap_overkill():
    lesson, = report(target=7, before=[change(5, "DAMAGE", 29), change(5, "ARMOR", 1)])["lessons"]
    assert lesson["actual"] == {"target": 1, "damage": 0, "board_margin": 3}
    assert lesson["alternatives"] == [{"target": 0, "damage": 2, "board_margin": 1}]


def test_hidden_zones_and_future_reveals_do_not_change_the_lesson():
    expected = report()
    for private in ("HIDDEN_A", "HIDDEN_B"):
        hidden = entity(8, private, 2, zone="HAND") + entity(9, private, 2, zone="DECK")
        hidden += entity(10, private, 1, zone="HAND") + entity(11, private, 1, zone="DECK")
        future = [change(5, "DAMAGE", 30), change(9, "ZONE", "HAND"),
                  record(f"SHOW_ENTITY - Updating Entity=9 CardID={private}"),
                  change(2, "PLAYSTATE", "WON"), change(3, "PLAYSTATE", "LOST")]
        assert report(before=hidden, after=future) == expected


def test_verifier_post_state_draw_tape_and_skip_decision_are_never_coach_inputs():
    replay = parse_powerlog(game())
    expected = coach(replay)
    cp, = replay.checkpoints
    replay.checkpoints[0] = replace(cp, post=replace(cp.post, entities={}),
                                    tape=OutcomeTape(((99, "FUTURE_DRAW"),)),
                                    reason=Reason.TRIGGER, reason_detail="block.unknown_trigger")
    assert expected["lessons"] and coach(replay) == expected


@pytest.mark.parametrize("before,target", [
    (entity(8, "", 2, kind="SPELL", zone="SECRET"), 5),
    ([change(7, "TAUNT", 1)], 5),  # illegal observed target
    ([change(7, "TAUNT", 1)], 7),  # no legal alternative
    ([change(6, "EXHAUSTED", 1)], 5),
    ([change(6, "CANT_ATTACK", 1)], 5),
    ([change(6, "TRIGGER_VISUAL", 1)], 5),
    ([change(6, "FORGETFUL", 1)], 5),
    ([change(6, "ALL_TARGETS_RANDOM", 1)], 5),
    ([change(7, "HEALTH_MINIMUM", 1)], 7),
    ([change(7, "CANT_BE_DESTROYED", 1)], 7),
    ([change(6, "CANT_DAMAGE", 1)], 5),
    ([change(7, "INCOMING_COMBAT_DAMAGE_CAP", 1)], 7),
    ([change(5, "DIVINE_SHIELD", 1)], 5),
    ([change(5, "DAMAGE", 5), change(7, "LIFESTEAL", 1)], 5),
    ([change(5, "DAMAGE", 5), change(7, "LIFESTEAL", 1)], 7),
    ([change(7, "DEATHRATTLE", 1)], 7),
    ([change(7, "DEATHRATTLE", 1)], 5),
    ([change(6, "AURA", 1)], 5),
    ([change(2, "CURRENT_PLAYER", 0), change(3, "CURRENT_PLAYER", 1)], 5),
])
def test_unsupported_attacks_and_forced_targets_are_not_comparisons(before, target):
    result = report(before=before, target=target)
    assert result["attacks"] == 1 and not result["lessons"]


def test_defending_lifesteal_only_excludes_the_affected_trade():
    extra = entity(8, "HEALER", 2, ATK=2, HEALTH=2, ZONE_POSITION=2, LIFESTEAL=1)
    lesson, = report(before=[change(5, "DAMAGE", 5), *extra])["lessons"]
    assert lesson["actual"]["target"] == 0
    assert lesson["alternatives"] == [{"target": 1, "damage": 0, "board_margin": 1}]


def test_unfinished_game_never_contributes_to_another_games_report():
    partial = report(complete=False)
    assert partial["completed_games"] == partial["attacks"] == 0 and partial["lessons"] == []
    assert coach(parse_powerlog(game() + game(complete=False))) == report()


def test_damaged_game_is_not_admitted_even_after_completion_marker():
    replay = parse_powerlog(game() + [record("not-a-packet PRIVATE")])
    assert replay.errors
    assert not coach(replay)["lessons"]


def test_implicitly_closed_action_is_excluded_even_in_completed_game():
    damaged = game(complete=False)[:-1] + [record("id=1", "DebugPrintOptions"), change(1, "STATE", "COMPLETE")]
    result = coach(parse_powerlog(damaged + game()))
    assert result["completed_games"] == result["attacks"] == 1
    assert [x["game"] for x in result["lessons"]] == [2]


def test_cli_only_writes_new_reports_for_completed_games(tmp_path, capsys):
    import json
    from scripts.replay_coach import main

    path, out = tmp_path / "Power.log", tmp_path / "coach.json"
    args = ["--input", str(path), "--output", str(out)]
    path.write_text("".join(game(complete=False)), encoding="utf-8")
    assert main(args) == 2 and not out.exists()
    path.write_text("".join(game()), encoding="utf-8")
    assert main(args) == 0
    assert main(args) == 2
    assert json.loads(out.read_bytes()) == report()
    assert str(path) not in str(capsys.readouterr())
