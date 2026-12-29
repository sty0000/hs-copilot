"""Black-box checks for the offline tracker audit. All inputs are synthetic."""
import json

import pytest

from scripts import verify_tracker_checkpoints as audit
from test_confirmed_plays import END, move, start
from test_early_plays import early_plays
from test_live_logs import entity, local_action, opening, record
from test_live_outcomes import COMPLETE, tag
from test_public_zone_counts import position


@pytest.fixture
def check(tmp_path, capsys):
    def run(raw, points, outcomes=(), **changes):
        power = tmp_path / "private-session.log"
        labels = tmp_path / "private-labels.json"
        power.write_bytes(raw)
        data = {"lines": raw.count(b"\n"), "checkpoints": points, "outcomes": outcomes, **changes}
        labels.write_text(json.dumps(data), encoding="utf8")
        rc = audit.main(["--power", str(power), "--expected", str(labels)])
        output = capsys.readouterr()
        assert output.err == ""
        report = json.loads(output.out)
        assert report["status"] == {0: "pass", 1: "fail", 2: "invalid"}[rc]
        for private in (str(tmp_path), power.name, labels.name, "SecretName",
                        "ENEMY_HIDDEN", "SECRET_DECK", "PRIVATE", "FIRST", "SPELL", "OWN"):
            assert private not in json.dumps(report, ensure_ascii=False)
        assert power.read_bytes() == raw
        return rc, report
    return run


def test_delayed_perspective_counts_ordered_plays_and_reads_outcome_past_last_checkpoint(check):
    pending = early_plays()
    pending.insert(1, record("PlayerID=2, PlayerName=SecretName#1234", "DebugPrintGame"))
    pending.extend(entity(8, "", ZONE="DECK", CONTROLLER=2))
    bound = pending + local_action()
    played = bound + [start(6), move(6, "PLAY"), END]
    raw = "".join(played + [tag(3, "WON"), COMPLETE]).replace("\n", "\r\n").encode("utf-8-sig")
    plays = [{"side": "opponent", "turn": 3}, {"side": "opponent", "turn": 4}]
    points = [
        {"line": len(pending), "phase": "perspective", "has_snapshot": False},
        {"line": len(bound), "phase": "live", "has_snapshot": True, "turn": 5,
         "own_hand": 1, "own_deck": 1, "opponent_hand": 0, "opponent_deck": 1,
         "own_played_count": 0, "opponent_played_count": 2, "plays": plays},
        {"line": len(played), "own_hand": 0, "own_played_count": 1,
         "plays": [*plays, {"side": "me", "turn": 5}]},
    ]
    rc, report = check(raw, points, ["win"])
    assert rc == 0
    assert report["wrong"] == report["missing"] == report["batch_differences"] == 0
    assert check(raw, points, ["loss"])[0] == 1
    assert check(raw, [{**points[1], "plays": plays[::-1]}], ["win"])[0] == 1


def test_unavailable_zero_and_contradicted_count_are_distinct(check):
    lines = opening() + local_action() + [tag(3, "LOST"), COMPLETE]
    rc, report = check("".join(lines).encode(), [
        {"line": len(opening()), "own_hand": 0},
        {"line": len(lines) - 2, "own_hand": 2},
        {"line": len(lines), "phase": "finished"},
    ], ["loss"])
    assert rc == 1
    assert report["wrong"] == report["missing"] == 1
    assert report["batch_differences"] == 0


FIRST_SEEN = {"turns": 0, "source": "unknown", "arrival": None}
DRAWN = {"turns": 0, "source": "deck", "arrival": 3}


