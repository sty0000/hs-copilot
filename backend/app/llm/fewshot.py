"""Structured, offline retrieval of bounded few-shot examples.

The index accepts only reusable prompt/completion examples.  It never accepts a
card catalogue, connects to a production database, or performs fuzzy matching:
every requested profession, cost, and mechanism tag must be present.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence
from urllib.parse import quote

from app.core.contracts import FewShotExample


_TAG_VALUE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_JSON_INDEX_VERSION = 1
_SQLITE_TABLE = "few_shot_examples"


def _tag_value(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    normalized = value.strip().lower()
    if not _TAG_VALUE.fullmatch(normalized):
        raise ValueError(f"{field} must contain only lowercase letters, digits, '_' or '-'")
    return normalized


def _cost(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("cost must be a non-negative integer")
    return value


def _mechanics(values: object) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise TypeError("mechanics must be a sequence of strings")
    normalized = tuple(_tag_value(value, "mechanic") for value in values)
    if not normalized:
        raise ValueError("mechanics must contain at least one tag")
    if len(normalized) != len(set(normalized)):
        raise ValueError("mechanics must be unique")
    return tuple(sorted(normalized))


@dataclass(frozen=True, slots=True)
class FewShotQuery:
    """All three exact tag dimensions required for retrieval."""

    profession: str
    cost: int
    mechanics: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "profession", _tag_value(self.profession, "profession"))
        object.__setattr__(self, "cost", _cost(self.cost))
        object.__setattr__(self, "mechanics", _mechanics(self.mechanics))

    @property
    def required_tags(self) -> frozenset[str]:
        return frozenset(
            (f"profession:{self.profession}", f"cost:{self.cost}", *(f"mechanic:{item}" for item in self.mechanics))
        )


def structured_tags(*, profession: str, cost: int, mechanics: Sequence[str]) -> tuple[str, ...]:
    """Build canonical tags for a :class:`FewShotExample`."""
    query = FewShotQuery(profession=profession, cost=cost, mechanics=tuple(mechanics))
    return tuple(sorted(query.required_tags))


def _validated_tags(example: FewShotExample) -> frozenset[str]:
    tags = frozenset(example.tags)
    recognized = {tag for tag in tags if tag.startswith(("profession:", "cost:", "mechanic:"))}
    if tags != recognized:
        raise ValueError("few-shot examples may contain only profession:, cost:, and mechanic: tags")

    professions = [tag.removeprefix("profession:") for tag in tags if tag.startswith("profession:")]
    costs = [tag.removeprefix("cost:") for tag in tags if tag.startswith("cost:")]
    mechanisms = [tag.removeprefix("mechanic:") for tag in tags if tag.startswith("mechanic:")]
    if len(professions) != 1 or len(costs) != 1 or not mechanisms:
        raise ValueError("few-shot examples require one profession, one cost, and at least one mechanism tag")
    _tag_value(professions[0], "profession")
    if not costs[0].isdigit():
        raise ValueError("cost tag must contain a non-negative integer")
    _cost(int(costs[0]))
    _mechanics(mechanisms)
    return tags


def _example_from_record(record: object) -> FewShotExample:
    if not isinstance(record, dict):
        raise TypeError("few-shot index entries must be objects")
    expected = {"example_id", "task", "prompt", "completion", "weight", "tags"}
    if set(record) != expected:
        raise ValueError("few-shot index entries must contain only FewShotExample fields")
    tags = record["tags"]
    if not isinstance(tags, list):
        raise TypeError("tags must be a JSON array")
    example = FewShotExample(
        example_id=record["example_id"],
        task=record["task"],
        prompt=record["prompt"],
        completion=record["completion"],
        weight=record["weight"],
        tags=tuple(tags),
    )
    _validated_tags(example)
    return example


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON constant is not allowed: {value}")


class FewShotIndex:
    """Immutable strict-match index with deterministic, bounded results."""

    def __init__(self, examples: Iterable[FewShotExample]) -> None:
        copied = tuple(examples)
        if any(not isinstance(example, FewShotExample) for example in copied):
            raise TypeError("examples must contain FewShotExample values")
        for example in copied:
            _validated_tags(example)
        example_ids = [example.example_id for example in copied]
        if len(example_ids) != len(set(example_ids)):
            raise ValueError("few-shot example_id values must be unique")
        self._examples = tuple(sorted(copied, key=lambda item: item.example_id))
        self._tags = {example.example_id: _validated_tags(example) for example in self._examples}

    @property
    def examples(self) -> tuple[FewShotExample, ...]:
        return self._examples

    def retrieve(self, query: FewShotQuery | None, *, limit: int = 2) -> tuple[FewShotExample, ...]:
        """Return at most two exact matches, ranked by weight then example ID."""
        if query is None:
            return ()
        if not isinstance(query, FewShotQuery):
            raise TypeError("query must be a FewShotQuery or None")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 2:
            raise ValueError("limit must be an integer between 1 and 2")
        matches = [
            example for example in self._examples
            if query.required_tags.issubset(self._tags[example.example_id])
        ]
        return tuple(sorted(matches, key=lambda item: (-float(item.weight), item.example_id))[:limit])

    @classmethod
    def from_json(cls, source: str | Path) -> "FewShotIndex":
        """Load the versioned, card-agnostic JSON index without fallback values."""
        path = Path(source)
        try:
            with path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle, parse_constant=_reject_json_constant)
        except json.JSONDecodeError as exc:
            raise ValueError("few-shot index is not valid JSON") from exc
        if not isinstance(payload, dict) or set(payload) != {"version", "examples"}:
            raise ValueError("few-shot JSON index must contain only version and examples")
        if isinstance(payload["version"], bool) or payload["version"] != _JSON_INDEX_VERSION:
            raise ValueError(f"unsupported few-shot JSON index version: {payload['version']!r}")
        if not isinstance(payload["examples"], list):
            raise TypeError("few-shot JSON index examples must be an array")
        return cls(_example_from_record(record) for record in payload["examples"])

    @classmethod
    def from_sqlite(cls, source: str | Path) -> "FewShotIndex":
        """Read a standalone index table without modifying the SQLite database.

        The required table is ``few_shot_examples(example_id, task, prompt,
        completion, weight, tags_json)``.  The database is opened read-only.
        """
        path = Path(source).resolve()
        if not path.is_file():
            raise FileNotFoundError(path)
        uri = f"file:{quote(path.as_posix(), safe='/:')}?mode=ro"
        try:
            connection = sqlite3.connect(uri, uri=True)
            try:
                rows = connection.execute(
                    f"SELECT example_id, task, prompt, completion, weight, tags_json FROM {_SQLITE_TABLE}"
                ).fetchall()
            finally:
                connection.close()
        except sqlite3.DatabaseError as exc:
            raise ValueError("few-shot SQLite index has no readable few_shot_examples table") from exc
        records: list[dict[str, Any]] = []
        for example_id, task, prompt, completion, weight, tags_json in rows:
            try:
                tags = json.loads(tags_json, parse_constant=_reject_json_constant)
            except (TypeError, json.JSONDecodeError) as exc:
                raise ValueError("few-shot SQLite index contains malformed tags_json") from exc
            records.append({
                "example_id": example_id,
                "task": task,
                "prompt": prompt,
                "completion": completion,
                "weight": weight,
                "tags": tags,
            })
        return cls(_example_from_record(record) for record in records)
