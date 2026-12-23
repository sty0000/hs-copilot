"""Never let an application lifespan in the test suite read live game logs or user data."""
import pytest


@pytest.fixture(scope="session", autouse=True)
def isolated_runtime(tmp_path_factory):
    from app import main

    root = tmp_path_factory.mktemp("isolated-runtime")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HS_LOGS_DIR", str(root / "Logs"))
        patch.delenv("HS_COPILOT_DATA_DIR", raising=False)
        patch.setattr(main, "DATABASE_PATH", root / "test.db")
        patch.setattr(main, "TEMPLATE_DATABASE_PATH", root / "template.db")
        yield
