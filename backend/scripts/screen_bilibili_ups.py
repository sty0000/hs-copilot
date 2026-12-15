"""Run a bounded public search or rescore previously saved metadata offline."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT / "backend"))

from app.training.bilibili_screener import (
    MAX_REQUESTS, MIN_DELAY, QUERIES, fetch_public_metadata,
    offline_metadata, screening_report, validate_limits,
)

DEFAULT_OUTPUT = ROOT / ".local" / "data" / "bilibili_up_candidates_20261215.json"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--max-requests", type=int, default=MAX_REQUESTS, help="1 to 20, including failed requests")
    parser.add_argument("--delay", type=float, default=MIN_DELAY, help="seconds between requests (minimum 2)")
    parser.add_argument("--input-json", type=Path, help="offline video list, search response or earlier report")
    args = parser.parse_args(argv)

    try:
        validate_limits(args.max_requests, args.delay)
        if args.output.exists():
            parser.error("output already exists, choose a new --output to preserve earlier results")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        if args.input_json is not None:
            result = offline_metadata(json.loads(args.input_json.read_text(encoding="utf-8-sig")))
        else:
            result = fetch_public_metadata(max_requests=args.max_requests, delay=args.delay)
        report = screening_report(result)
        if args.input_json is None:
            report["search"] = {"queries": QUERIES, "max_requests": args.max_requests, "delay": args.delay}
        with args.output.open("x", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.write("\n")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    print(json.dumps({k: v for k, v in report.items() if k not in ("videos", "candidates")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
