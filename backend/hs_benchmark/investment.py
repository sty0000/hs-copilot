"""Apply the predeclared model-investment criteria to two local replay batches."""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
from math import ceil
from pathlib import Path
from random import Random

from .holdout_replay import Archive, PROTOCOL, evaluate, load_archive
from .mechanism_suite import ARMS, SPLITS


def _rank(values, p):
    return sorted(values)[ceil(p * len(values)) - 1]


def bootstrap(pairs: list[tuple[str, int]], *, seed=5, repeats=10_000) -> list[float] | None:
    """Sample whole source groups with replacement, weighting each case once per draw."""
    groups = defaultdict(list)
    for group, delta in pairs:
        groups[group].append(delta)
    if len(groups) < 5:
        return None
    totals = [(sum(group), len(group)) for _, group in sorted(groups.items())]
    rng = Random(seed)
    draws = []
    for _ in range(repeats):
        score = size = 0
        for _ in totals:
            gain, count = rng.choice(totals)
            score += gain
            size += count
        draws.append(score / size)
    return [_rank(draws, p) for p in (.025, .975)]


def _metrics(rows, arm):
    times = [r[arm]["elapsed_ms"] for r in rows if r[arm]["elapsed_ms"] is not None]
    stale = [r[arm]["stale"] for r in rows if r[arm]["stale"] is not None]
    return dict(
        times_known=len(times), stale_known=len(stale),
        p95_ms=_rank(times, .95) if times and len(times) == len(rows) else None,
        stale=sum(stale) if stale and len(stale) == len(rows) else None,
    )


def assess(report: dict) -> dict:
    """Keep uncertainty for missing evidence, even when all observed answers improved."""
    rows = report["attempts"]
    metrics = {arm: _metrics(rows, arm) for arm in ARMS}
    delta = report["full"]["text_vs_cvar"]["delta"]
    interval = None
    reasons = []
    if report["missing"] or not report["valid_pairs"] or delta is None:
        reasons.append("insufficient_replies")
    else:
        interval = bootstrap([(r["group"], int(r["text"]["correct"]) - int(r["cvar"]["correct"]))
                              for r in rows])
        if interval is None:
            reasons.append("too_few_sources")
        elif delta <= 0 or interval[0] <= 0:
            reasons.append("gain_not_established")
    if report["baseline"]["false_certifications"]:
        reasons.append("false_certification")
    for arm, measured in metrics.items():
        if measured["p95_ms"] is None or measured["stale"] is None:
            reasons.append(arm + "_unknown_cost")
        if measured["p95_ms"] is not None and measured["p95_ms"] > PROTOCOL["timeout_ms"]:
            reasons.append(arm + "_over_budget")
        if measured["stale"]:
            reasons.append(arm + "_stale")

    # Same denominator even for baseline wins and unrecoverable misses.
    # This is an upper bound on possible improvements, never a model estimate.
    by_id = {r["case_id"]: r for r in report["baseline"]["rows"]}
    ceiling = [(r["group"], int(by_id[r["case_id"]]["reachable"] and not r["cvar"]["correct"]))
               for r in rows]
    return dict(
        passed=not reasons, reasons=reasons, metrics=metrics, interval=interval,
        sources=len({r["group"] for r in rows}), best_possible_gains=sum(v for _, v in ceiling),
        best_possible_interval=bootstrap(ceiling),
    )


def decision(a: Archive | None = None, b: Archive | None = None) -> dict:
    """Always rebuild the trials and score from the original responses, never a summary."""
    if a and b:
        if a.run_id == b.run_id:
            raise ValueError("expected distinct runs")
        if a.model != b.model or a.model_sha256 != b.model_sha256:
            raise ValueError("expected the same model in both batches")
    batches = []
    for split, archive in zip(SPLITS[1:], (a, b), strict=True):
        result = evaluate(split, archive)
        batches.append(dict(
            split=split, provenance=result["provenance"], eligible=result["eligible"],
            valid_pairs=result["valid_pairs"], missing=result["missing"],
            false_certifications=result["baseline"]["false_certifications"],
            full=result["full"], intersection=result["intersection"], statuses=result["statuses"],
            **assess(result),
        ))
    passed = all(batch["passed"] for batch in batches)
    return dict(decision="review_small_model_inputs" if passed else "keep_cpu",
                protocol=PROTOCOL, batches=batches)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archives", type=Path, nargs=2, metavar=("HOLDOUT_A", "HOLDOUT_B"))
    parser.add_argument("--attest-local", action="store_true",
                        help="confirm authorized original local outputs and matching settings for both runs")
    args = parser.parse_args()
    if bool(args.archives) != args.attest_local:
        parser.error("supply two archives and --attest-local together")
    archives = [load_archive(path, split, authorized=args.attest_local)
                for path, split in zip(args.archives, SPLITS[1:], strict=True)] if args.archives else []
    print(json.dumps(decision(*archives), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
