from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class CardSnapshot:
    card_id: str
    name: str
    cost: int
    attack: int
    health: int
    card_type: str
    text: str
    mechanics: tuple[str, ...]

    @property
    def clean_text(self) -> str:
        return re.sub(r"[$&]|</?[ib]>", "", self.text).replace("\n", " ").strip()


class CardLibrary:
    def __init__(self, cards_path: Path) -> None:
        self.cards_path = cards_path
        rows: list[dict[str, Any]] = json.loads(cards_path.read_text(encoding="utf-8"))
        self._cards = {str(row["id"]): self._snapshot(row) for row in rows if row.get("id")}

    @staticmethod
    def _snapshot(row: dict[str, Any]) -> CardSnapshot:
        return CardSnapshot(
            card_id=str(row["id"]), name=str(row.get("name", "")), cost=int(row.get("cost") or 0),
            attack=int(row.get("attack") or 0), health=int(row.get("health") or 0),
            card_type=str(row.get("type", "")).upper(), text=str(row.get("text", "")),
            mechanics=tuple(str(value) for value in row.get("mechanics") or ()),
        )

    def get(self, card_id: str) -> CardSnapshot:
        try:
            return self._cards[card_id]
        except KeyError as exc:
            raise ValueError(f"unknown card_id: {card_id}") from exc

    def __contains__(self, card_id: str) -> bool:
        return card_id in self._cards


def default_cards_path() -> Path:
    return Path(__file__).resolve().parents[1] / "data" / "cards_zhCN.json"
