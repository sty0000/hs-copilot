from __future__ import annotations

import os
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = BACKEND_ROOT / "data"
TEMPLATE_DATABASE_PATH = DATA_DIR / "hs-copilot.db"


def get_database_path() -> Path:
    configured_data_dir = os.environ.get("HS_COPILOT_DATA_DIR")
    data_dir = Path(configured_data_dir) if configured_data_dir else DATA_DIR
    return data_dir / "hs-copilot.db"


# Retained for callers that import the legacy module constant. Runtime startup
# resolves the path through get_database_path() so packaged deployments can
# override it with HS_COPILOT_DATA_DIR.
DATABASE_PATH = get_database_path()


def ensure_data_dir(path: Path | None = None) -> Path:
    data_dir = path if path is not None else get_database_path().parent
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir
