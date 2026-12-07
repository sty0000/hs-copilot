# hs-copilot v0.1.1 架构与交付说明

## 版本范围

- **v0.1.0**：离线优先的 Hearthstone 辅助原型，包含 FastAPI 服务、React/Vite/Electron 客户端、离线模拟器、SQLite/FTS5 知识库，以及只读日志与本地截图处理链路。
- **v0.1.1**：在 v0.1.0 基础上完成发布加固：依赖锁定、GitHub Actions CPU CI、运行时目录隔离、Electron 沙箱与日志轮转、打包资源排除和 API key 打包前检查。

## 架构总览

- **Electron 双窗口前端**：React + TypeScript + Vite + Framer Motion。Overlay 为透明置顶窗口，Dashboard 提供控制台；两个窗口均启用 Electron sandbox。
- **Python 后端**：FastAPI + Uvicorn + WebSocket，提供 REST 与事件流接口。
- **离线核心**：游戏状态与回放兼容事件处理、效果模拟、Beam Search 路线规划、概率与风险评估、竞技场评分、Deckstring、离线沙盒。
- **知识库**：SQLite/FTS5，保存卡牌、形态、覆写、笔记与端点配置。打包资源排除开发卡牌源文件、测试文件、开发依赖及 SQLite 辅助文件。
- **日志与视觉输入**：只读地跟随配置的 Hearthstone 日志，并可处理本地截图；不读取游戏进程内存、不注入、不执行客户端输入自动化。
- **本地 LLM**：默认使用 Mock。仅由用户显式请求时，后端可管理 loopback `llama-server`；运行时目录可由 `HS_COPILOT_DATA_DIR/runtime` 定位。

## 目录结构

```text
hs-copilot/
├─ .github/workflows/ci.yml       # Python 3.13 / Node 22 CPU CI
├─ backend/
│  ├─ app/
│  │  ├─ main.py                  # FastAPI 生命周期与路由
│  │  ├─ game/                    # 状态机、模拟器、规划、风险
│  │  ├─ knowledge/               # SQLite/FTS5、路径与卡牌导入
│  │  ├─ llm/                     # Router、DAG 与 llama-server 生命周期
│  │  ├─ logs/                    # 只读日志发现与跟随
│  │  ├─ arena/                   # 竞技场评分与视觉识别
│  │  ├─ deck/                    # Deckstring 与合法性检查
│  │  ├─ sandbox/                 # 离线对局
│  │  └─ training/                # 数据切分与 QLoRA dry-run
│  ├─ data/                       # 本地模板数据库与卡牌源（均不提交）
│  ├─ requirements.txt            # 运行时依赖
│  ├─ requirements-dev.txt        # pytest 开发依赖
│  └─ tests/                      # 后端单元与 API 测试
├─ frontend/
│  ├─ electron/                   # 主进程、preload、运行时路径
│  ├─ src/                        # React Overlay/Dashboard
│  ├─ tests/                      # 前端运行时路径测试
│  ├─ package.json
│  └─ package-lock.json
├─ scripts/
│  ├─ build-exe.ps1               # 便携包构建与敏感键检查
│  └─ prepare-embed-python.ps1
├─ pytest.ini
├─ LICENSE
└─ README.md
```

## CI 与本地验收

GitHub Actions 在纯 CPU 的 Ubuntu runner 上执行两个独立 job：

| Job | 运行环境 | 检查 |
|---|---|---|
| `backend` | Python 3.13 | `compileall`、运行时路径隔离测试、完整 `pytest` |
| `frontend` | Node 22 | `npm ci`、Vitest、生产构建 |

本地等价命令：

```powershell
$env:PYTHONPATH = "backend"
.\.venv\Scripts\python.exe -m compileall -q backend\app
.\.venv\Scripts\python.exe -m pytest backend\tests\test_runtime_paths.py -q
.\.venv\Scripts\python.exe -m pytest backend\tests -q

Push-Location frontend
npm ci
npm run test
npm run build
Pop-Location
```

## 发布边界

- 打包前，`scripts/build-exe.ps1` 会拒绝打包含有非空明文 `llm_endpoints.api_key` 的本地数据库。
- Electron 的 `electron.log` 与 `backend.log` 均按 5 MB 轮转至 `.log.1`。
- CI 和测试不会要求启动 llama-server、GPU 任务或真实 Hearthstone 客户端。
