# 炉石传说已知 Bug 与记牌器边界缺陷库（Tracker Known Bugs & Quirks）

本文件长期维护影响构筑天梯记牌器准确性的**炉石游戏底层机制特例、官方已知 Bug（Known Issues / Hotfixes）、开源记牌器踩坑记录（HDT / Firestone）以及中文炉石科技测试组的实测结论**，并与本仓库回归测试直接联动。

## 资料来源与持续维护约定

- **暴雪官方**：版本机制公告、补丁说明及官方论坛 *Highlights & Known Issues / Hotfixes* 蓝贴（Patch 31.x–37.x 系列）。
- **开源记牌器社区**：`HearthSim/Hearthstone-Deck-Tracker` Issue/PR、`Zero-to-Heroes/firestone`、`HearthSim/hs-bugs`。
- **中文机制与 Bug 测试源**：B 站 UP 主 **萌萌兽w**（UID `17712476`，炉石科技测试组成员，个人空间 `https://space.bilibili.com/17712476`），主要持续维护以下专栏与系列：
  - **版本 BUG 总集专栏**：
    - 《黑暗帝国的统治》版本中的 bug（37.0–37.2）：`https://www.bilibili.com/read/cv53424785`
    - 《逃离紫罗兰监狱》版本中的 bug（36.0–36.6）：`https://www.bilibili.com/read/cv51258088`
    - 《大地的裂变》版本中的 bug（35.0–36.0）：`https://www.bilibili.com/read/cv46683321`
    - 《穿越时间流》版本中的 bug（34.0–34.6）：`https://www.bilibili.com/read/cv43563520`
    - 《安戈洛龟途》版本中的 bug（33.0–34.0）：`https://www.bilibili.com/opus/1090891104477249560`
  - **核心机制专题科普与《炉石科技》**：预备（`BV12A7p6nEyv`）、兆示（`BV12HNVzVEBh`）、回溯（`BV1ZUs8ztEwU`）、死亡结算（`BV12uUPBkE13`）、延系（`BV1m5tJzQE21`）、灌注（`BV1PnoiYsEMr`）、裂变（`BV1H9kSBUEUQ` / `BV1oVsnzhEuW`）、阿扎莉娜（`BV1ARN26DEtF` / `BV14hMs6qEDR`）、亚煞极描述差异（`BV17ikHzjEuz`）、牌库隐式打乱（`BV143UwzWEua` / `BV18N4y137Ry`）、星舰亡语顺序（`BV1Txi2YuEEQ`）。
- **维护原则**：每录入一条会影响记牌器状态的条目，均须标明**触发条件、对 `Power.log` / 记牌器的实际破坏、当前应对状态及对应回归测试**；绝不靠读取内存或隐藏私有标签绕过游戏 Bug。

---

## 一、已确认且直接影响记牌器的 Bug / 机制特例

