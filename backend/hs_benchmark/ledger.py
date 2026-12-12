from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from .schema import CompletionLedger


class Ledger:
    def __init__(self, path: Path) -> None:
        self.path = path

    def append(self, entry: CompletionLedger) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(asdict(entry), ensure_ascii=False) + "\n")
