# hs-copilot

合规的《炉石传说》桌面记牌器、决策辅助与本地小模型工作台原型。

## 合规边界

- 真实客户端只读取 `Power.log`、`Zone.log`、`LoadingScreen.log`、`Decks.log`、`Arena.log`。
- 不读取进程内存，不注入进程/DLL，不执行真实客户端鼠标或键盘自动化。
- Overlay 只提供透明步序指引；完整自动操作仅存在于离线无头沙盒。
- 模型二进制与 GGUF 仅在用户显式启动本地部署流程时下载；不会调用外部付费 API 或启动训练栈。

## 快速开始

已有 Windows x64 本地候选包时，先阅读[便携 ZIP 首启、升级与回退说明](docs/WINDOWS_CANDIDATE.md)。将整个包解压到新目录，运行根目录的 `HS Copilot.exe`。包内含桌面和后端运行时，首次使用无需安装以下开发依赖。

### 从源码运行

Windows x64 源码版建议使用 Python 3.13 与 Node.js 22。首次安装在仓库根目录打开 PowerShell，以下步骤可能联网下载依赖和 Electron 运行时。

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
npm.cmd --prefix frontend ci
node frontend/node_modules/electron/install.js
```

日常启动只需执行下列命令。脚本预检虚拟环境、构建工具与本地 Electron，构建前端后加载 `frontend/dist/index.html`。Electron 启动后端，监听 `http://127.0.0.1:8765`。此流程不需要 Vite 开发服务器或本地模型。

```powershell
.\start.ps1
```

启动失败时按缺失项补装依赖。已有独立 Electron 时可将 `ELECTRON_OVERRIDE_DIST_PATH` 指向对应版本的 `electron.exe` 所在目录。控制台提示服务断开时，检查 8765 端口是否被其他实例占用，查看应用日志目录的 `electron.log` 和 `backend.log`。卡表为空时，在控制台顶部的「本地卡库」中使用「导入本地卡表」，选择可信的单语言 HearthstoneJSON 数组。导入后立即重新匹配本局牌码，映射不全时不显示精确概率。

源码版默认将数据保存在 `backend/data`，应用日志保存在 `runtime/logs`。需要隔离环境时，启动前分别设置 `HS_COPILOT_DATA_DIR` 与 `HS_COPILOT_LOG_DIR`，使用本地可写的绝对目录。打包版始终使用 Electron 的用户目录 `userData` 下的 `data` 和 `logs`。这两个写入目录应与只读的游戏日志目录 `HS_LOGS_DIR` 分开。

开发测试另需安装测试依赖。

```powershell
$env:PYTHONPATH = "backend"
.\.venv\Scripts\python.exe -m pip install -r backend\requirements-dev.txt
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
$env:HS_LOGS_DIR = Join-Path ${env:ProgramFiles(x86)} 'Hearthstone\Logs'
```

服务启动后，每 0.5 秒自动增量读取日志。`POST /api/logs/poll` 与后台任务共用同一读取位置，手动轮询不会重复消费事件。

`GET /api/logs/status` 可查看日志发现结果。`/api/state` 和 WebSocket 快照中的 `log_status` 分别报告 Power.log 可读性、同步状态和最近有效事件所在批次的文件修改时间（Unix 秒）。观战、己方身份未确认、解析异常或连续 30 秒无有效对局事件时，悬浮窗暂停战术建议。服务连接状态单独显示。

## 逐牌剩余与抽牌概率

控制台的「粘贴套牌码」接受一个官方套牌码，或游戏内复制的套牌文本。点击「校验并预览」后，仅把牌码发给本机服务。支持标准和狂野的 30 或 40 张主牌，每种主牌限一至两张，备牌按所属主牌单列。缺卡或编号冲突时显示编号和原因。校验只检查结构，不判定职业、卡池、补丁或其他构筑规则。预览不保存套牌，不会改变自动识别的本局牌表或抽牌概率。

