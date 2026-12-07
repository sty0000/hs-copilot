import json
from pathlib import Path

from app.knowledge import DATABASE_PATH, KnowledgeStore, ensure_data_dir


def main() -> None:
    root = Path(__file__).resolve().parents[2]
    seed_path = root / "seed" / "offline.json"
    payload = json.loads(seed_path.read_text(encoding="utf-8"))
    ensure_data_dir()
    store = KnowledgeStore(DATABASE_PATH)
    store.seed_defaults()
    store.seed(payload["cards"], payload["archetypes"], payload["overrides"])
    print("offline seed loaded")


if __name__ == "__main__":
    main()
