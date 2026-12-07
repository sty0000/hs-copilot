from __future__ import annotations

import json
from pathlib import Path

import httpx

URL = "https://api.hearthstonejson.com/v1/latest/zhCN/cards.json"


def main() -> None:
    root = Path(__file__).resolve().parents[2]
    temp = root / "claude_tmp" / "cards.json"
    target = root / "backend" / "data" / "cards_zhCN.json"
    source = temp if temp.exists() else target
    valid = False
    if source.exists():
        try:
            with source.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
            valid = isinstance(payload, list) and bool(payload)
            print(f"existing_source={source} valid={valid} records={len(payload) if valid else 0}")
        except (OSError, json.JSONDecodeError) as exc:
            print(f"existing_source_invalid={type(exc).__name__}")
    if not valid:
        target.parent.mkdir(parents=True, exist_ok=True)
        with httpx.stream("GET", URL, timeout=120, follow_redirects=True) as response:
            response.raise_for_status()
            with target.open("wb") as handle:
                for chunk in response.iter_bytes():
                    handle.write(chunk)
        with target.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, list) or not payload:
            raise ValueError("downloaded cards JSON is not a non-empty list")
        print(f"downloaded={target} records={len(payload)}")
    elif source != target:
        target.parent.mkdir(parents=True, exist_ok=True)
        with source.open("rb") as src, target.open("wb") as dst:
            while chunk := src.read(1024 * 1024):
                dst.write(chunk)
        print(f"copied_valid_source={target}")


if __name__ == "__main__":
    main()
