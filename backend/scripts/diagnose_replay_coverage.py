"""Aggregate first blocking rules across local Power.log files without exporting events."""
from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import Counter
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.game.replay_diff import ACTIONS, parse_powerlog, verify_replay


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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, action="append", required=True, help="repeat for each log")
    parser.add_argument("--output", type=Path, required=True, help="new aggregate .json file")
    args = parser.parse_args(argv)
    previous = logging.root.manager.disable
    try:
        # hslog may log raw input, including player names and account identifiers.
        logging.disable(logging.CRITICAL)
        if args.output.suffix.lower() != ".json" or args.output.exists():
            parser.error("choose a new .json output")
        seen = set()
        for path in args.input:
            if not path.is_file():
                parser.error("input must be a readable log file")
            stat = path.stat()
            identity = (stat.st_dev, stat.st_ino) if stat.st_ino else path.resolve()
            if identity in seen:
                parser.error("duplicate input")
            seen.add(identity)
        report = diagnose(args.input)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as handle:
            json.dump(report, handle, allow_nan=False, sort_keys=True, indent=2)
            handle.write("\n")
    except Exception as exc:
        # Do not surface parser text, tracebacks or local paths on the CLI.
        parser.error(f"coverage diagnosis failed ({type(exc).__name__})")
    finally:
        logging.disable(previous)
    print(json.dumps({k: v for k, v in report.items() if k not in {"inputs", "blockers"}}, sort_keys=True))
    if report["parse_errors"] or report["export_errors"] or any(not r["in_scope"] for r in report["inputs"]):
        return 2
    return int(bool(report["divergence_count"] or report["partial_weapon_failures"]))


if __name__ == "__main__":
    raise SystemExit(main())
