"""Run the classic Hearthstone benchmark against one OpenAI-compatible endpoint."""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Sequence

import httpx

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT / "backend"))

from hs_benchmark.runner import (
    DEFAULT_KEY_ENV, DEFAULT_MAX_TOKENS, DEFAULT_TIMEOUT, SUITES, run_benchmark,
)


def default_output(suite: str, model: str) -> Path:
    name = re.sub(r"[^\w.-]+", "_", model).strip(" .")
    if not name:
        raise ValueError("model must have a usable filename")
    return ROOT / "experiments" / "v2" / "benchmark-eval" / f"{suite}_{name}.json"


def main(argv: Sequence[str] | None = None, *, transport: httpx.BaseTransport | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=SUITES, default="all")
    parser.add_argument("--base-url", required=True, help="API root, /v1 base or full chat completions URL")
    parser.add_argument("--model", required=True)
    parser.add_argument("--api-key-env", default=DEFAULT_KEY_ENV, help="environment variable name for the bearer key")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="HTTP timeout in seconds")
    parser.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS)
    parser.add_argument("--output", type=Path, help="new report path (existing files are never overwritten)")
    parser.add_argument("--fixture-cards", action="store_true", help="use the two pinned offline card snapshots")
    parser.add_argument("--disable-thinking", action="store_true", help="opt into llama-server thinking controls")
    args = parser.parse_args(argv)
    try:
        report = run_benchmark(
            suite=args.suite, base_url=args.base_url, model=args.model, api_key_env=args.api_key_env,
            timeout=args.timeout, max_tokens=args.max_tokens, transport=transport,
            output=args.output or default_output(args.suite, args.model), fixture_cards=args.fixture_cards,
            disable_thinking=args.disable_thinking,
        )
    except FileExistsError:
        parser.error("output already exists, choose a new --output")
    except OSError:
        parser.error("cannot read the suite or write the report")
    except ValueError as exc:
        parser.error(str(exc))

    print(json.dumps({k: v for k, v in report.items() if k != "results"}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
