"""Check a local Power.log against the deterministic engine. Never contacts the client."""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.game.replay_diff import verify_powerlog


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="read-only Power.log")
    parser.add_argument("--output", type=Path, required=True, help="new JSON report")
    args = parser.parse_args(argv)
    if args.output.exists():
        parser.error("output already exists")
    try:
        report = verify_powerlog(args.input)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(report, output, ensure_ascii=False, allow_nan=False, indent=2)
            output.write("\n")
    except (OSError, UnicodeError) as exc:
        parser.error(f"cannot read log or write report ({type(exc).__name__})")
    print(json.dumps({k: v for k, v in report.items() if k not in {"checkpoints", "divergences"}},
                     ensure_ascii=False, sort_keys=True))
    for row in report["divergences"]:
        print(json.dumps(row, ensure_ascii=False, sort_keys=True))
    if report["errors"] or not report["in_scope"]:
        return 2
    return int(bool(report["divergences"] or report["partial_weapon_failures"]))


if __name__ == "__main__":
    # hslog diagnostics may contain raw lines. Use only the structured diagnostics above.
    logging.disable(logging.WARNING)
    raise SystemExit(main())
