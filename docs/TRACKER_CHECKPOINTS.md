# 用同一份日志核对构筑记牌

[verify_tracker_checkpoints.py](../backend/scripts/verify_tracker_checkpoints.py) 面向有独立标注的本地回放。它通过 LiveLogs 和悬浮窗使用的状态快照核对计数、对方匿名手牌槽位、公开出牌顺序和结算通知。它只读指定的两个文件，在内存中运行纯记牌。无需启动游戏、桌面端、数据库、网络服务或模型。

## 运行

在项目根目录使用已安装后端依赖的环境。先用[合成用例](../backend/tests/test_tracker_checkpoints.py)检查预期，包括视角晚确认、两个早期出牌、观战和结算。下面的 PowerShell 命令只在当前会话设置模块路径。

```powershell
$env:PYTHONPATH = 'backend'
.\.venv\Scripts\python.exe -m pytest backend/tests/test_tracker_checkpoints.py -q
```

准备已获授权、停止写入的完整 Power.log 和对应的独立标注。保留观战标记、空行和前一局，不要剪掉开局前的内容。不要提交日志和私人标注。将两个文件放在同一个独立的本地目录，逐份配对运行。

核对工具只接受原生日志。首个开局之前和最后一项标注之后也会校验。混入简化回放行或 JSON 边界时不评分。空行、带时间戳的普通启动消息和重复任务流可以保留。工具会拒绝格式损坏的实体、标签变更与结束记录，但无法证明日志从未丢行。

实时记牌仍支持单独的简化回放。开始读取原生 GameState 后，简化指令不会改动本局或触发结算。观战退出或重置后等待下一次原生开局。区域或控制权标签残缺时按日志解析异常处理，下一局正常开局后恢复。

```powershell
$folder = Read-Host '输入本地回放目录'
.\.venv\Scripts\python.exe -B backend/scripts/verify_tracker_checkpoints.py --power (Join-Path $folder Power.log) --expected (Join-Path $folder expected.json)
```

## 怎样标注

以同时录下的公开界面、人工记录或独立的事件核对结果为准。不要用本工具或待测解析器的输出反填期望。以下是标注结构示例，行号和数值要换成对应场景的实际值。

```json
{
  "lines": 8900,
  "checkpoints": [
    {"line": 612, "phase": "perspective", "has_snapshot": false},
    {"line": 1010, "phase": "live", "turn": 2,
     "own_hand": 4, "own_deck": 26, "opponent_hand": 3, "opponent_deck": 26,
     "hand_order_known": true,
     "hand_slots": [
       {"turns": 1, "arrival": "opening", "source": "deck"},
       {"turns": 1, "arrival": 1, "source": "deck"},
       {"turns": 0, "arrival": null, "source": "generated"}
     ],
     "own_played_count": 0, "opponent_played_count": 1,
     "plays": [{"side": "opponent", "turn": 1}]},
    {"line": 8888, "phase": "finished"}
  ],
  "outcomes": ["win"]
}
```

- `lines` 是完整文件的物理行数。使用 UTF-8，允许 BOM 和 CRLF。最后一行必须换行。文件至少包含一条原生 GameState 创建对局记录。行数不能唯一标识文件，留存原始配对。
- `line` 从 1 开始，检查处理完该行后的状态。行号严格递增，至少有一个检查点在开局记录或之后。出牌按动作块结尾标注。每个检查点至少提供一项预期。无法独立确认的字段直接省略，不能用零填空。
- `phase` 可取 `waiting`（尚无可用对局）、`perspective`（已读到对局，等待确认己方）、`live`（同步）、`finished`（结束）。`has_snapshot` 单独核对数量快照是否可见。回合从 1 开始，数量可以为零。
- 对方手牌有数量快照时，可用 `hand_order_known` 核对是否已确认完整位置。仅在能独立确认每个槽位时填写 `hand_slots`，从左到右列出全部手牌。位置未知时省略这个列表。确认空手可写 `[]`，此时 `hand_order_known` 为 `false`。
- 各槽位只填三项。`turns` 是已观察的持有回合数，`source` 可取 `deck`（抽取）、`returned`（回手）、`generated`（生成）或 `unknown`（来源未知）。`arrival` 用 `"opening"` 表示换牌完成时在手，包括换入的牌。正常入手写对局回合正整数，双方每换边一次回合号加一。明确应显示未知时写 `null`，不要用持有时长推算入手时间。
- `plays` 按该局至此的可见出牌顺序，只标 `me` 或 `opponent` 和回合。同一方在同一回合打出的两张牌对调时，此项无法区分。不确定完整顺序时可只标总数。不要标注任何隐藏身份。
- `outcomes` 按整份文件的结算通知顺序填写，包括最后一个检查点之后的结算。没有结算填空数组。可用 `win`、`loss`、`tie`、`spectator` 或 `unknown`。只有明确应显示未知才写 `unknown`。确认有一次结算但没有胜负依据时该项写 `null`，仍核对次数，结果不计分。

## 怎样读报告

工具从文件首行开始，分别按检查点间隔整批投递和逐行投递。每到一个检查点，两次回放都要一致，包括未标注的上述公开字段。若位置未知，仍比对两次回放中每种匿名入手、时长与来源组合的张数，忽略次序。

整批结果与独立标注逐项比较，两个投递方式只记一次分。一次完整出牌顺序和一份完整槽位列表各算一项。位置未确认的非空手牌不能按序通过，已标注的槽位错位计为错误，缺少位置或已知入手证据计为缺报。出现批次差异时，单项匹配也不能判定该场景通过。

| 报告字段 | 含义 |
|---|---|
| `matched` | 整批回放吻合的标注项和已标注结算数 |
| `wrong` | 数值、归属、顺序或胜负不符，或有额外结算 |
| `missing` | 应有数字却无快照、只收到部分顺序、胜负未提供或结算不足 |
| `unverified_outcomes` | 未标注的结果数。结算总数不符时记所有预期结果，避免错位配对 |
| `batch_differences` | 两次投递的公开字段或完整结算序列不一致 |
| `issues` | 差异行号、字段和类别。结算序列在文件末尾检查，单局结算的 `index` 从 1 开始 |

退出码 0 表示本次标注项通过，1 表示发现差异或回放失败，2 表示参数或输入无效。解析失败时不计算部分分数。输出不含文件路径、牌名、账户或原文。比对范围不含牌库构成、卡面、数据库去重、界面延迟或胜率统计。日志保持新鲜，不能用此命令衡量停滞或断线处理。跨产品验收还需独立确认模式、版本、不重复的完局、套牌及同场景操作。
