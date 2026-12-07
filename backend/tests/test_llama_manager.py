import asyncio
from pathlib import Path

import pytest

from app.llm.llama_manager import LlamaServerConfig, LlamaServerManager, PROJECT_ROOT, get_runtime_dir


def test_runtime_dir_uses_configured_data_directory_and_falls_back_to_project_root(monkeypatch, tmp_path: Path):
    data_dir = tmp_path / "user-data"
    monkeypatch.setenv("HS_COPILOT_DATA_DIR", str(data_dir))
    assert get_runtime_dir() == data_dir / "runtime"

    monkeypatch.delenv("HS_COPILOT_DATA_DIR")
    assert get_runtime_dir() == PROJECT_ROOT / "runtime"


def test_config_rejects_non_loopback_host(tmp_path: Path):
    config = LlamaServerConfig(tmp_path / "llama-server.exe", tmp_path / "model.gguf", host="0.0.0.0")
    with pytest.raises(ValueError, match="loopback"):
        config.validate()


def test_config_builds_expected_argv(tmp_path: Path):
    executable = tmp_path / "llama-server.exe"
    model = tmp_path / "model.gguf"
    executable.touch()
    model.touch()
    argv = LlamaServerConfig(executable, model).argv()
    assert argv[:3] == [str(executable), "--model", str(model)]
    assert "--host" in argv and "127.0.0.1" in argv
    assert "--reasoning" in argv and argv[argv.index("--reasoning") + 1] == "off"
    assert "-c" in argv and argv[argv.index("-c") + 1] == "4096"
    assert "--cache-type-k" in argv and "q8_0" in argv
    assert "--cache-type-v" in argv and "--jinja" in argv


def test_status_hides_paths(tmp_path: Path):
    manager = LlamaServerManager(LlamaServerConfig(tmp_path / "private.exe", tmp_path / "private.gguf"))
    status = manager.status()
    assert "executable" not in status
    assert "model_path" not in status
    assert status["model"] == "qwen-local"