| ID | 类别 / 版本 | 卡牌或机制 | 来源 | 对 `Power.log` 与记牌器的影响 | `hs-copilot` 应对状态与回归测试 |
|---|---|---|---|---|---|
| **KB-001** | 套牌码容量<br>（紫罗兰监狱） | `JAIL_430` 裂魂者阿扎莉娜（20 张主牌 + 开局复制敌方 20 张） | 官方规则 + HDT `#4748` + 萌萌兽w `cv51258088` / `BV1ARN26DEtF` / `BV14hMs6qEDR` + 本地套牌码实测 | 套牌码实际主牌数为 **20 张**，旧校验只认 `{30, 40}` 会直接拒收；开局复制入库的 20 张敌方牌在抽到前无 `CardID`，若不分离未知衍生行会打废余牌精度；36.0.0 曾出现开局不播复制特效的显示 bug | ✅ **已适配**：`preview.py` / `parsers.py` 支持含 `JAIL_430` 的 20 张主牌码；`instances.py` 将隐藏衍生入库单列 `unknown_additions` 并保留己方 20 张精确余牌与 40 张分母抽牌概率（`test_kb001_azalina_20_card_deckstring_and_hidden_enemy_copies`） |
| **KB-002** | 备牌开局扩库<br>（紫罗兰监狱） | `JAIL_397` 指挥官碧阿崔克丝（30 主牌 + 1 备牌，开局塞 10 张复制变 40 张） | 官方规则 + 本地真实套牌码实测 | 套牌码把选中的 2 费随从编码为 1 张归属 `JAIL_397` 的备牌，但实局开局牌库为 **40 张**；且后续纯 `Power.log` 轮询若直接传未展开的 30 张列表会覆盖回退 | ✅ **已适配**：`live.py` 抽取 `_sync_active_deck()`，在 `refresh_deck()` 与后续 `Power.log` 轮询均统一按 `expand_effective_deck()` 展开备牌 ×10（`test_kb002_commander_beatrix_sideboard_expands_10_copies`） |
| **KB-003** | 回溯重演<br>（穿越时间流） | `REWIND` 回溯全系 26 张（如 `传送门卫士`、`修补时间线`、`钟表先生克劳沃斯`） | 官方规则 + HDT `#4714` / `#4670` + 萌萌兽w `cv43563520` / `cv51258088` / `BV1ZUs8ztEwU` | 回溯触发 `BlockType.GAME_RESET` 状态回滚并重演：若不快照回滚会双倍计数；若在 `GAME_RESET` 块开始就恢复，块内回退的 `PLAY->HAND`/`HAND->DECK` 会污染回手/洗牌记录；回溯敌方牌在 `PLAY` 起始时尚未揭示 `REWIND=1`；隐藏己方已抽原牌回库（`HIDE_ENTITY`）若处理不当会炸掉 `exact`；游戏本体另存在回溯后实体 ID 重置、探底平局、跳过回合等已知 bug | ✅ **已防御**：对所有根 `PLAY` 块预存快照并在确认 `T.REWIND` 后保留（覆盖己方与对手）；`GAME_RESET` 期间抑制回手/洗牌/抽牌副作用并在 `BLOCK_END` 原子恢复且清空快照（选择保留时不误回滚）；`instances.py` 允许未变形原牌隐藏回库保持 `exact=True`（`test_kb003_rewind_game_reset_prevents_double_counting`） |
| **KB-004** | 洗入未知衍生<br>（大地的裂变 / 紫罗兰监狱 / 穿越时间流） | `CATA_190h` 灭世者死亡之翼（洗 5 张随机传说龙）、`JAIL_384` 破链灾星霍格、`CATA_136` 艾萨拉的胜利、`TIME_025~027` 时空撕裂等 | B 站 `BV19US5zzEAz` 实机逐帧验证 + 本地实测 | 己方牌库出现隐藏 `CardID` 的新生成实体时，旧版 `CardInstances.remaining()` 一刀切置 `reliable=False`，导致整副牌退化为 `?` 且抽牌概率全清零；己方 `FullEntity` 洗入漏记牌名；前端仅剩未知衍生牌时不应误标“牌库已空” | ✅ **已修复**：新增 `remaining_detailed()` 分离纯新增隐藏衍生实体为 `unknown_additions`（按公开创建者分组，如 `由"灭世者死亡之翼"创建 ×5`），保留原牌表精确余量与正确总分母抽牌概率；`shuffle_history` 支持己方 `FullEntity` 公开牌名；前端区分“仅余未知衍生牌”并将分母说明纳入未知衍生数（`test_kb004_deathwing_unknown_generated_shuffle_preserves_exact_deck_and_odds`） |
| **KB-005** | 预备与可交易区分<br>（紫罗兰监狱） | `PREPARE` 预备全系 20 张（`大头目梵妮莎`、`机灵的即兴舞者` 等）与 `TRADEABLE` 可交易 | 官方规则 + 萌萌兽w `cv46683321` / `BV12A7p6nEyv`（《全网最细的预备机制科普》） | 预备与可交易、锻造共用 `BlockType.DECK_ACTION`；预备将手牌拖入牌库再立即回手且**不算打出/洗牌/新抽牌**，若笼统拦截全部 `DECK_ACTION` 会破坏可交易洗牌与补抽；预备去程 `HAND->DECK` 若未提前保存原入手回合会清空手牌龄；另实测变色龙/神秘变形者变形已预备牌后可二次预备 | ✅ **已防御**：`_in_prepare_action()` 精准绑定 `block.entity` 与预备专属标签并排除 `TRADEABLE`/`FORGE`；通过 `_prepare_saved_hand` 跨去返两段完整保留入手回合/来源并阻止重复 `recent_draws`/`own_drawn_cards`，同时完整保留可交易洗牌、顶底清空与补抽记录（`test_kb005_kb006_kb007_kb009_prepare_disguised_shatter_and_aya_coins`、`test_prepare_vs_tradeable_and_hand_metadata_preservation`） |
| **KB-006** | 伪装跨阵营打出<br>（紫罗兰监狱） | `DISGUISED` 伪装 5 随从（`伪装的医生`、`伪装的特工`、`伪装的侦探`、`伪装的看守`、`伪装的行刑者`） | 官方规则 + HDT `#4748` | 可直接打到对手战场导致落地 `CONTROLLER` 变为对方，但官方规则**仍归属施放者打出**；对手打出伪装随从时 `CONTROLLER` 变更可能早于或内嵌于 `SHOW_ENTITY` 的 `DISGUISED=1` | ✅ **已防御**：`_hand_play` 追踪 `controller_flipped` 并在确认 `DISGUISED`/`IS_USING_DISGUISED_OPTION` 后按起手出牌方归属双方伪装出牌，同时拒绝无伪装标签的非法 `SHOW_ENTITY` 控制权变更（`test_kb005_kb006_kb007_kb009_prepare_disguised_shatter_and_aya_coins`、`test_opponent_disguised_cross_side_play`） |
| **KB-007** | 裂变两端拆分<br>（大地的裂变） | `SHATTER` 裂变全系（`荒林怪圈` 等）+ `CATA_EVENT_110` 破碎的巨龙之魂 | 官方规则 + HDT `#4709` / `#4722` + 萌萌兽w `BV1H9kSBUEUQ` / `BV1oVsnzhEuW` | 抽到手时拆成左右两片（`SHATTERED`），清空中间牌后自动重拼并移除裂变；满手抽取时右片会直接蒸发；`破碎的巨龙之魂` 在开局牌库内直接碎成 6 份精华 | 🟡 **部分防御**：手牌拆分/重拼保留 `original_id` 不炸原牌表、对手手牌标 `裂变` 标签；牌库内直接变形（如 `破碎的巨龙之魂`）仍保守退回非精确以防猜牌，待真实日志校验后可进一步细化 |
| **KB-008** | 标准空奥秘池与跨职业衍生 | 标准圣骑士 / 潜行者无本职业标准奥秘；`JAIL_321` 机灵的即兴舞者、`TOY_520` 秘迹观测者、`WON_040` 时光之末迪斯科 | 本地 `hs-copilot.db` 全库扫描实测 + 萌萌兽w `BV1Ymf8YbEku`（奥秘触发顺序） | 当标准圣骑/贼挂出衍生奥秘时，旧版 `secrets.py` 因本职业标准池为空误回退 `class_all`，错误列出狂野奥秘；固定施放法师奥秘的 `JAIL_321` 未映射目标职业 | ✅ **已修复**：当目录存在标准奥秘池且对手职业标准池为空时返回 `unknown_pool`；新增 `FIXED_CLASS_SECRET_CREATORS`（`JAIL_321`/`WW_432`→法师、`DAL_141`→圣骑）并扩充 `OFF_CLASS_SECRET_CREATORS`（`test_kb008_standard_empty_secret_pool_does_not_leak_wild_and_fixed_creators`） |
| **KB-009** | 艾雅升级幸运币 | `JAIL_504` 艾雅，玉莲帮主（`JAIL_504t/t2/t3` 玉莲/污手/暗金幸运币） | 官方规则 + 本地 DB 扫描 | 卡牌 ID 不匹配 `_COIN_CARD_RE`（不以 `_COIN` 结尾），可能导致开局/生成幸运币被误判为套牌原牌 | ✅ **已修复**：`is_coin_card_id` 显式纳入 `JAIL_504T` / `JAIL_504T2` / `JAIL_504T3` |

