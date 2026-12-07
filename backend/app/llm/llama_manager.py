from __future__ import annotations

import asyncio
import atexit
import os
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
DEFAULT_ALIAS = "qwen-local"


@dataclass(frozen=True, slots=True)
class LlamaServerConfig:
    executable: Path
    model: Path
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    alias: str = DEFAULT_ALIAS
    context_size: int = 4096
    parallel: int = 1
    gpu_layers: int = 99

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @classmethod
    def from_environment(cls) -> "LlamaServerConfig":
        executable = Path(os.environ.get("LLAMA_SERVER_EXE", "")) if os.environ.get("LLAMA_SERVER_EXE") else _default_executable()
        model = Path(os.environ.get("LLAMA_MODEL_PATH", "")) if os.environ.get("LLAMA_MODEL_PATH") else _default_model()
        host = os.environ.get("LLAMA_SERVER_HOST", DEFAULT_HOST)
        port = int(os.environ.get("LLAMA_SERVER_PORT", str(DEFAULT_PORT)))
        return cls(executable=executable, model=model, host=host, port=port)

    def validate(self) -> None:
        if self.host not in {"127.0.0.1", "localhost"}:
            raise ValueError("llama-server must bind to a loopback host")
        if not 1 <= self.port <= 65535:
            raise ValueError("llama-server port must be between 1 and 65535")
        if not self.executable.is_file():
            raise FileNotFoundError("llama-server executable is unavailable")
        if not self.model.is_file() or self.model.suffix.lower() != ".gguf":
            raise FileNotFoundError("GGUF model is unavailable")

    def argv(self) -> list[str]:
        self.validate()
        return [
            str(self.executable),
            "--model", str(self.model),
            "--host", self.host,
            "--port", str(self.port),
            "--alias", self.alias,
            "-ngl", str(self.gpu_layers),
            "-c", str(self.context_size),
            "-np", str(self.parallel),
            "-fa", "on",
            "--cache-type-k", "q8_0",
            "--cache-type-v", "q8_0",
            "--jinja",
            "--reasoning", "off",
        ]


def get_runtime_dir() -> Path:
    configured_data_dir = os.environ.get("HS_COPILOT_DATA_DIR")
    if configured_data_dir:
        return Path(configured_data_dir) / "runtime"
    return PROJECT_ROOT / "runtime"


def _default_executable() -> Path:
    runtime_dir = get_runtime_dir()
    cuda_135 = runtime_dir / "llama-cpp" / "b13004" / "llama-server.exe"
    if cuda_135.is_file():
        return cuda_135
    candidates = sorted((runtime_dir / "llama-cpp").glob("**/llama-server.exe"), reverse=True)
    return candidates[0] if candidates else runtime_dir / "llama-cpp" / "llama-server.exe"


def _default_model() -> Path:
    runtime_dir = get_runtime_dir()
    candidates = sorted((runtime_dir / "models").glob("*Q4_K_M*.gguf"))
    return candidates[0] if candidates else runtime_dir / "models" / "Qwen3.5-9B-Q4_K_M.gguf"


def _port_is_available(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


class LlamaServerManager:
    def __init__(self, config: LlamaServerConfig | None = None, health_timeout: float = 90.0) -> None:
        self.config = config or LlamaServerConfig.from_environment()
        self.health_timeout = health_timeout
        self._process: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._started_at: float | None = None
        self._last_error: str | None = None
        atexit.register(self._terminate_if_owned)

    def _terminate_if_owned(self) -> None:
        process = self._process
        if process is not None and process.returncode is None:
            process.terminate()
    @property
    def is_running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    def status(self) -> dict[str, Any]:
        return {
            "configured": self.config.executable.is_file() and self.config.model.is_file(),
            "running": self.is_running,
            "pid": self._process.pid if self.is_running and self._process else None,
            "base_url": self.config.base_url,
            "model": self.config.alias,
            "started_at": self._started_at,
            "last_error": self._last_error,
        }

    async def start(self) -> dict[str, Any]:
        async with self._lock:
            if self.is_running:
                return self.status()
            self.config.validate()
            if not _port_is_available(self.config.host, self.config.port):
                raise RuntimeError(f"llama-server port is unavailable: {self.config.port}")
            creationflags = 0
            if sys.platform == "win32":
                creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
            self._last_error = None
            self._process = await asyncio.create_subprocess_exec(
                *self.config.argv(),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=creationflags,
            )
            self._started_at = time.time()
            try:
                await self._wait_until_healthy()
            except Exception as exc:
                self._last_error = _safe_error(exc)
                await self._stop_owned_process()
                raise RuntimeError(f"llama-server did not become healthy: {self._last_error}") from exc
            return self.status()

    async def _wait_until_healthy(self) -> None:
        import httpx

        deadline = time.monotonic() + self.health_timeout
        async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
            while time.monotonic() < deadline:
                if self._process is None or self._process.returncode is not None:
                    raise RuntimeError("llama-server exited during startup")
                try:
                    response = await client.get(self.config.base_url + "/health")
                    if response.is_success:
                        return
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.5)
        raise TimeoutError("health endpoint timeout")

    async def stop(self) -> dict[str, Any]:
        async with self._lock:
            await self._stop_owned_process()
            return self.status()

    async def _stop_owned_process(self) -> None:
        process = self._process
        self._process = None
        self._started_at = None
        if process is None or process.returncode is not None:
            return
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=10)
        except TimeoutError:
            process.kill()
            await process.wait()


def _safe_error(error: Exception) -> str:
    return reformat_error(str(error))[:240]


def reformat_error(message: str) -> str:
    return " ".join(message.split()) or "unknown error"
