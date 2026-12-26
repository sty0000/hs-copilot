import json

import pytest

from scripts import diagnose_replay_coverage as coverage
from test_powerlog_diff import change, opening, strike


def corpus(root, entries):
    path = root / "manifest.json"
    path.write_text(json.dumps(entries), encoding="utf8")
    return path


def test_corpus_preserves_old_diagnostics_without_promoting_partial_games(tmp_path, capsys):
    first = opening() + strike()
    second = opening() + [change(1, "TURN", 4)] + [change(1, "STATE", "COMPLETE")]
    src = tmp_path / "private-file.log"
    src.write_text("".join(first + second), encoding="utf8")
    manifest = corpus(tmp_path, [{"path": src.name, "split": "regression", "mode": "practice"}])
    out = tmp_path / "aggregate.json"
    assert coverage.main(["--corpus", str(manifest), "--output", str(out)]) == 0
    report = json.loads(out.read_bytes())["splits"]
    regression = report["regression"]
    full = regression["complete_only"]
    assert full["games"] == 1
    assert full["labels"]["patch"] == {"unknown": 1}
    assert full["labels"]["mode"] == {"practice": 1}
    assert full["actions"]["total_checkpoints"] == 0
    assert regression["observed"]["incomplete"] == 1
    old = coverage.diagnose([src])
    for key in ("by_kind", "actions", "total_checkpoints", "matched", "games"):
        assert regression["diagnostic"][key] == old[key]
    assert report["heldout"]["complete_only"]["mean_game_coverage"] is None
    raw = out.read_text(encoding="utf8") + capsys.readouterr().out
    for private in ("private-file", "GameAccountId", "SOLDIER", "card_id", "entity_id", str(tmp_path)):
        assert private not in raw


def test_copied_heldout_game_cannot_survive_a_shorter_training_copy(tmp_path):
    prefix = "".join(opening() + strike())
    whole = prefix + change(1, "STATE", "COMPLETE")
    (tmp_path / "old.log").write_text(prefix, encoding="utf8")
    (tmp_path / "later.log").write_text(whole.replace("01:02:03", "15:16:17"), encoding="utf8")
    entries = [{"path": "later.log", "split": "heldout"},
               {"path": "old.log", "split": "development"},
               {"path": "old.log", "split": "development"}]
    manifest = corpus(tmp_path, entries)
    out = tmp_path / "result.json"
    assert coverage.main(["--corpus", str(manifest), "--output", str(out)]) == 2
    splits = json.loads(out.read_bytes())["splits"]
    assert splits["heldout"]["complete_only"]["games"] == 0
    assert splits["heldout"]["observed"]["cross_split"] == 1
    assert splits["development"]["observed"]["duplicates"] == 1
    assert splits["development"]["diagnostic"]["matched"] == 1
    assert coverage.diagnose_corpus(corpus(tmp_path, entries[::-1]))["splits"] == splits


def test_unpaired_fragments_and_empty_files_are_explicit(tmp_path):
    (tmp_path / "cut.log").write_text("".join(strike()), encoding="utf8")
    (tmp_path / "other.log").write_text("unrecognized", encoding="utf8")
    path = corpus(tmp_path, [{"path": name, "split": "heldout"} for name in ("cut.log", "other.log")])
    split = coverage.diagnose_corpus(path)["splits"]["heldout"]
    assert split["observed"]["parse_errors"] == 2 and split["observed"]["fragments"] == 1
    assert split["complete_only"]["coverage_rate"] is None


def test_earlier_orphan_exposes_later_heldout_game_without_adding_checkpoints(tmp_path):
    segment = strike() + [change(1, "STATE", "COMPLETE")]
    another = opening() + [change(1, "STATE", "COMPLETE")]
    (tmp_path / "cut.log").write_text("".join(segment + another), encoding="utf8")
    (tmp_path / "whole.log").write_text("".join(opening() + segment), encoding="utf8")
    path = corpus(tmp_path, [{"path": "whole.log", "split": "heldout"},
                             {"path": "cut.log", "split": "development"}])
    out = tmp_path / "check.json"
    assert coverage.main(["--corpus", str(path), "--output", str(out)]) == 2
    splits = json.loads(out.read_bytes())["splits"]
    assert splits["development"]["observed"]["fragments"] == 1
    assert splits["development"]["diagnostic"]["total_checkpoints"] == 0
    assert splits["heldout"]["observed"]["cross_split"] == 1
    assert splits["heldout"]["complete_only"]["games"] == 0


def test_extra_player_tags_after_settlement_do_not_change_game_identity(tmp_path):
    whole = opening() + strike() + [change(1, "STATE", "COMPLETE")]
    (tmp_path / "a.log").write_text("".join(whole + [change(2, "PLAYSTATE", "WON")]), encoding="utf8")
    (tmp_path / "b.log").write_text("".join(whole + [change(3, "PLAYSTATE", "LOST")]), encoding="utf8")
    path = corpus(tmp_path, [{"path": "a.log", "split": "regression"},
                             {"path": "b.log", "split": "heldout"}])
    out = tmp_path / "check.json"
    assert coverage.main(["--corpus", str(path), "--output", str(out)]) == 2
    splits = json.loads(out.read_bytes())["splits"]
    assert splits["regression"]["complete_only"]["matched"] == 1
    assert splits["heldout"]["observed"]["complete"] == 1
    assert splits["heldout"]["observed"]["cross_split"] == 1
    assert splits["heldout"]["complete_only"]["games"] == 0


@pytest.mark.parametrize("field", ["split", "patch", "mode", "archetype", "name"])
def test_reject_freeform_labels_without_echoing_inputs(tmp_path, capsys, field):
    path = corpus(tmp_path, [{"path": "foo.log", "split": "regression", field: "player-private"}])
    out = tmp_path / "result.json"
    with pytest.raises(SystemExit):
        coverage.main(["--corpus", str(path), "--output", str(out)])
    assert not out.exists() and "player-private" not in capsys.readouterr().err
