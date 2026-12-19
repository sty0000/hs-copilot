"""Generate a standalone, card-agnostic patch-day rule index.

The input is a small JSON list of rules supplied by the caller.  No card data or
production database is read.  Output must name a path that does not yet exist.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Sequence

if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.contracts import FewShotExample
from app.llm.fewshot import FewShotIndex, structured_tags


_VERSION = 1


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON constant is not allowed: {value}")


def _load_source(source: Path) -> list[dict[str, Any]]:
    try:
        with source.open("r", encoding="utf-8") as handle:
            payload = json.load(handle, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise ValueError("patch-day source is not valid JSON") from exc
    if not isinstance(payload, list):
        raise ValueError("patch-day source must be a JSON array")
    if any(not isinstance(item, dict) for item in payload):
        raise ValueError("patch-day source entries must be objects")
    return payload


def _example(record: dict[str, Any]) -> FewShotExample:
    expected = {"example_id", "task", "prompt", "completion", "weight", "profession", "cost", "mechanics"}
    if set(record) != expected:
        raise ValueError("patch-day entries must contain exactly the documented fields")
    mechanics = record["mechanics"]
    if isinstance(mechanics, (str, bytes)) or not isinstance(mechanics, Sequence):
        raise TypeError("mechanics must be a JSON array")
    tags = structured_tags(profession=record["profession"], cost=record["cost"], mechanics=mechanics)
    return FewShotExample(
        example_id=record["example_id"],
        task=record["task"],
        prompt=record["prompt"],
        completion=record["completion"],
        weight=record["weight"],
        tags=tags,
    )


def generate_patch_day_index(source: str | Path, output: str | Path) -> Path:
    """Validate source rules and create one new deterministic JSON index."""
    source_path, output_path = Path(source), Path(output)
    if output_path.exists():
        raise FileExistsError(f"refusing to overwrite existing output: {output_path}")
    examples = FewShotIndex(_example(record) for record in _load_source(source_path)).examples
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(
            {"version": _VERSION, "examples": [example.to_dict() for example in examples]},
            handle,
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
            allow_nan=False,
        )
        handle.write("\n")
    return output_path


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="Caller-provided patch-day rules JSON array")
    parser.add_argument("--output", type=Path, required=True, help="New JSON index path; existing files are rejected")
    args = parser.parse_args(argv)
    try:
        generated = generate_patch_day_index(args.source, args.output)
    except (OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    print(generated)


if __name__ == "__main__":
    main()
