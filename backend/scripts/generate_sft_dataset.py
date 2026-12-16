"""Generate a local, engine-verified ChatML dataset. No network or model required."""
import argparse
import json
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.training.sft_generator import generate_dataset


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=1800)
    parser.add_argument("--seed", type=int, default=20261216)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        manifest = generate_dataset(args.count, args.seed, args.output_dir)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))
    print(json.dumps({k: v for k, v in manifest.items() if k != "held_out_17"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
