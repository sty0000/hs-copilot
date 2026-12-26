"""Aggregate first blocking rules across local Power.log files without exporting events."""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from collections import Counter
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.game.replay_diff import ACTIONS, parse_powerlog, verify_replay
from app.game.replay_groups import duplicate_groups, fingerprint, game_build, is_start, split_games
from app.game.replay_options import option_counts


ACTION_KINDS = tuple(sorted(action.name for action in ACTIONS))
KINDS = (*ACTION_KINDS, "TURN")


def _metrics(counts: Counter, kinds=KINDS) -> dict:
    matched = sum(counts[k, "MATCH"] for k in kinds)
    divergences = sum(counts[k, "DIVERGENCE"] for k in kinds)
    skipped = sum(counts[k, "SKIPPED_OUT_OF_SCOPE"] for k in kinds)
    in_scope = matched + divergences
    total = in_scope + skipped
    return {
        "total_checkpoints": total, "in_scope": in_scope, "matched": matched,
        "divergence_count": divergences, "skipped_count": skipped,
        "coverage_rate": in_scope / total if total else None,
        "consistency_rate": matched / in_scope if in_scope else None,
    }


def diagnose(paths: list[Path]) -> dict:
    """Pool counts, never file percentages. Retain no checkpoint rows between files."""
    inputs = []
    counts = Counter()
    reasons = Counter()
    blockers = Counter()
    input_counts = Counter()
    for index, path in enumerate(paths, 1):
        with path.open(encoding="utf-8-sig") as handle:
            report = verify_replay(parse_powerlog(handle), include_skip_details=True)
        current = Counter((row["kind"], row["status"]) for row in report["checkpoints"])
        if _metrics(current)["total_checkpoints"] != report["total_checkpoints"]:
            raise ValueError("unknown checkpoint kind or status")
        counts.update(current)
        reasons.update(report["skipped_out_of_scope"])
        skipped = Counter((row["kind"], row["reason"], row["skip_detail"])
                          for row in report["checkpoints"] if row["status"] == "SKIPPED_OUT_OF_SCOPE")
        blockers.update(skipped)
        input_counts.update(skipped.keys())
        inputs.append({
            "input": index, "games": report["games"], **_metrics(current),
            "by_kind": {k: _metrics(current, (k,)) for k in KINDS},
            "parse_errors": sum(e["stage"] == "parse" for e in report["errors"]),
            "export_errors": sum(e["stage"] == "export" for e in report["errors"]),
            "partial_weapon_checks": len(report["partial_weapon_checks"]),
            "partial_weapon_failures": report["partial_weapon_failures"],
        })
        del report
    totals = ("games", "parse_errors", "export_errors", "partial_weapon_checks", "partial_weapon_failures")
    return {
        "schema_version": 1, "inputs": inputs, **_metrics(counts),
        **{key: sum(item[key] for item in inputs) for key in totals},
        "actions": _metrics(counts, ACTION_KINDS),
        "by_kind": {k: _metrics(counts, (k,)) for k in KINDS},
        "skipped_out_of_scope": dict(reasons),
        "blockers": [
            {"kind": k, "reason": r, "detail": d, "count": n, "input_count": input_counts[k, r, d]}
            for (k, r, d), n in sorted(blockers.items(), key=lambda item: (-item[1], item[0]))
        ],
    }


SPLITS = ("regression", "development", "heldout")


def _labels(entry: dict) -> dict:
    labels = {key: entry.get(key, "unknown") for key in ("patch", "mode", "archetype")}
    if (not re.fullmatch(r"unknown|\d{1,3}(?:\.\d{1,6}){1,3}", labels["patch"])
            or labels["mode"] not in ("unknown", "standard", "wild", "twist", "practice", "casual", "ranked")
            or labels["archetype"] not in ("unknown", "aggro", "tempo", "midrange", "control", "combo")):
        raise ValueError("invalid corpus labels")
    return labels