def test_anonymous_positions_follow_reordering_and_require_a_snapshot(check):
    bound = opening() + local_action()
    drawn = bound + [move(5, "HAND"), position(4, 2), position(5, 1)]
    swapped = drawn + [position(4, 1), position(5, 2)]
    lines = swapped + [move(4, "PLAY"), move(5, "PLAY")]
    raw = "".join(lines).encode()
    rc, report = check(raw, [
        {"line": len(bound), "hand_order_known": False},
        {"line": len(drawn), "hand_order_known": True, "hand_slots": [DRAWN, FIRST_SEEN]},
        {"line": len(swapped), "hand_slots": [FIRST_SEEN, DRAWN]},
        {"line": len(lines), "hand_slots": [], "hand_order_known": False},
    ])
    assert rc == 0 and report["matched"] == 6
    rc, report = check(raw, [
        {"line": len(opening()), "hand_slots": []},
        {"line": len(bound), "hand_slots": [FIRST_SEEN], "hand_order_known": True},
        {"line": len(drawn), "hand_slots": [FIRST_SEEN, DRAWN]},
        {"line": len(swapped), "hand_slots": [{**FIRST_SEEN, "arrival": 3}, DRAWN]},
        {"line": len(lines), "hand_slots": [FIRST_SEEN]},
    ])
    assert rc == 1 and report["wrong"] == 1 and report["missing"] == 5
    assert report["issues"][3] == {"line": len(drawn), "field": "hand_slots", "kind": "wrong"}
    assert check(raw, [{"line": len(bound), "hand_slots": []}])[1]["wrong"] == 1
    assert check(raw, [{"line": len(bound) + 1, "hand_slots": [FIRST_SEEN]}])[1]["wrong"] == 1
    assert check(raw, [{"line": len(drawn), "hand_slots": [FIRST_SEEN, FIRST_SEEN]}])[1]["wrong"] == 1
    assert check(raw, [{"line": len(drawn), "hand_slots": [DRAWN, DRAWN]}])[1]["missing"] == 1


def test_verified_opening_and_t1_draw_are_different(check):
    from test_mulligan_tracking import offer, send

    lines = opening()
    lines[2] = record("    tag=TURN value=1")
    lines.extend([
        *entity(7, "", CONTROLLER=2, ZONE="HAND"), *entity(8, "", CONTROLLER=2, ZONE="HAND"),
        record("TAG_CHANGE Entity=2 tag=MULLIGAN_STATE value=INPUT"),
        record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=INPUT"),
        *offer(1, 3, (6, 7, 8)), send(1),
        record("TAG_CHANGE Entity=2 tag=MULLIGAN_STATE value=DONE"),
        record("TAG_CHANGE Entity=3 tag=MULLIGAN_STATE value=DONE"),
        move(5, "HAND"), position(4, 1), position(5, 2),
    ])
    slots = [{**FIRST_SEEN, "arrival": "opening"}, {**DRAWN, "arrival": 1}]
    point = {"line": len(lines), "turn": 1, "opponent_hand": 2, "hand_slots": slots}
    raw = "".join(lines).encode()
    assert check(raw, [point])[0] == 0
    slots[0] = {**FIRST_SEEN, "arrival": 1}
    assert check(raw, [point])[1]["wrong"] == 1


@pytest.mark.parametrize("ordered", [True, False])
def test_batch_comparison_includes_unlabelled_slots(check, monkeypatch, ordered):
    original = audit.Replay.flush

    async def flush(self):
        count = len(self.batch.lines)
        await original(self)
        if count > 1:
            self.adapter.instances.cards[4].source = "returned"

    monkeypatch.setattr(audit.Replay, "flush", flush)
    lines = opening() + local_action() + ([position(4, 1)] if ordered else [])
    rc, report = check("".join(lines).encode(), [{"line": len(lines), "opponent_hand": 1}])
    assert rc == 1 and report["batch_differences"] == 1
    assert report["issues"] == [{"field": "hand_slots", "line": len(lines), "kind": "batch_difference"}]


def test_conflicting_show_cannot_prove_a_return_time_in_either_batch(check):
    lines = opening() + [record("SHOW_ENTITY - Updating Entity=4 CardID=PRIVATE"),
                         record("    tag=ZONE value=PLAY"), record("    tag=ZONE value=HAND"),
                         *local_action(), position(4, 1)]
    expected = [{"line": len(lines), "hand_slots": [FIRST_SEEN]}]
    assert check("".join(lines).encode(), expected)[0] == 0


