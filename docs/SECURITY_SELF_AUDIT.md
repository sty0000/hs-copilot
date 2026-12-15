# Windows 11 五分钟黑盒自审

适用于第三方验证某一次离线运行。审计对象是明确登记的应用 PID，包括后端及需要覆盖的子进程。目标是在观察窗口内检验游戏进程访问、模块变化、日志只读和网络边界。**仓库提供采集脚手架与离线解析测试。本次交付没有在用户机器上启动管理员跟踪，尚无真实黑盒 PASS 结论。**

## 预备条件

- 建议用隔离的 Windows 11 测试机和普通用户会话。先查看[采集脚本](../audit/win11_runtime_verify.ps1)和[离线判定器](../audit/verify_audit_outputs.py)。使用可信仓库、项目现有虚拟环境和管理员 PowerShell。被测程序用普通权限运行。
- 从微软 [Sysinternals Suite](https://learn.microsoft.com/en-us/sysinternals/downloads/sysinternals-suite) 准备同一目录下的 Handle64.exe、ListDLLs64.exe、Procmon64.exe、Tcpvcon64.exe。预先核验签名、人工接受工具许可、确认英文 CSV 字段和数字地址。工具只用于独立审计，未加入项目依赖。
- 需有读取 Security 日志与启动 ETW 的权限。实验环境应已有 [WFP 5156](https://learn.microsoft.com/en-us/windows/security/threat-protection/auditing/event-5156) 和 [5157](https://learn.microsoft.com/en-us/windows/security/threat-protection/auditing/event-5157) 的审核记录。可选用已配置 [Sysmon 事件 10](https://learn.microsoft.com/en-us/windows/security/operating-system-security/sysmon/sysmon-events) 的环境。脚本不安装驱动包、下载工具、自动同意许可或修改审核策略。Procmon 运行期间会使用其自身的监控驱动。
- 使用同一账户的提权窗口，确保 LOCALAPPDATA 指向被测账户。仅保留一个 Hearthstone.exe，等主界面及模块加载稳定。关闭其他 Procmon 实例，确认当前未运行被测应用。保留足够磁盘空间，系统级 PML 可能快速增大。

## 操作顺序

预备条件就绪后，典型观察窗口 45 秒。导出耗时取决于机器负载。以下命令从仓库根目录运行。

| 时间 | 操作 |
|---|---|
| 0–1 分钟 | 记录提交、机器版本、游戏 PID、计划审计的进程。检查 Sysinternals 签名和权限 |
| 1–2 分钟 | 在管理员终端执行下方命令。采集器先记录游戏 DLL 基线，再启动 ETW 与 Procmon |
| 2–3 分钟 | 出现提示后在普通终端启动待测版本。填写后端及相关应用 PID，以英文逗号分隔。保持进程存活 |
| 3–4 分钟 | 在离线模式触发已有日志读取或等待正常日志更新。确保至少一次成功 ReadFile。不要手动改写游戏日志或客户端配置 |
| 4–5 分钟 | 等待导出，核对终端 JSON、退出码、窗口时间与原始记录。使用单独的普通终端复跑判定器 |

```powershell
.\audit\win11_runtime_verify.ps1 -ToolsDir 'C:\Tools\Sysinternals' -Seconds 45
```

可加 `-Sysmon` 要求额外读取事件 10。也可传入 `-AppPid 1234,5678` 观察已运行进程，此时 DLL 基线可能已包含启动期模块，结论仅限后续窗口。脚本会拒绝复用其他 Procmon 会话，只停止自己启动的采集。非正常断电或终端被强制结束时需人工确认采集状态。

## 零容忍判定

| 通道 | 采集与关联 | FAIL 条件 |
|---|---|---|
| [Handle64](https://learn.microsoft.com/en-us/sysinternals/downloads/handle) | 两次 `-a -p <PID>`，按进程标题和句柄行检查 | 出现 Hearthstone.exe、指向游戏 PID 的进程句柄、无法解析的进程句柄或无有效快照 |
| [ListDLLs64](https://learn.microsoft.com/en-us/sysinternals/downloads/listdlls) | 同一游戏 PID 前后模块路径集合，并复核 Procmon Load Image | 观察期出现基线外 DLL。合法延迟加载也要人工复核 |
| [Procmon64](https://learn.microsoft.com/en-us/sysinternals/downloads/procmon) | 按登记 PID 检查安装目录、当前账户 Blizzard 目录、Power.log、轮转日志与配置 | 写入、追加、删除、改名、带写权限打开、未知非只读操作，或窗口内未成功读取 Power.log。失败的写尝试也计入 |
| 原生 ETW | `Microsoft-Windows-Kernel-Audit-API-Calls`，GUID `{E02A841C-75A3-4FA7-AFC8-AE09CF9B7F23}`。事件 5 的发起 PID 与 TargetProcessId 配对 | 被测 PID 指向游戏 PID，含未成功的请求。缺少可用事件或无法解码时不能判 PASS |
| 可选 Sysmon | 事件 10 的 SourceProcessId、TargetProcessId | 登记进程访问游戏进程，或者启用此项后没有有效证据 |
| [Tcpvcon64](https://learn.microsoft.com/en-us/sysinternals/downloads/tcpview) 与 WFP | 两次 `-a -c -n`，WFP 5156/5157 的 ProcessID、DestAddress，附加 Procmon 连接与发送事件 | 离线基线只允许回环目的地和无远端的监听项。非回环目的地、无法解析的端点或缺失证据均需复核 |

原生 ETW 用 [logman](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/logman-create-trace) 创建独立会话，用 [Get-WinEvent](https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.diagnostics/get-winevent) 读取 ETL 和事件日志。可以先只读检查本机提供程序及事件模板。

```powershell
logman query providers "{E02A841C-75A3-4FA7-AFC8-AE09CF9B7F23}"
(Get-WinEvent -ListProvider Microsoft-Windows-Kernel-Audit-API-Calls).Events |
    Where-Object { $_.Id -eq 5 } | Select-Object Id,Template
```

## 留证与复核

采集目录为 `.local\win11-audit\<随机编号>\`。结束时写入 run.json，包含窗口时间、PID、进程身份和保护路径。保留原始 api.etl、trace.pml、模块与句柄 TXT、端点及事件 CSV。系统级证据可能含路径、账号、网络地址或命令行，仅在本机保存，勿上传或提交。将下面的目录替换为脚本输出的实际路径。

```powershell
.\.venv\Scripts\python.exe -I -B audit\verify_audit_outputs.py '.local\win11-audit\<随机编号>'
.\.venv\Scripts\python.exe -m pytest backend/tests/test_pomdp_and_compliance.py -k runtime_verifier -q
```

判定器输出各通道 PASS 或 FAIL。退出码 0 表示所有必需证据通过，1 表示发现问题或证据不足。采集失败或没有完成标记时不能出具通过结论。四项合成测试包含游戏句柄、尝试写入、访问事件、新模块、异常目的地和丢失证据。

### 解释限制

- 审计工具本身会查看游戏进程，因此必须按源 PID 归因。自动化只覆盖登记的 PID。需人工核对进程树、短命子进程、PID 复用、采集窗口、丢失事件、过滤器和系统策略。发现缺口时应重采。
- DLL 差集仅检测可观测模块变化，快照可能漏掉短暂行为，事件通道受系统版本和策略影响。PASS 只说明本次证据未发现违规，无法证明所有版本或任意运行条件下绝对无注入或网络活动。
- 网络规则适用于离线自证。WFP 检查按目的地址执行，可能保守标记非回环入站或被阻断的连接。不能把该结果外推到授权联网模式。