校验成功后，可自己命名并点击「保存版本」。当前应用资料的本地存储（localStorage）仅保留版本号、手填名称和完整牌码，最多 60 版。可保留多个同名版本，重复牌码会提示。切换已存版本会重新查询本机卡库，返回草稿可继续编辑原文。在列表里选中版本后可确认移除。清除应用资料会丢失这些记录，请另行保留重要牌码。

**自动识别有误时**，先开启纯记牌模式，等换牌结束且日志确认了己方视角和牌库。在「粘贴套牌码」中校验新牌码或选择已存版本，点击「本局手选」并确认。手选仅按这套主牌和已观察到的出入牌记录估算余牌。多套牌都可能与已见牌相符，手选期间暂停逐牌概率。主牌映射不唯一、记录不完整或看到与手选矛盾的新牌时，暂停显示估算。可重新手选或点击「恢复自动识别」并确认。结束、换局或退出纯记牌模式会清除手选，原始日志牌表和本机版本均不改变。

`GET /api/deck/remaining?draws=3` 按己方卡牌 ID 返回剩余张数、下一抽和未来 N 抽至少命中一张的概率。N 默认为 3，可设为 1 至 100。`/api/state` 的 `live_tracker.remaining_deck` 包含默认结果。手选期间这两个接口保留实测牌库数量，牌表为空，`exact=false`。悬浮窗单独读取本机参考牌表并核对服务与局面版本。

Decks.log 中的 Finding Game With Deck 记录提供本局套牌代码，收藏和编辑记录不参与选择。程序使用本地公开卡表将数字 ID 转换为卡牌 ID，缺失或冲突时停用逐牌概率。也支持完整的 JSON 活动牌组列表。

简化回放逐行提供 `CardID=...` 时，可在首行声明张数（如 `selectedDeckId=abc DeckSize=40`），或在末尾单独写一行 `EndDeck`。只接受 30 或 40 张，已声明的张数必须与实际一致。缺少这两种完成依据时，即使已收到 30 或 40 张，也只展示待核实的牌表，概率留空。

简化事件缺少 `entity_id` 时，出牌会优先匹配同一方的同名手牌，再尝试复用匿名手牌槽。对手隐藏牌的身份不参与匹配。己方若只能靠匿名槽推断来源，本局后续停用精确概率，下一局重新判断。

实例按区域变化计数，生成、回手和洗回分别处理。完整牌表与已知实例相符时，`exact=true` 表示按均匀、不放回抽样计算，不包含定向检索或已知牌序。牌表不完整、来源不明或计数冲突时，概率为 `null`。战术分析中的 `play_to_outs` 仅为启发式翻盘估计。

## 本地基础战绩

控制台里的基础战绩默认关闭，开关保存在本机。启用后，持续日志中能确认开局和结算的对局按局去重。服务重启时也会处理当前日志里的完整对局。关掉开关会停止保存，已有记录仍保留。重新开启后重放日志可能补入此前未保存的对局。

基础记录只保存不可逆的对局摘要标识和结果。胜率按胜场除以胜负场之和计算，平局、未知和观战只单独计数。没有明确胜负时不显示胜率。基础战绩在纯记牌模式下也能独立工作，不会发起推理或赛后复盘。

## 悬浮窗与纯记牌模式

在余牌或「双方公开出牌」中，将鼠标停在牌名上，或用 Tab 聚焦牌名，即可查看本机卡库的基础费用、攻血、耐久和效果文本。点击牌名或按回车可展开并滚动阅读长文本，按 Esc 收起。锁定穿透时先按 Alt+L 解锁。卡面按卡牌 ID 精确查找，未收录时会提示。数值不含本局减费、增益等临时变化。

悬浮窗按费用展示己方剩余牌表和抽牌概率，未知费用置后。双方公开出牌按卡牌汇总，对方手牌只给出停留回合和来源。回合计时从本机观察到新回合起算，场攻为随从面板攻击力之和，场攻和疲劳均按己方、对方排列。

