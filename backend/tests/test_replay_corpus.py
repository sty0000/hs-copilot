import json

import pytest

from scripts import diagnose_replay_coverage as coverage
from test_powerlog_diff import change, opening, record, strike


def corpus(root, entries):
    path = root / "manifest.json"
    path.write_text(json.dumps(entries), encoding="utf8")
    return path


def test_log_builds_are_grouped_after_dedup_independently_of_manifest_patch(tmp_path):
    def game(build, damage):
        return opening() + [record(f"BuildNumber={build}", "DebugPrintGame")] + strike(damage)

    first = game(101, 4) + [change(1, "STATE", "COMPLETE")]
    (tmp_path / "old.log").write_text("".join(first + game(202, 5)), encoding="utf8")
    (tmp_path / "new.log").write_text("".join(first).replace("Number=101", "Number=303"), encoding="utf8")
    entries = [{"path": "old.log", "split": "regression", "patch": "1.0"},
               {"path": "new.log", "split": "heldout"}]
    splits = coverage.diagnose_corpus(corpus(tmp_path, entries))["splits"]
    assert splits["heldout"]["observed"]["cross_split"] == 1
    assert splits["heldout"]["diagnostic"]["by_build"] == {}
    diag = splits["regression"]["diagnostic"]
    assert diag["labels"]["patch"] == {"1.0": 2}
    assert set(diag["by_build"]) == {"101", "202"}
    assert diag["by_build"]["202"]["divergence_count"] == 1
    assert diag["live_options"]["verified_rate"] is None
    assert splits["regression"]["complete_only"]["by_build"] == {"101": diag["by_build"]["101"]}
    for key in ("games", "total_checkpoints", "matched", "divergence_count", "skipped_count"):
        assert sum(b[key] for b in diag["by_build"].values()) == diag[key]


def test_ambiguous_copies_do_not_prove_a_live_build_in_either_order(tmp_path):
    from test_live_projection import scene

    entries = []
    for build in (258741, 258742):
        path = tmp_path / f"{build}.log"
        path.write_text("".join(scene(build=build)), encoding="utf8")
        entries.append({"path": path.name, "split": "development"})
    for order in (entries, entries[::-1]):
        group = coverage.diagnose_corpus(corpus(tmp_path, order))["splits"]["development"]["diagnostic"]
        assert set(group["by_build"]) == {"unknown"}
        assert group["live_options"] == {"batches": 1, "by_status": {"unverified_build": 1}, "verified_rate": 0}


def test_blocker_ranking_counts_games_before_repeated_actions():
    from collections import Counter

    def batch(**counts):
        return dict(counts=Counter(), options=Counter(), partial=0, failed=0,
                    labels=coverage._labels({}),
                    blockers=Counter({("PLAY", "unsupported", key): n for key, n in counts.items()}))

    rows = coverage._group_report([batch(a=1, b=5), batch(a=1, c=5)])["blockers"]
    assert [(r["detail"], r["games"], r["actions"]) for r in rows] == [
        ("a", 2, 2), ("b", 1, 5), ("c", 1, 5)]


def test_relocated_build_and_postgame_options_cannot_change_verification_by_file_order(tmp_path):
    from test_live_projection import options, scene

    end = [change(1, "STATE", "COMPLETE")]
    copies = [scene() + end,
              scene(build=None) + [record("BuildNumber=258741", "DebugPrintGame")] + end + options()]
    entries = []
    for index, lines in enumerate(copies):
        path = tmp_path / f"{index}.log"
        path.write_text("".join(lines), encoding="utf8")
        entries.append({"path": path.name, "split": "regression"})
    for order in (entries, entries[::-1]):
        report = coverage.diagnose_corpus(corpus(tmp_path, order))["splits"]["regression"]["diagnostic"]
        assert report["live_options"] == {"batches": 1, "by_status": {"unverified_build": 1}, "verified_rate": 0}


def test_spectator_batches_are_excluded_before_splitting_and_deduplicating(tmp_path):
    from test_live_projection import scene

    watched = ["D 01:02:03.0000000 ================== Start Spectator Game\n", *scene(),
               "D 01:02:04.0000000 ================== End Spectator Game\n"]
    assert not coverage.option_counts(watched)
    (tmp_path / "mixed.log").write_text("".join(watched + scene(build=123)), encoding="utf8")
    path = corpus(tmp_path, [{"path": "mixed.log", "split": "regression"}])
    group = coverage.diagnose_corpus(path)["splits"]["regression"]
    assert group["observed"]["spectator_starts"] == group["observed"]["starts"] == 1
    assert set(group["diagnostic"]["by_build"]) == {"123"}
    assert group["diagnostic"]["live_options"]["verified_rate"] == 0
    (tmp_path / "watch.log").write_text("".join(watched), encoding="utf8")
    both = corpus(tmp_path, [{"path": name, "split": "regression"} for name in ("watch.log", "mixed.log")])
    out = tmp_path / "report.json"
    assert coverage.main(["--corpus", str(both), "--output", str(out)]) == 0
    stats = json.loads(out.read_bytes())["splits"]["regression"]["observed"]
    assert stats["spectator_starts"] == 2 and stats["starts"] == 1
    assert stats["empty_files"] == stats["parse_errors"] == 0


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
