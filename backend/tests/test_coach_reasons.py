"""One public lesson or a single fixed explanation per attack."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.game.replay_coach import coach, detailed_coach
from app.game.replay_diff import parse_powerlog
from test_powerlog_diff import change, entity, record
from test_replay_coach import game


@pytest.mark.parametrize("before,target,reason", [
    ([change(6, "CANT_ATTACK", 1)], 5, "source"),
    ([change(2, "CURRENT_PLAYER", 0)], 5, "turn"),
    ([change(6, "AURA", 1)], 5, "board"),
    ([change(7, "TAUNT", 1)], 5, "target"),
    ([change(7, "TAUNT", 1)], 7, "no_alternative"),
    ([change(7, "DEATHRATTLE", 1)], 7, "deathrattle"),
    ([change(7, "DEATHRATTLE", 1)], 5, "deathrattle"),
    ([change(7, "LIFESTEAL", 1)], 7, "lifesteal"),
    ([change(7, "LIFESTEAL", 1)], 5, "lifesteal"),
])
def test_one_reason_per_excluded_attack(before, target, reason):
    replay = parse_powerlog(game(before=before, target=target))
    assert detailed_coach(replay, game=4) == {
        "schema": "attack-coach-v2", "game": 4, "completed_games": 1, "attacks": 1,
        "lessons": [], "skipped": [{"game": 4, "turn": 3, "player": 1, "reason": reason}],
    }
    assert coach(replay)["lessons"] == []


def test_only_public_inputs_are_required_and_unknown_actor_is_not_guessed():
    replay = parse_powerlog(game(before=entity(8, "PRIVATE", 2, zone="HAND")))
    cp, = replay.checkpoints
    expected = coach(replay)["lessons"][0]
    # No post, outcome, tape, packet number or verifier fields are present.
    def point(source, snapshot):
        return SimpleNamespace(game=1, kind="ATTACK", source=source, target=cp.target, pre=snapshot)

    replay.checkpoints[:] = [
        point(cp.source, cp.pre),
        point(8, replace(cp.pre, turn=0)),
        point(cp.source, replace(cp.pre, entities={k: v for k, v in cp.pre.entities.items() if k != 5})),
    ]
    report = detailed_coach(replay, game=7)
    assert report["attacks"] == 3
    assert report["lessons"] == [{**expected, "game": 7}]
    assert report["skipped"] == [
        {"game": 7, "turn": 0, "player": 0, "reason": "source"},
        {"game": 7, "turn": 3, "player": 1, "reason": "hero"},
    ]
    assert "PRIVATE" not in str(report)


def test_v2_does_not_use_future_or_hidden_identities():
    expected = detailed_coach(parse_powerlog(game()), game=1)
    hidden = entity(8, "HIDDEN", 2, zone="HAND") + entity(9, "PRIVATE", 2, zone="DECK")
    future = [change(9, "ZONE", "HAND"), record("SHOW_ENTITY - Updating Entity=9 CardID=FUTURE"),
              change(2, "PLAYSTATE", "LOST"), change(3, "PLAYSTATE", "WON")]
    assert detailed_coach(parse_powerlog(game(before=hidden, after=future)), game=1) == expected


def test_reject_non_unique_or_damaged_input_and_stop_before_each_checkpoint():
    for lines in (game(complete=False), game() + game(), game() + [record("not-a-packet PRIVATE")]):
        with pytest.raises(ValueError, match="one complete game"):
            detailed_coach(parse_powerlog(lines), game=1)
    replay = parse_powerlog(game())
    replay.checkpoints *= 2
    calls = []

    def check():
        calls.append(True)
        if len(calls) == 2:
            raise InterruptedError

    with pytest.raises(InterruptedError):
        detailed_coach(replay, game=1, check=check)