def _group_report(games: list[dict]) -> dict:
    counts, blockers, occurrences = Counter(), Counter(), Counter()
    options = Counter()
    rates = []
    for game in games:
        rate = _metrics(game["counts"])["coverage_rate"]
        if rate is not None:
            rates.append(rate)
        counts.update(game["counts"])
        blockers.update(game["blockers"])
        occurrences.update(game["blockers"].keys())
        options.update(game["options"])
    batches = options.total()
    ordered = sorted(blockers, key=lambda key: (-occurrences[key], -blockers[key], key))
    return {
        "games": len(games),
        "games_with_checkpoints": len(rates),
        "mean_game_coverage": sum(rates) / len(rates) if rates else None,
        "games_with_actions": sum(bool(_metrics(g["counts"], ACTION_KINDS)["total_checkpoints"]) for g in games),
        "games_with_scope": sum(bool(_metrics(g["counts"])["in_scope"]) for g in games),
        "games_with_divergences": sum(bool(_metrics(g["counts"])["divergence_count"]) for g in games),
        "partial_weapon_checks": sum(g["partial"] for g in games),
        "partial_weapon_failures": sum(g["failed"] for g in games),
        **_metrics(counts), "actions": _metrics(counts, ACTION_KINDS),
        "by_kind": {kind: _metrics(counts, (kind,)) for kind in KINDS},
        "labels": {key: dict(Counter(g["labels"][key] for g in games))
                   for key in ("patch", "mode", "archetype")},
        "blockers": [dict(kind=k, reason=r, detail=d, actions=blockers[k, r, d], games=occurrences[k, r, d])
                     for k, r, d in ordered],
        "live_options": {"batches": batches, "by_status": dict(options),
                         "verified_rate": options["verified_scope"] / batches if batches else None},
    }


def _build_report(games: list[dict]) -> dict:
    groups = {}
    for game in games:
        groups.setdefault(game["build"], []).append(game)
    return {**_group_report(games), "by_build": {key: _group_report(group) for key, group in groups.items()}}


