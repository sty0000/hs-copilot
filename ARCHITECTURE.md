# hs-copilot 项目交付摘要

## 架构总览

- **Electron 双窗口前端**：React + TypeScript + Vite + Framer Motion；Overlay 透明置顶、Dashboard 控制台。
- **Python 后端**：FastAPI + Uvicorn + WebSocket；本地 SQLite/FTS5 知识库。
- **离线核心**：增量日志状态适配器、效果标签模拟器、Beam Search 多路线规划、读牌/概率、防斩杀/赌斩杀、竞技场评分、Deckstring 适配、离线沙盒。
- **LLM 层**：OpenAI-Compatible Router + 原生 `asyncio` DAG；默认 Mock，不主动联网。
- **训练层**：QLoRA 参数与按 `match_id/deck_id` 分组切分脚手架，默认 dry-run。

## 依赖与改造边界

| 层 | 依赖 | 当前状态 | 边界 |
|---|---|---|---|
| 日志解析 | `hslog`、`hearthstone` | 已列入 requirements；状态适配器可直接接收简化事件 | 不写游戏配置，不读内存 |
| Deckstring | `hearthstone.deckstrings` | 通过 `DeckCodec` 封装 | 不手写 varint |
| API | FastAPI/Uvicorn/WebSocket | 已实现 REST/WS 骨架 | 只监听本机 |
| 知识库 | SQLite/FTS5 | 已实现卡牌、形态、覆写、笔记表 | 种子数据非全量官方库 |
| LLM | `asyncio` DAG + OpenAI-Compatible HTTP | Mock 默认离线；配置端点后可调用 | 不自动配置付费 API |
| 本地推理 | `llama-server` | 预留 Router/配置边界 | 未下载二进制或 GGUF |
| 微调 | Unsloth/4-bit QLoRA | 仅配置与数据切分 dry-run | 未安装 CUDA/Unsloth |
| 外部同步 | HearthstoneJSON/HSGuru/论坛 | 未执行 | 待批准高风险项 |

## 目录结构

```text
hs-copilot/
├─ backend/
│  ├─ app/
│  │  ├─ main.py
│  │  ├─ game/        # 状态机、模拟器、规划、风险
│  │  ├─ knowledge/   # SQLite/FTS5 与种子加载
│  │  ├─ llm/         # Router 与 asyncio DAG
│  │  ├─ arena/       # 竞技场评分
│  │  ├─ deck/        # Deckstring 与合法性
│  │  ├─ sandbox/     # 离线对局
│  │  └─ training/    # 切分与 QLoRA dry-run
│  ├─ seed/offline.json
│  ├─ requirements.txt
│  └─ tests/
├─ frontend/
│  ├─ electron/       # 主进程、preload、双窗口
│  ├─ src/             # React Overlay/Dashboard
│  ├─ package.json
│  └─ vite.config.ts
├─ start.ps1
└─ README.md
```

## 风险分级

- **低风险、已完成**：离线状态机、CPU 规划、概率与风险评估、SQLite/FTS5 种子、DAG Mock、Deckstring 边界、离线沙盒、前端双窗口 UI、自动化测试。
- **中风险、跳过**：读取真实日志目录、Arena 局部截图感知、完整 hslog 多版本适配、llama-server 进程托管、端点联网调用。
- **高风险、跳过**：写入 Blizzard `log.config`、下载 CUDA llama.cpp、下载 Qwen GGUF/Hugging Face 权重、安装 GPU Unsloth/CUDA PyTorch、外部数据同步、付费 LLM API、长时间 GPU 微调。

## 离线验收

- 后端：`7 passed`。
- 前端：`npm run build` 成功。
- 前端 Vitest：当前没有 UI 测试文件，因此 `npm run test` 按 Vitest 约定以 “No test files found” 退出；不是构建失败。