日志同步后，悬浮窗会高亮刚从己方牌库抽到的牌约 4 秒。最后一张抽完或立即打出也会提示。开局视角尚未确认、首次本地操作选项之前以及重连首帧不回放抽取提示。自动牌表核实后，可勾选「显示耗尽牌」保留初始牌表里已无剩余副本的牌，标为 ×0。洗回后恢复计数，手选或失去同步时不判定耗尽。

核实余牌后，可切换未来 2 到 10 抽的命中概率，默认 3 抽。下抽始终单列。点击「均匀抽取」查看计算条件。概率表示从下一张起，均匀、不放回地抽取时至少抽中一张目标牌的机会，最多抽到牌库用完。检索、置顶、洗入等效果不在计算内。

奥秘区显示基础触发条件候选，不读取隐藏身份。只有单个槽位、己方回合、从手牌正常打出且没有嵌套触发等干扰时，才按结算排除必触发类型。保留其他可能，不能据此确定卡名。

在控制台或悬浮窗打开「纯记牌模式」，两个窗口都将停用战术建议、模型测试、推理与赛后复盘。开关在本次服务内跨局生效，服务重启后恢复常规模式。切换前已发出的请求可能仍会完成，旧建议不再显示。窗口连接中断时暂停分析，重新获取服务状态后恢复对应模式。可用 `GET /api/tracker/mode` 查询，或向同一路径 POST 布尔字段 `enabled` 切换。

桌面版用 `Alt+H` 显示或隐藏悬浮窗。默认在指针移入时允许交互，移出时穿透。悬浮窗可见时按 `Alt+L` 锁定穿透，再按一次解锁。锁定期间移入也不会拦截点击。`Alt+A` 仅在悬浮窗可见、日志有效、轮到己方且允许分析时启用。

纯记牌模式下，双方数量、回合时间、场攻和疲劳在滚动时保持可见。余牌超过 10 种时自动排成双栏，按费用从左栏顶部读到左栏底部，再读右栏。下方按每种牌剩余张数列出概率，例如「余 2」适用于所有还剩两张的牌，分别表示下一抽和未来三抽内至少抽中一张的概率。只适用于均匀、不放回的抽取。选择「明细」可逐张看概率，也能固定为「双栏」。布局偏好保存在本机。

## 战术建议有效期

每条路线的 `simulated_damage` 表示对方生命与护甲之和的实际模拟净减，溢出伤害不计入。按整条路线最弱的规则证据标记 `damage_basis`，完整规则为 `exact`，代理估计为 `estimate`，缺证为 `unknown`。下回合风险 `next_turn_risk` 是 0 到 1 的启发式分数，终局或缺证时为空。只有 Gate 1 复算成功并选中的整条路线才会有 `lethal_verified=true`。

旧接口的 `lethal_probability` 兼容字段仅在该项验真通过时取 1，其他情况取 0。0 代表未认证，仍可能存在斩杀。请使用上述字段区分模拟伤害与验真结果。风险分、求解器评分与牌库的精确抽牌概率分别计算。

动作按执行前的位置区分同名牌。普通分析的动作与门控、分模式分析的 `action_details` 可携带 `source_ref` 和 `target_ref`，包含可见实例编号、控制方、区域和从 1 开始的位置。日志位置不可靠时返回空位置，同区同名且无法区分时暂停相应动作。旧的离线动作只在来源与目标唯一或副本等价时按卡牌定义匹配。

局面快照携带 `state_revision` 和 `current_player`。只有日志新鲜、已确认己方行动且双方英雄存活时，悬浮窗才启用分析和快捷键。对手回合和行动方未知时仍继续记牌。路线在结束回合或对局结束后停止。