def test_unordered_batch_comparison_ignores_order_but_not_multiplicity(check, monkeypatch):
    original = audit.Replay.flush
    change_count = False

    async def flush(self):
        count = len(self.batch.lines)
        await original(self)
        if count > 1:
            cards = self.adapter.instances.cards
            cards[4] = cards.pop(4)
            if change_count:
                cards[4].source = "deck"

    monkeypatch.setattr(audit.Replay, "flush", flush)
    lines = opening() + local_action() + [move(5, "HAND"), *entity(7, "", CONTROLLER=1, ZONE="HAND")]
    raw = "".join(lines).encode()
    point = [{"line": len(lines), "hand_order_known": False, "opponent_hand": 3}]
    assert check(raw, point)[0] == 0
    change_count = True
    assert check(raw, point)[1]["batch_differences"] == 1


def test_spectator_marker_before_create_is_not_stripped(check):
    lines = ["D 01:01:00.0000000 ================== Start Spectator Game\n",
             *opening(), *local_action(), tag(3, "WON"), COMPLETE]
    raw = "".join(lines) + "D 01:03:00.0000000 ================== End Spectator Game\n"
    assert check(raw.encode(), [{"line": len(lines), "phase": "waiting", "has_snapshot": False}],
                 ["spectator"])[0] == 0


@pytest.mark.parametrize("points", [
    [], [{"line": 1}], [{"line": 0, "turn": 1}], [{"line": 999, "turn": 1}],
    [{"line": 1, "turn": 1}, {"line": 1, "turn": 2}],
    [{"line": 2, "turn": 1}, {"line": 1, "turn": 2}],
    [{"line": True, "turn": 1}], [{"line": 1, "turn": False}], [{"line": 1, "own_hand": -1}],
    [{"line": 1, "has_snapshot": 1}], [{"line": 1, "phase": "PRIVATE"}],
    [{"line": 1, "own_hand": 1, "PRIVATE": 1}],
    [{"line": 1, "plays": [{"turn": 1, "side": "opponent", "card_id": "PRIVATE"}]}],
    [{"line": 1, "hand_slots": [{**DRAWN, "card_id": "PRIVATE"}]}],
    [{"line": 1, "hand_slots": [{**DRAWN, "turns": -1}]}],
    [{"line": 1, "hand_slots": [{**DRAWN, "source": "PRIVATE"}]}],
    [{"line": 1, "hand_slots": [{**DRAWN, "arrival": False}]}],
    [{"line": 1, "hand_slots": [{**DRAWN, "arrival": 0}]}],
    [{"line": 1, "hand_slots": [{"turns": 0, "source": "deck"}]}],
    [{"line": 1, "hand_slots": [DRAWN], "opponent_hand": 0}],
    [{"line": 1, "hand_slots": [DRAWN], "turn": 1}],
    [{"line": 1, "hand_slots": [DRAWN, {**DRAWN, "arrival": "opening"}]}],
    [{"line": 1, "hand_slots": [DRAWN], "hand_order_known": False}],
    [{"line": 1, "hand_slots": [], "has_snapshot": False}],
    [{"line": 1, "hand_slots": [], "hand_order_known": True}],
])
def test_invalid_checkpoint_is_not_scored(check, points):
    assert check("".join(opening()).encode(), points)[0] == 2


def test_rejects_wrong_source_partial_tail_and_malformed_labels(check):
    raw = "".join(opening()).encode()
    points = [{"line": 1, "has_snapshot": False}]
    assert check(raw, points, lines=999)[0] == 2
    assert check(raw[:-1], points)[0] == 2
    assert check(raw.replace(b"GameState.", b"PowerTaskList."), points)[0] == 2
    assert check(raw, points, ["PRIVATE"])[0] == 2
    assert check(raw, points, PRIVATE=True)[0] == 2


