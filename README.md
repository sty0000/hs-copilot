# hs-copilot

合规的《炉石传说》桌面记牌器、决策辅助与本地小模型工作台原型。

## 合规边界

- 真实客户端只读取 `Power.log`、`Zone.log`、`LoadingScreen.log`、`Decks.log`、`Arena.log`。
- 不读取进程内存，不注入进程/DLL，不执行真实客户端鼠标或键盘自动化。
- Overlay 只提供透明步序指引；完整自动操作仅存在于离线无头沙盒。
- 模型二进制与 GGUF 仅在用户显式启动本地部署流程时下载；不会调用外部付费 API 或启动训练栈。

## 快速开始

Windows PowerShell：

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\start.ps1
```

后端默认运行在 `http://127.0.0.1:8765`，前端 Vite 开发服务器运行在 `http://127.0.0.1:5173`。Electron 窗口会连接本地后端。

首次准备依赖（可选）：

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
npm --prefix frontend install
```

仅运行离线测试：

```powershell
$env:PYTHONPATH = "backend"
.\.venv\Scripts\python.exe -m pytest backend\tests -q
```

## 本地 Hearthstone 日志发现

日志发现只读取本机文件，不创建或修改游戏目录。优先级为：

1. `HS_LOGS_DIR`：设置后作为唯一覆盖目录；无效路径会报告未发现，不会回退扫描。
2. `HearthstoneLogWatcher(roots=...)` 显式目录。
3. Windows `HKLM` 两个 Hearthstone Uninstall 项的只读 `InstallLocation\Logs`。
4. 已有的 `LOCALAPPDATA`、`PROGRAMDATA`、`PROGRAMFILES` 启发式候选路径。

例如：

```powershell
$env:HS_LOGS_DIR = 'D:\ProgramFIles\Hearthstone\Logs'
```

服务启动后，每 0.5 秒自动增量读取日志。`POST /api/logs/poll` 与后台任务共用同一读取位置，手动轮询不会重复消费事件。

`GET /api/logs/status` 可查看日志发现结果。`/api/state` 和 WebSocket 快照中的 `log_status` 分别报告 Power.log 可读性、同步状态和最近有效事件所在批次的文件修改时间（Unix 秒）。观战、己方身份未确认、解析异常或连续 30 秒无有效对局事件时，悬浮窗暂停战术建议。服务连接状态单独显示。

## 本地 llama.cpp

已部署的运行时文件位于忽略的 `runtime/`：`runtime/llama-cpp/` 存放 `llama-server.exe`，`runtime/models/` 存放 GGUF。后端仅接受 loopback `127.0.0.1:8080` 的受管服务，且只会停止自身启动的进程。

- `GET /api/llm/llama/status`：读取配置/运行状态。
- `POST /api/llm/llama/start`：启动受管 `llama-server` 并注册 `llama-local`。
- `POST /api/llm/llama/stop`：停止受管进程并切回 `local-mock`。

可用 `LLAMA_SERVER_EXE`、`LLAMA_MODEL_PATH`、`LLAMA_SERVER_PORT` 覆盖运行时相对路径。默认端点不会发送非标准 thinking 字段；只有服务明确支持时才透传该扩展。

## 当前实现范围

代码以可运行的离线核心为第一优先级，包含：增量日志状态机、SQLite/FTS5 知识库、轻量效果标签模拟器、多路线搜索、贝叶斯式读牌、反斩杀/赌斩杀、竞技场动态评分、Deckstring 适配、透明 asyncio DAG、OpenAI-Compatible Router、离线沙盒、训练数据切分和 Electron 双窗口 UI 骨架。

SQLite 唯一运行时数据库为 `backend/data/hs-copilot.db`；该库已包含简中卡牌数据，应用启动时直接打开它。

## 目录

- `backend/app/main.py`：FastAPI 应用、API 路由及本地 llama-server 生命周期。
- `backend/app/game/`：局面、日志、模拟器、搜索、读牌和风险评估。
- `backend/app/knowledge/`：SQLite/FTS5 知识库与统一数据库路径。
- `backend/app/llm/`：OpenAI-Compatible Router、受管 `llama-server` 与原生 asyncio DAG。
- `backend/app/arena/`、`deck/`、`sandbox/`、`training/`：竞技场、组牌、沙盒和训练脚手架。
- `frontend/electron/`：Electron 主进程与 Overlay/Dashboard 窗口。
- `frontend/src/`：React UI。
- `scripts/`：离线种子与开发辅助脚本。
