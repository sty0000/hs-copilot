from __future__ import annotations

from fastapi.testclient import TestClient

from app import main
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


def test_lifespan_copies_template_database_to_configured_data_directory(monkeypatch, tmp_path):
    template_db = tmp_path / "template.db"
    template_store = KnowledgeStore(template_db)
    try:
        template_store.seed_defaults()
        template_store.connection.execute("CREATE TABLE marker(value TEXT NOT NULL)")
        template_store.connection.execute("INSERT INTO marker(value) VALUES ('template')")
        template_store.connection.commit()
    finally:
        template_store.connection.close()

    target_db = tmp_path / "user-data" / "data" / "hs-copilot.db"
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(target_db.parent))
    monkeypatch.setattr(main, "TEMPLATE_DATABASE_PATH", template_db)

    with TestClient(main.app) as client:
        assert client.get("/api/health").status_code == 200
        assert target_db.exists()
        assert target_db.read_bytes() == template_db.read_bytes()

    assert main.store is None
