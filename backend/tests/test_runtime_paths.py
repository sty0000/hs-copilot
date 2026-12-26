from __future__ import annotations

import builtins
import io
import sqlite3
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient

from app import main
from app.knowledge import paths
from app.knowledge.engine import KnowledgeStore
from app.knowledge.paths import get_database_path
from app.vision.pipeline import get_pipeline_resource_dir


def test_database_path_uses_data_dir_environment_override(monkeypatch, tmp_path):
    data_dir = tmp_path / "user data" / "data"
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(data_dir))

    assert get_database_path() == data_dir / "hs-copilot.db"


def test_pipeline_resources_prefer_configured_root_and_fall_back_to_project(monkeypatch, tmp_path):
    configured_root = tmp_path / "portable-root"
    packaged_pipelines = configured_root / "resources" / "pipelines"
    packaged_pipelines.mkdir(parents=True)
    monkeypatch.setenv("HS_COPILOT_ROOT", str(configured_root))

    assert get_pipeline_resource_dir() == packaged_pipelines

    packaged_pipelines.rmdir()
    project_resources = get_pipeline_resource_dir()
    assert project_resources.name == "pipelines"
    assert project_resources.parent.name == "resources"


def test_first_launch_ignores_development_database_and_wal(monkeypatch, tmp_path):
    template_db = tmp_path / "backend" / "data" / "hs-copilot.db"
    template_db.parent.mkdir(parents=True)
    target_db = tmp_path / "user-data" / "data" / "hs-copilot.db"
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(target_db.parent))
    monkeypatch.setattr(paths, "DATA_DIR", template_db.parent)
    monkeypatch.setattr(main, "DATABASE_PATH", template_db)

    def reject_development_access(open_file):
        def guarded(file, *args, **kwargs):
            if isinstance(file, (str, Path)):
                assert Path(file).parent != template_db.parent
            return open_file(file, *args, **kwargs)
        return guarded

    with closing(KnowledgeStore(template_db).connection) as source:
        source.execute("INSERT INTO matches(match_id, notes) VALUES ('private-game', 'private-note')")
        source.commit()
        source.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        source.execute("INSERT INTO notes_fts(title, body) VALUES ('private-wal', 'private-body')")
        source.commit()
        assert template_db.with_suffix(".db-wal").stat().st_size > 0
        monkeypatch.setattr(builtins, "open", reject_development_access(builtins.open))
        monkeypatch.setattr(io, "open", reject_development_access(io.open))
        monkeypatch.setattr(sqlite3, "connect", reject_development_access(sqlite3.connect))

        with TestClient(main.app) as client:
            assert client.get("/api/health").status_code == 200
            assert target_db.is_file()
            db = main.store.connection
            for table in ("matches", "notes_fts", "llm_endpoints", "cards"):
                assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    assert main.store is None


def test_restart_keeps_existing_user_records(monkeypatch, tmp_path):
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(tmp_path / "user-data"))
    with TestClient(main.app):
        db = main.store.connection
        db.execute("INSERT INTO matches(match_id, notes) VALUES ('owned', 'keep this note')")
        db.commit()
    with TestClient(main.app) as client:
        assert client.get("/api/health").status_code == 200
        row = main.store.connection.execute("SELECT notes FROM matches WHERE match_id='owned'").fetchone()
        assert row["notes"] == "keep this note"
    assert main.store is None
