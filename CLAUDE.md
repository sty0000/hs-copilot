# CLAUDE.md

## 严格上下文纪律

1. 作用域边界：所有 Search/Glob/Read 严格限制在当前项目目录内，严禁向上搜索或读取项目外目录。
2. 大文件禁读：严禁对超过 50KB 的 `.json`/`.log`/`.csv` 文件使用 Read 工具；检查大文件结构必须通过短 Python 脚本只打印行数、键名和前 2 条摘要。
3. 联网方式：拉取 JSON/二进制文件一律使用 Python `httpx`/`urllib` 或 `curl`，严禁调用 Playwright 浏览器打开大体积 JSON。

## Project overview

`hs-copilot` is an offline-first, compliance-bounded Hearthstone assistant prototype. It combines a Python/FastAPI service with a React/Vite/Electron client. Real-client integration is intentionally read-only: log ingestion and optional local screenshot processing may provide state, while all automated play/self-play belongs to the offline simulator. Do not add memory reading, DLL/process injection, or real-client mouse/keyboard automation.

## 本阶段变更

本阶段已按用户批准范围接入真实日志配置与监听、导入 HearthstoneJSON 简中卡牌库，并可在用户显式触发时使用本地 `runtime/` 下经校验的 llama.cpp/GGUF；外部付费 API 和 GPU 训练栈不在范围内。

## Common commands

Run from the repository root. Python backend commands use the root `.venv`:

```powershell
.\.venv\Scripts\python.exe -m pytest backend\tests -q
$env:PYTHONPATH = "backend"
.\.venv\Scripts\python.exe -m compileall -q backend\app
.\.venv\Scripts\python.exe -c "from app.main import app; print(app.title)"
```

Frontend commands run from `frontend`:

```powershell
npm install
npm run build
```

## Architecture

- `backend/app/main.py` owns the FastAPI application and REST/WebSocket routes.
- `backend/app/game/engine.py` owns offline game state and replay-compatible event handling.
- `backend/app/logs/watcher.py` discovers Blizzard Hearthstone installation `Logs` directories, follows the newest `Hearthstone_YYYY_MM_DD_HH_MM_SS` directory, and emits lines from the five configured log files without client automation.
- `backend/app/knowledge/engine.py` wraps SQLite/FTS5 for cards and local knowledge. The sole runtime database path is `backend/data/hs-copilot.db`.
- `backend/data/cards_zhCN.json` is the downloaded source card archive; the SQLite database is generated locally and is ignored by Git.
- `backend/app/llm/llama_manager.py` starts only an explicitly requested loopback `llama-server`, and always stops its own child process during FastAPI shutdown.

## Safety boundaries

- Log ingestion is read-only; the explicitly approved setup script writes and backs up the user's `log.config` once.
- Never read process memory, inject DLLs, automate real-client mouse/keyboard input, download model weights, or call paid external LLM APIs.
- Preserve offline replay compatibility through `/api/log/event` and the existing `StreamingStateAdapter`.
