"""Score authorized local Gate 3 archives without any inference client."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re

from .mechanism_suite import ARMS, SPLITS, Trial, gate, summarize, trials

PROTOCOL = dict(version=1, temperature=0, seed=5, enable_thinking=False,
                stream=False, max_tokens=160, timeout_ms=5500, top_k=3)
MAX_BYTES = 2_000_000


@dataclass(frozen=True)
class Archive:
    split: str
    digest: str
    run_id: str
    model: str
    model_sha256: str
    records: dict[tuple[str, str], dict]


def _unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _record(row):
    if (type(row) is not dict or set(row) != {
            "case_id", "arm", "prompt", "status", "text", "finish_reason", "status_code", "elapsed_ms", "stale"}
            or not all(isinstance(row[k], str) and row[k] for k in ("case_id", "prompt"))
            or row["arm"] not in ARMS or row["status"] not in ("complete", "timeout", "error")
            or not isinstance(row["text"], str)
            or (row["stale"] is not None and type(row["stale"]) is not bool)):
        raise ValueError("invalid result record")
    ms = row["elapsed_ms"]
    if ms is not None and (type(ms) not in (int, float) or not 0 <= ms <= 86_400_000):
        raise ValueError("invalid duration")
    code, reason = row["status_code"], row["finish_reason"]
    if row["status"] == "complete":
        if type(code) is not int or not 100 <= code <= 599 or (reason is not None and type(reason) is not str):
            raise ValueError("invalid completion metadata")
    elif code is not None or reason is not None or row["text"]:
        raise ValueError("unexpected payload on transport failure")
    return row["case_id"], row["arm"]


def load_archive(path: Path, split: str, *, authorized: bool = False) -> Archive:
    """The operator must separately check local provenance and authorization."""
    if authorized is not True:
        raise ValueError("local origin and authorization not confirmed")
    with path.open("rb") as source:
        data = source.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("archive size exceeded")
    try:
        payload = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    except RecursionError as exc:
        raise ValueError("invalid archive") from exc
    if (type(payload) is not dict or set(payload) != {
            "split", "source", "run_id", "model", "model_sha256", "protocol", "responses"}
            or split not in SPLITS[1:] or payload["split"] != split or payload["source"] != "authorized-local"
            or not all(type(payload[k]) is str and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}", payload[k])
                       for k in ("run_id", "model", "model_sha256"))
            or re.search(r"mock|fake|stub|simulat|synthetic|dummy", payload["model"], re.I)
            or not re.fullmatch("[a-f0-9]{64}", payload["model_sha256"])
            or json.dumps(payload["protocol"], sort_keys=True) != json.dumps(PROTOCOL, sort_keys=True)
            or type(payload["responses"]) is not list):
        raise ValueError("ineligible archive provenance or settings")
    records = {}
    for row in payload["responses"]:
        key = _record(row)
        if key in records:
            raise ValueError("duplicate response")
        records[key] = row
    return Archive(split, hashlib.sha256(data).hexdigest(), payload["run_id"], payload["model"],
                   payload["model_sha256"], records)


def _requests(batch):
    return {(t.case.case_id, arm): t.prompts[arm] for t in batch
            if t.summary["excluded"] is None for arm in ARMS}


def requests(split: str) -> dict:
    if split not in SPLITS[1:]:
        raise ValueError("expected holdout split")
    return dict(split=split, protocol=PROTOCOL,
                requests=[dict(case_id=key, arm=arm, prompt=prompt)
                          for (key, arm), prompt in _requests(trials(split)).items()])


class _Recorded:
    def __init__(self, record):
        self.record = record
        self.matched = False

    async def complete(self, request, endpoint):
        self.matched = (
            request.prompt == self.record["prompt"] and request.max_tokens == PROTOCOL["max_tokens"]
            and request.timeout * 1000 == PROTOCOL["timeout_ms"]
            and not request.stream and not request.enable_thinking
        )
        return {key: self.record[key] for key in ("text", "status_code", "finish_reason")}


def _score(t: Trial, arm, row):
    chosen = t.baseline
    ms = stale = None
    status = "missing"
    if row is not None:
        ms, stale, status = row["elapsed_ms"], row["stale"], row["status"]
        if status == "complete":
            if stale:
                status = "stale"
            elif ms is not None and ms > PROTOCOL["timeout_ms"]:
                status = "timeout"
            else:
                router = _Recorded(row)
                answer = gate(t.case, t.routes, t.risks, arm, router)
                if not router.matched:
                    raise ValueError("gate request changed")
                status = answer["fallback_reason"] or answer["gate"]
                if answer["gate"] == "gate3" and answer["llm_used"]:
                    status, chosen = "valid", answer["chosen_line_id"]
    return dict(status=status, elapsed_ms=ms, stale=stale,
                selected=chosen if row is not None else None,
                correct=t.correct[chosen] if row is not None else None)


def _contrasts(rows, available):
    report = {}
    for new, old in (("text", "cvar"), ("plain", "cvar"), ("text", "plain")):
        gains = losses = delta = None
        if available and rows:
            gains = sum(r[new]["correct"] and not r[old]["correct"] for r in rows)
            losses = sum(r[old]["correct"] and not r[new]["correct"] for r in rows)
            delta = (gains - losses) / len(rows)
        report[f"{new}_vs_{old}"] = dict(n=len(rows), gains=gains, losses=losses, delta=delta)
    return report


def evaluate(split: str, archive: Archive | None = None) -> dict:
    if split not in SPLITS[1:] or (archive and archive.split != split):
        raise ValueError("expected matching holdout split")
    batch = trials(split)
    expected = _requests(batch)
    records = archive.records if archive else {}
    if any(expected.get(k) != row["prompt"] for k, row in records.items()):
        raise ValueError("unknown request or prompt mismatch")
    rows = []
    for t in batch:
        if t.summary["excluded"] is not None:
            continue
        row = dict(case_id=t.case.case_id, group=t.case.group,
                   cvar=dict(selected=t.baseline, correct=t.correct[t.baseline]))
        for arm in ARMS:
            row[arm] = _score(t, arm, records.get((t.case.case_id, arm)))
        rows.append(row)
    valid = [r for r in rows if all(r[a]["status"] == "valid" for a in ARMS)]
    missing = len(expected) - len(records)
    provenance = None if not archive else dict(
        sha256=archive.digest, run_id=archive.run_id, model=archive.model, model_sha256=archive.model_sha256,
    )
    return dict(
        split=split, protocol=PROTOCOL, provenance=provenance, baseline=summarize(batch),
        eligible=len(rows), valid_pairs=len(valid), missing=missing,
        statuses={arm: dict(Counter(r[arm]["status"] for r in rows)) for arm in ARMS},
        attempts=rows, intersection=_contrasts(valid, bool(valid)),
        full=_contrasts(rows, not missing and bool(valid)),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("split", choices=SPLITS[1:])
    parser.add_argument("--requests", action="store_true")
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--attest-local", action="store_true",
                        help="confirm authorized, unmodified local output and matching settings")
    args = parser.parse_args()
    if bool(args.archive) != args.attest_local or (args.requests and args.archive):
        parser.error("supply archive and --attest-local together, separately from --requests")
    archive = load_archive(args.archive, args.split, authorized=args.attest_local) if args.archive else None
    result = requests(args.split) if args.requests else evaluate(args.split, archive)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
