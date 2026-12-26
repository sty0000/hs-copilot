# 构筑策略离线对照

从仓库根目录运行，使用随仓库提供的固定残局、卡牌夹具和 CPU 沙盒。无需游戏、网络、数据库或模型进程。输出目录需已存在，JSON 文件名须各不相同且尚未使用。

```powershell
$env:PYTHONPATH = "backend"
.\.venv\Scripts\python.exe -m hs_benchmark.ablation --output scores.json --prompts prompts.json --mirror-pairs 8 --seed 5
```

## 单独检查候选召回

```powershell
$env:PYTHONPATH = "backend"
.\.venv\Scripts\python.exe -m hs_benchmark.ablation --recall --output recall.json
```

`--recall` 单独使用，不接收提示导出、回答或镜像对战。输出 `planner-recall-v1`，连续测量三批，每批按 K 为 1、3、5 重新规划。每个 K 分开报告 17 道原题和全部 15 道有手牌的首牌降级题（`all_partial`）。`fixed_partial` 按 `FIXED_PROBES` 复用其中固定 11 题的同一次结果。每组的 `gate3_case_ids` 列出实际进入无回答桩的题号，单独统计两臂提示满足配对条件的题。批次重复不增加独立题数。

- 每题的 `trace` 记录 DFS 和候选筛选计数。按返回顺序在完整原题上独立复演所有路线，`wins` 记录我方存活且对手阵亡的结果。复演命中不赋予降级路线斩杀认证。
- `reachable_rate` 和 `top1_rate` 只在可斩杀题中统计至少一条命中和规划器首条命中的比例。含陷阱题的全组另计 `any_correct`、`top1_correct`、`gate_correct`，分别表示有匹配标注的候选、首条匹配、门控最终选择匹配的题数。分母为空时比例为 null。
- `gate3_attempts` 按实际调用无回复桩的题数统计。K 为 1 时仅给门控一条候选。逐题保留实际门控结果和回退原因。顶层 `partial_hand_probe` 另跑一次旧协议的 K 为 3 的对照，`eligible` 只统计可导出成对提示的题目。无真实回答时配对收益为 null。
- `latency_ms` 以各组逐题耗时的最近秩报告 p50 和 p95。搜索、风险计算分别计时，总耗时从开始规划到门控返回，含构造公开场面和离线桩，不含独立评分。`search_timeouts` 统计规划超时。离线无局面更新，过期响应数 `stale_responses` 为 null。

## 如何解读

- `puzzles` 用 classic v1 和 v2 的 17 道固定题。规则策略用内置节奏启发式逐步出招，上限 64 步。Beam 取 `plan_routes` 首选，包含优先搜斩杀的 DFS，默认宽度 8、深度 3、时间预算约 220 ms。CVaR 使用同一批至多 3 条候选，保留 Gate 1 完整匹配的斩杀，否则按默认风险情景的 `j_risk` 排序。逐步独立复演全部原始候选，遇到空候选、非法动作、结束回合或终局后继续行动时直接报错。不接入实战牌表或对手后验。
- 用原局面逐步校验合法动作并结算，按我方存活且敌方生命耗尽判定所选路线是否斩杀，对照题目标注。14 道可斩杀题考查命中，3 道陷阱题只检查未误报，不能证明搜索穷尽。非法路线报错。所有策略共享同一结算引擎，题目给定的抽牌顺序只适用于固定残局。配对差为新增正确数减退步数再除以同一批题数。
- `mirror` 默认不运行。指定正数 N 后，每个策略分别对打同一节奏基线，使用四套同牌组对局，每套 N 个种子互换先手，每策略共 8N 局，最多 30 回合。每步重新决策，双方起手与洗牌次序相同，策略不直接接收牌库列表，合成卡牌标识中仍含种子。按牌组、种子、座次配对，`win_rate` 只计胜，`score_rate` 按胜 1、平 0.5、负 0。差值均为后者减前者。比较时固定 N 和 seed，搜索时限可能带来波动。小型沙盒成绩不能外推天梯胜率。

## 分开测量模型重排和卡面文本

每道题只会出现在 `partial_hand_probe.excluded` 或 `attempts` 之一。前者按题记录首个排除原因，包括没有手牌可降级、候选不足两条、提示超限、未进入 Gate 3、两臂提示相同或公开场面不一致。超预算时先舍弃可选卡面，保留公开场面。若仍超限则记为 `prompt_too_long`，不调用模型。两臂因舍弃卡面而完全相同时记为 `identical_prompts`。

入选后的回答复用在线门控。完成原因为 `length` 时记为 `truncated`，其余非 `stop`（含 null）记为 `unfinished`。超过 4096 字符的回答记为 `response_too_long`，含重复键的回答记为 `invalid_schema`。回退选项不参与模型计分。

`partial_hand_probe` 是单独的受控实验。将第一张手牌的覆盖标记降为 partial_proxy，保留固定题本身的规则效果。只收集至少两条可选路线、两侧都进入 Gate 3、包含同一份实战公开局面摘要 且提示词确有差异的题。每对共用同一局面、候选与风险分，plain 省略卡面，text 附上该牌的公开卡面。输出 prompts 仅含 case_id、arm、prompt。评分回到未降级的原题。baseline_correct 是该组 CVaR 答对数，candidate_ceiling 是候选中至少有一条能答对的题数，choice_matters 是候选有对有错的题数。

需要评估已有的本地回答时，追加 `--replies replies.json` 并使用新的输出文件名。输入为含非空 `model` 与 `responses` 数组的 JSON 对象。每个元素保留导出的三个字段，并增加 `status_code`（HTTP 整数状态）、`finish_reason`（字符串或 null）和 `text`（本地路由移除思考段后的回答字符串，可为空）。只有 2xx、完成原因 stop 且通过 Gate 3 校验的回答才参与计分。请用同一模型和推理参数成对保留原始回答。工具不运行模型，无法验证记录来源，不能把测试样例视作推理证据。

按题目和 arm 匹配，拒绝重复、缺一侧、提示不符或本批次外的记录。缺失整对或响应无效时在 attempts 记录状态，不计入配对收益。只比较两侧解析都有效的交集，依次报告 CVaR 到 plain、plain 到 text、CVaR 到 text 的正确率差。请同时核对入选数量和失败原因，避免把有效子集外推到全量。没有有效配对时差值为 null。若基线已达候选上限，须先改进候选召回或补充能区分策略的独立题目，不能据此声称扩大模型有效。
