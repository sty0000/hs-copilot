"""Make a local, identity-free attack comparison from finished games."""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.game.replay_coach import coach
from app.game.replay_diff import parse_powerlog


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.output.suffix.lower() != ".json":
        parser.error("choose a new JSON output")
    previous = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        with args.input.open(encoding="utf-8-sig") as stream:
            replay = parse_powerlog(stream)
        report = coach(replay)
        if not report["completed_games"]:
            print("No complete, parseable games.", file=sys.stderr)
            return 2
        data = json.dumps(report, separators=(",", ":")).encode("ascii")
        if len(data) > 2_000_000:
            print("Report too large. Use a shorter log.", file=sys.stderr)
            return 2
        with args.output.open("xb") as output:
            output.write(data)
        print(f"Complete games: {report['completed_games']} | attacks: {report['attacks']} | "
              f"comparisons: {len(report['lessons'])} | excluded game segments: "
              f"{replay.games - report['completed_games']}")
        return 0
    except (OSError, UnicodeError, ValueError, RecursionError):
        print("Cannot read log or create a new report.", file=sys.stderr)
        return 2
    finally:
        logging.disable(previous)


if __name__ == "__main__":
    raise SystemExit(main())