实时请求带回该版本和 `analysis_request_id`，服务端使用对应的局面副本。换局、局面变化、日志过期或更新的请求会作废旧分析。过期结果或缺版本的实时简表返回 HTTP 409，请重新获取快照。无版本的离线样例使用独立的卡牌对象，默认己方行动，不借用实时牌面，也不写入实时摘要。无法行动或没有可执行路线的离线请求返回 HTTP 422。

仅凭 ID 或推测文本无法认证斩杀。Gate 1 要求所选路线的动作、目标和顺序与求解器验真的解相同。Gate 3 的知识库选项默认关闭，启用后才从本地检索最多三条提示。提示受长度预算约束，不能替换候选或风险数值。

## 本地 llama.cpp

源码版可选的本地模型文件放在忽略的 `runtime/` 目录中。`runtime/llama-cpp/` 存放 `llama-server.exe`，`runtime/models/` 存放 GGUF。后端仅接受 loopback `127.0.0.1:8080` 的受管服务，且只会停止自身启动的进程。便携候选包不含模型或推理服务程序。

- `GET /api/llm/llama/status`：读取配置/运行状态。
- `POST /api/llm/llama/start`：启动受管 `llama-server` 并注册 `llama-local`。
- `POST /api/llm/llama/stop`：停止受管进程并切回 `local-mock`。

可用 `LLAMA_SERVER_EXE`、`LLAMA_MODEL_PATH`、`LLAMA_SERVER_PORT` 覆盖运行时相对路径。默认端点不会发送非标准 thinking 字段；只有服务明确支持时才透传该扩展。

## 当前实现范围

代码以可运行的离线核心为第一优先级，包含：增量日志状态机、SQLite/FTS5 知识库、轻量效果标签模拟器、多路线搜索、贝叶斯式读牌、反斩杀/赌斩杀、竞技场动态评分、Deckstring 适配、透明 asyncio DAG、OpenAI-Compatible Router、离线沙盒、训练数据切分和 Electron 双窗口 UI 骨架。

开发环境默认使用 `backend/data/hs-copilot.db`，可通过后端环境变量 `HS_COPILOT_DATA_DIR` 指定独立目录。打包版使用 Electron 用户目录下的 `data`，首次运行建立空卡库，升级沿用用户数据。控制台的「导入本地卡表」接受单语言 HearthstoneJSON 数组。请选用可信文件并填入对应补丁版本。同 ID 更新，未涉及的牌保留。没有可用卡表时只能记数量，无法给出逐张精确概率。

### 本地分发检查

使用已缓存的官方 Electron 压缩包构建离线 ZIP 时，参见[候选包构建步骤](docs/WINDOWS_CANDIDATE.md#离线构建)。下列 Electron Builder 命令适用于单独的 EXE 构建流程。

构建前需有 Git、项目 `.venv`、已安装的前端依赖与准备好的 Windows x64 CPython 3.13 嵌入式运行时。在仓库根目录运行 `.\scripts\build-exe.ps1 -StageOnly`，只构建界面并在新目录准备资源。检查输出目录中的 `files.txt` 清单。完整构建省略 `-StageOnly`，需要 Electron Builder 的本地工具与对应 Electron 资源，只生成本地文件。不要分发旧目录或开发数据。

## 目录

- `backend/app/main.py`：FastAPI 应用、API 路由及本地 llama-server 生命周期。
- `backend/app/game/`：局面、日志、模拟器、搜索、读牌和风险评估。
- `backend/app/knowledge/`：SQLite/FTS5 知识库与统一数据库路径。
- `backend/app/llm/`：OpenAI-Compatible Router、受管 `llama-server` 与原生 asyncio DAG。
- `backend/app/arena/`、`deck/`、`sandbox/`、`training/`：竞技场、组牌、沙盒和训练脚手架。
- `frontend/electron/`：Electron 主进程与 Overlay/Dashboard 窗口。
- `frontend/src/`：React UI。
- `scripts/`：离线种子与开发辅助脚本。