---

## 二、暴雪官方已知游戏本体 Bug 与社区高频异常（持续观察池）

以下条目属于**炉石客户端/服务端自身行为异常或社区实测边界**，记牌器不能替游戏修规则，但需要保持防御性解析，防止异常日志导致计数偏差、隐私泄漏或卡死：

| ID | 领域 / 版本 | 现象与来源 | 对记牌器的潜在影响 | 防御策略 |
|---|---|---|---|---|
| **KB-101** | 拼装（黑暗帝国） | **官方 Hotfix 37.0.1 + 萌萌兽w `cv53424785`**：拼装随从被沉默偶发嘲讽残留；拼装获得的可交易可在 0 费交易；`原始熊猫人` 拼装黑暗之赐可自触发；神话皮肤 `亚煞极` 配合 `要塞指挥官` 次数异常 | `Power.log` 可能出现异常标签残留或非预期英雄技能切换 | 记牌器只以日志最新公开标签为准（`ASSEMBLED_MINION`、`HERO_POWER` 实态），不假设技能归属恒定 |
| **KB-102** | 兆示与黑暗之赐（大地的裂变 / 翡翠梦境） | **官方论坛 Known Issues + 萌萌兽w `cv46683321` / `BV12HNVzVEBh` / `BV1U8Mm6iEPM`**：套牌带兆示时 `面具变装大师` 可发现迦拉克隆；`源生之石` 召唤的其他选项不保留黑暗之赐；部分补丁中 `Nespirah` 发现池漏 `Azshara` | 若靠推测卡池易出错；且兆示次数可能挂在手牌实体 `HERALD_COLOSSAL_AMOUNT` 上 | 只追踪公开已发生的 `HERALD` / `DARK_GIFT` 计数；`sync_revision()` 同时监听玩家实体、场上及己方手牌的 `HERALD_COLOSSAL_AMOUNT` |
| **KB-103** | 古神多技能与额外回合（黑暗帝国） | **萌萌兽w `cv53424785` / `BV1V92nzSEZU` / `BV1ouCszsEUe`**：`古神主谋尤格-萨隆` 额外回合接管与 4 技能触发复杂，偶发直接跳过回合；`克苏恩的凝视` 伤害归属法术而非古神本体；复制 `亚煞极` 免疫丢失 | 额外回合会产生**连续同一玩家**的 `CURRENT_PLAYER=1` 与 `TURN` 递增，若延系轮换只看玩家变更会漏轮换；古神放完技能前不可普通攻击 | 延系（Kindred）窗口按 `(numbered_turn, active_side)` 联合键轮换，正确覆盖额外回合；场攻依赖 `CANT_ATTACK`/`EXHAUSTED`；独立展示古神剩余技能（4 技）与泰坦剩余技能（3 技） |
| **KB-104** | 光环与灌注冲突（翡翠梦境 / 大地的裂变） | **官方论坛 Known Issues + HDT `#4645` / `#4716` + 萌萌兽w `cv46683321` / `BV1PnoiYsEMr` / `BV1Ugg76REhy`**：变身 `灭世者死亡之翼` 后使用灌注会切为 DK 灌注技能模板；多职业英雄灌注会在职业间轮换；部分皮肤（如红龙德）隐藏官方灌注计数 UI；`格尔宾的胜利`/`纸板魔像` 强化光环复制后不继承 | 客户端 UI 可能隐藏灌注数字或切换技能，若只靠固定牌名匹配容易漏掉光环或灌注等级 | 统一基于 `Zone.SECRET` 的公开 `SHOW_ENTITY`（`PALADIN_AURA`/`OBJECTIVE_AURA`/`OBJECTIVE_COUNTDOWN`/`RITUAL`）与 `T.IMBUE`/`T.IMBUE_SUB_COUNTER` 通用标签读取，不依赖特定英雄皮肤 |
| **KB-105** | 星舰发射台与重发射（深暗领域 · 狂野） | **官方补丁 31.x + HDT `#4766` + 萌萌兽w `BV1Txi2YuEEQ`**：首个星舰组件死亡后，服务端立即在 `PLAY` 创建带 `STARSHIP=1`（3555）且 `LAUNCHPAD=1`（3563）的**未发射发射台**；真正发射时仅发 `TAG_CHANGE LAUNCHPAD 1->0`；吉姆·雷诺（`SC_400`）重发射带 `IS_RELAUNCHED_STARSHIP=1`（4030） | 若在 `STARSHIP=1` 出现瞬间清空组件池，会立刻清掉第 1 块组件并导致后续发射不清空；重发射也会误清正在组装的新星舰池 | 仅在 `LAUNCHPAD` 由 `1→0`（且非 `IS_RELAUNCHED_STARSHIP`）或无 `LAUNCHPAD` 标记的独立 `STARSHIP` 实体完整解析后清空组件池（`test_starship_launchpad_and_relaunch_lifecycle`） |
| **KB-106** | 古神进度描述差异与沉默异常（黑暗帝国） | **萌萌兽w `cv53424785` / `BV17ikHzjEuz`**：`亚煞极，泰坦杀神` 中文写“消耗法力值”，底层实为 Spend（**消耗生命值打出随从同样计入进度**）；`恩佐斯，梦境之末` 会因亡语随从被沉默而异常增加费用 | 仅看蓝耗变化会漏算卖血出的随从；亡语随从被沉默后减费计数可能与游戏内实际费用偏差 1 点 | 亚煞极计数按随从打出 `COST` 累加（自然兼容生命值支付）；恩佐斯按公开亡语随从入场去重计数，并在文档标明沉默偏差属服务端已知 Bug |
| **KB-107** | 服务端未洗牌隐式打乱牌库（全模式历史老 Bug） | **萌萌兽w `BV143UwzWEua` / `BV1KdmXzaEzD` / `BV18N4y137Ry`**：部分非显式洗牌效果仍会触发服务端牌库重排；`异教地图` 偶发错位检索 | 记牌器无法从公开日志观测到服务端“未发洗入事件的隐式重排” | `deck_order` 顶/底标注严格只在已知顶底放置器生效时显示，任何显式洗入/抽空立即清空，且按真实抽牌/爆牌/检索逐张消去，不伪造未公开牌序 |
| **KB-108** | 休眠复制永不苏醒 & 泰坦沉默攻击（安戈洛 / 紫罗兰） | **萌萌兽w `opus/1090891104477249560` / `cv51258088`**：复制休眠中的 `昔时古树`/`玛瑟里顿` 永不苏醒且回合末双触发；泰坦打出当回合被沉默后 PC 端可直接攻击 | 若硬编码休眠倒计时或假设泰坦本回合不可攻击会导致场攻和持续效果栏失真 | 休眠倒计时直接读取 `T.DORMANT` + `T.TAG_SCRIPT_DATA_NUM_1` 实时标签；场攻完全以 `T.EXHAUSTED`/`T.CANT_ATTACK`/`T.DORMANT` 实时标签为准 |
| **KB-109** | 对手已知牌库跨轮询与牌库内变形 | 内部隐私与边界审查发现 | 跨轮询拆分的 `SHOW_ENTITY` 若尚未收到 `tag=ZONE value=DECK` 或带 `SUPPRESS_MILL_ANIMATION=1` 可能过早暴露或残留；牌库内 `CHANGE_ENTITY`/变形会让旧牌名过期 | 仅当当前 `SHOW_ENTITY` 显式携带 `ZONE=DECK` 且无 `SUPPRESS_MILL_ANIMATION` 时记录 `opponent_known_deck`，并在 `CHANGE_ENTITY`、变形标签及离库时立即清理（`test_opponent_known_deck_privacy_and_transform_cleanup`） |

---

## 三、新增条目录入模板

```markdown
| **KB-XXX** | 类别 / 版本 | 卡牌 ID 与中文名 | 蓝贴链接 / HDT Issue / 萌萌兽w 专栏或 BV 号 | 对 `Power.log` 或记牌器的具体影响 | 应对状态与回归测试名 |
```