def diagnose_corpus(manifest: Path) -> dict:
    """Keep historical coverage comparable while isolating complete games for evaluation."""
    entries = json.loads(manifest.read_text(encoding="utf-8-sig"))
    if not isinstance(entries, list) or not entries:
        raise ValueError("expected a nonempty list")
    raw = {split: Counter(files=0, starts=0, complete=0, incomplete=0, fragments=0, empty_files=0,
                          parse_errors=0, export_errors=0, duplicates=0, cross_split=0) for split in SPLITS}
    games, keys = [], []
    for entry in entries:
        labels = _labels(entry)
        if entry.keys() - {"path", "split", *labels}:
            raise ValueError("unexpected corpus field")
        split = entry["split"]
        stats = raw[split]
        path = manifest.parent / entry["path"]
        if path.suffix.lower() != ".log":
            raise ValueError("expected Power.log")
        stats["files"] += 1
        starts = 0
        previous_spectators = stats["spectator_starts"]
        previous_fragments = stats["fragments"]
        with path.open(encoding="utf-8-sig") as handle:
            for lines in split_games(handle, stats=stats):
                if not is_start(lines[0]):
                    stats["fragments"] += 1
                    # An orphan cannot supply checkpoints, but its contents
                    # may already have exposed a later evaluation game.
                    keys.append(fingerprint(lines))
                    games.append({"split": split, "fragment": True})
                    continue
                starts += 1
                stats["starts"] += 1
                replay = parse_powerlog(lines)
                summary = verify_replay(replay, include_skip_details=True)
                complete = 1 in replay.completed_games and not replay.errors
                stats["complete" if complete else "incomplete"] += 1
                for error in replay.errors:
                    stats[error["stage"] + "_errors"] += 1
                rows = summary["checkpoints"]
                counts = Counter((row["kind"], row["status"]) for row in rows)
                if _metrics(counts)["total_checkpoints"] != summary["total_checkpoints"]:
                    raise ValueError("unexpected checkpoint")
                blockers = Counter((r["kind"], r["reason"], r["skip_detail"]) for r in rows
                                   if r["status"] == "SKIPPED_OUT_OF_SCOPE")
                keys.append(fingerprint(lines))
                games.append(dict(split=split, complete=complete, labels=labels, counts=counts, blockers=blockers,
                                  build=game_build(lines), options=option_counts(lines),
                                  partial=len(summary["partial_weapon_checks"]), failed=summary["partial_weapon_failures"]))
        if not starts and (stats["spectator_starts"] == previous_spectators
                           or stats["fragments"] != previous_fragments):
            stats["empty_files"] += 1
            stats["parse_errors"] += 1

    groups = {}
    for group, game in zip(duplicate_groups(keys), games, strict=True):
        groups.setdefault(group, []).append(game)
    kept = {split: [] for split in SPLITS}
    for members in groups.values():
        # Exposure to an earlier split takes priority even when its copy is shorter.
        first = min(members, key=lambda g: (SPLITS.index(g["split"]), bool(g.get("fragment")),
                                           not g.get("complete"), -sum(g.get("counts", {}).values())))
        if not first.get("fragment"):
            # Never assign a version from a different split, an orphan, or a
            # conflicting copy of the same event stream.
            copies = [g for g in members if not g.get("fragment") and g["split"] == first["split"]]
            builds = {g["build"] for g in copies}
            if len(builds) != 1:
                first["build"] = "unknown"
            # A copied build line may occur later than the option it would
            # authorize. Do not grant proof based on manifest order.
            peers = [g["options"] for g in copies if g["complete"] == first["complete"]
                     and g["counts"].total() == first["counts"].total()]
            if first["build"] == "unknown" or any(peer != peers[0] for peer in peers):
                total = max(peer.total() for peer in peers)
                excluded = max(peer["ineligible"] for peer in peers)
                first["options"] = +Counter(ineligible=excluded, unverified_build=total - excluded)
            kept[first["split"]].append(first)
        for game in members:
            if game is not first and not game.get("fragment"):
                raw[game["split"]]["duplicates" if game["split"] == first["split"] else "cross_split"] += 1
    return {"schema_version": 2, "splits": {
        name: {"observed": dict(raw[name]), "diagnostic": _build_report(batch),
               "complete_only": _build_report([g for g in batch if g["complete"]])}
        for name, batch in kept.items()}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--input", type=Path, action="append", help="repeat for each log")
    inputs.add_argument("--corpus", type=Path, help="local JSON manifest of split-labelled logs")
    parser.add_argument("--output", type=Path, required=True, help="new aggregate .json file")
    args = parser.parse_args(argv)
    previous = logging.root.manager.disable
    try:
        # hslog may log raw input, including player names and account identifiers.
        logging.disable(logging.CRITICAL)
        if args.output.suffix.lower() != ".json" or args.output.exists():
            parser.error("choose a new .json output")
        seen = set()
        for path in args.input or ():
            if not path.is_file():
                parser.error("input must be a readable log file")
            stat = path.stat()
            identity = (stat.st_dev, stat.st_ino) if stat.st_ino else path.resolve()
            if identity in seen:
                parser.error("duplicate input")
            seen.add(identity)
        report = diagnose_corpus(args.corpus) if args.corpus else diagnose(args.input)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as handle:
            json.dump(report, handle, allow_nan=False, sort_keys=True, indent=2)
            handle.write("\n")
    except Exception as exc:
        # Do not surface parser text, tracebacks or local paths on the CLI.
        parser.error(f"coverage diagnosis failed ({type(exc).__name__})")
    finally:
        logging.disable(previous)
    if args.corpus:
        splits = report["splits"]
        print(json.dumps({name: batch["observed"] for name, batch in splits.items()}, sort_keys=True))
        for batch in splits.values():
            observed = batch["observed"]
            if observed["parse_errors"] or observed["export_errors"] or observed["cross_split"]:
                return 2
        return int(any(b["diagnostic"]["divergence_count"] or b["diagnostic"]["partial_weapon_failures"]
                       for b in splits.values()))
    print(json.dumps({k: v for k, v in report.items() if k not in {"inputs", "blockers"}}, sort_keys=True))
    if report["parse_errors"] or report["export_errors"] or any(not r["in_scope"] for r in report["inputs"]):
        return 2
    return int(bool(report["divergence_count"] or report["partial_weapon_failures"]))


if __name__ == "__main__":
    raise SystemExit(main())