def test_parse_failure_before_a_new_opening_cannot_be_hidden(check):
    lines = opening() + [record("Player EntityID=bad")] + opening() + local_action()
    rc, report = check("".join(lines).encode(), [{"line": len(lines), "own_hand": 1}])
    assert rc == 1 and report["reason"] == "replay_error"


def test_disagreement_at_a_public_checkpoint_fails_even_for_an_unlabelled_field(check, monkeypatch):
    # Simulate a batch-dependent regression without changing the expected hand size.
    original = audit.Replay.flush

    async def flush(self):
        count = len(self.batch.lines)
        await original(self)
        if count > 1:
            self.adapter.counters.numbered_turn = 99

    monkeypatch.setattr(audit.Replay, "flush", flush)
    lines = opening() + local_action()
    rc, report = check("".join(lines).encode(), [{"line": len(lines), "own_hand": 1}])
    assert rc == 1 and report["batch_differences"] == 1
    assert report["issues"] == [{"field": "turn", "line": len(lines), "kind": "batch_difference"}]


def test_unknown_or_missing_settlement_does_not_pass_as_a_win(check):
    lines = opening() + local_action()
    for tail in ([], [COMPLETE]):
        rc, report = check("".join(lines + tail).encode(), [{"line": len(lines), "has_snapshot": True}], ["win"])
        assert rc == 1 and report["missing"] == 1 and not report["wrong"]


def test_unlabelled_result_requires_a_settlement_but_cannot_score_a_winner(check):
    lines = opening() + local_action()
    points = [{"line": len(lines), "own_hand": 1}]
    raw = "".join(lines + [tag(3, "WON"), COMPLETE]).encode()
    rc, report = check(raw, points, [None])
    assert rc == 0 and report["unverified_outcomes"] == 1
    assert report["matched"] == 1
    assert check(raw, points, ["unknown"])[0] == 1
    assert check(raw, points, [])[0] == 1
    assert check("".join(lines).encode(), points, [None])[0] == 1


def test_rejects_duplicate_keys_and_explicit_null(tmp_path, capsys):
    for text in ('{"line":1,"line":2,"turn":3}', '{"line":1,"turn":null}'):
        with pytest.raises(ValueError):
            audit.labels('{"lines":2,"outcomes":[],"checkpoints":[' + text + ']}')
    filename = str(tmp_path / "SecretName")
    assert audit.main(["--power", filename, "--expected", filename]) == 2
    output = capsys.readouterr()
    assert not output.err and json.loads(output.out) == {"status": "invalid"}


def test_pause_before_an_ignored_line_does_not_age_the_split_replay(check, monkeypatch):
    from types import SimpleNamespace
    from app.logs import live

    clock = [1000]
    original = audit.Batch.poll_once

    async def slow_read(self):
        if len(self.lines) == 1 and "PowerTaskList" in self.lines[0]:
            clock[0] += 31
        return await original(self)

    monkeypatch.setattr(live, "time", SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(audit.Batch, "poll_once", slow_read)
    lines = opening() + local_action() + [record("IGNORED").replace("GameState.", "PowerTaskList.")]
    rc, report = check("".join(lines).encode(), [{"line": len(lines), "phase": "live"}])
    assert clock[0] == 1031 and rc == 0 and report["batch_differences"] == 0


def test_parser_errors_never_echo_private_arguments(capsys):
    assert audit.main(["--power", "p", "--expected", "e", "PRIVATE/path"]) == 2
    output = capsys.readouterr()
    assert not output.err and json.loads(output.out) == {"status": "invalid"}


def test_missing_input_is_reported_without_paths(tmp_path, capsys):
    rc = audit.main(["--power", str(tmp_path / "private-session.log"),
                     "--expected", str(tmp_path / "private-labels.json")])
    output = capsys.readouterr()
    assert rc == 2 and json.loads(output.out)["status"] == "invalid"
    assert output.err == "" and "private-" not in output.out
