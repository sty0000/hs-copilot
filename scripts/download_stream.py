from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import httpx


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--destination", required=True, type=Path)
    parser.add_argument("--minimum-bytes", required=True, type=int)
    args = parser.parse_args()

    destination: Path = args.destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    received = 0
    headers = {"User-Agent": "hs-copilot-local-setup"}
    with httpx.stream("GET", args.url, follow_redirects=True, timeout=httpx.Timeout(60, connect=30), headers=headers) as response:
        response.raise_for_status()
        content_length = response.headers.get("content-length")
        expected = int(content_length) if content_length and content_length.isdigit() else None
        with destination.open("wb") as handle:
            for chunk in response.iter_bytes(chunk_size=1024 * 1024):
                handle.write(chunk)
                received += len(chunk)
                if received % (256 * 1024 * 1024) < len(chunk):
                    print(f"downloaded_bytes={received}", flush=True)
    if expected is not None and received != expected:
        raise RuntimeError(f"incomplete download: expected={expected} actual={received}")
    if received < args.minimum_bytes:
        raise RuntimeError(f"download too small: actual={received} minimum={args.minimum_bytes}")
    print(f"downloaded_bytes={received}")


if __name__ == "__main__":
    main()
