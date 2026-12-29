# Windows x64 便携候选版

`0.2.0-rc.1` 供本地试用，未签名、未公开发布。使用可信来源的 ZIP 和同目录的 `inventory.txt`，运行前核对清单中的包校验值。程序版本以控制台显示为准，Windows 中 EXE 的文件属性保留 Electron 版本。

## 首次运行

1. 退出已运行的 HS Copilot。将整个 ZIP 解压到新的本地目录，保留所有子目录。在普通用户账户下运行根目录的 `HS Copilot.exe`。
2. 等待控制台显示「本机服务在线 · v0.2.0-rc.1」。服务监听 `127.0.0.1:8765`。如持续离线，检查是否有其他实例占用端口，并查看 `%APPDATA%\HS Copilot\logs` 中的 `electron.log` 和 `backend.log`。
3. 核对日志连接和最近事件。服务在线时，游戏日志仍可能未连接或尚无对局。参见[日志目录设置](../README.md#本地-hearthstone-日志发现)。
4. 新用户的卡表为空。在控制台顶部的「本地卡库」中选择「导入本地卡表」，导入可信的单语言 HearthstoneJSON 数组，填写对应补丁版本。缺卡或映射不全时可继续记数量，[精确概率](../README.md#逐牌剩余与抽牌概率)留空。
5. 只想记牌时，可用下方快捷方式启动，或打开「纯记牌模式」，再按 `Alt+H` 查看悬浮窗。需要保留结果时单独打开[保存基础战绩](../README.md#本地基础战绩)，该设置跨重启保留。两项功能都无需启动模型。

## 纯记牌快捷方式

为 `HS Copilot.exe` 创建 Windows 快捷方式。打开快捷方式属性，在「目标」中保留原有的程序路径及引号，在末尾引号外追加一个空格和 `--tracker-only`，保存后从此快捷方式启动。也可以在解压目录的 PowerShell 中运行以下命令。

```powershell
& ".\HS Copilot.exe" --tracker-only
```

用这个入口启动，服务在首次读取日志前就会停用推理。控制台和悬浮窗共用本次开关，手动切换只影响当前服务。下次使用此快捷方式仍从纯记牌开始，直接双击原程序仍从常规模式开始。

请一次只运行一个实例。端口 8765 被占用、无法确认本次服务或初始模式不符时会提示启动失败，已有服务的模式不变。如果本次服务退出，窗口也会关闭。

## 升级与回退

程序和用户数据分开存放。同一 Windows 账户下的新旧程序通常共用 `%APPDATA%\HS Copilot\data`。即使换了解压目录，旧数据仍可能出现。

1. **升级前**，关闭控制台，等后端退出。保留旧程序目录，并将完整的 `data` 目录复制到独立的本地备份位置，保留数据库及其伴随文件。记录原版本、备份时间、卡表版本和战绩数量。备份可能含个人数据，请勿随程序分享。
2. **升级时**，将新包解压到另一个空目录。只运行新版本，核对服务版本、卡表和已有战绩。重启后再次核对，记录差异。
3. **需要回退时**，关闭新版本并另存升级后的完整数据快照。保留升级后的目录，不让旧程序直接打开兼容性未知的新库。可在独立 Windows 测试账户中，将升级前的备份副本放入该账户空白的应用数据目录 `%APPDATA%\HS Copilot\data`，再启动旧程序。确认卡表、战绩与原记录一致。升级后的新增记录只保留在新快照中，不会自动合并。

## 离线构建

在已准备好 Git、项目 `.venv`、前端依赖和 `runtime/python-embed` 中 Windows x64 CPython 3.13 及运行依赖的环境中操作。预先准备与已安装 Electron 一致的官方 Windows x64 ZIP，本候选版使用 `electron-v45.6.1-win32-x64.zip`。在仓库根目录打开 PowerShell，输入缓存文件的完整路径。

```powershell
$electron = Read-Host 'Electron ZIP'
$run = Join-Path (Get-Location).Path ('frontend\release\candidate-' + [guid]::NewGuid().ToString('N'))
$dist = Join-Path $run 'renderer'
$target = Join-Path $run 'candidate'
npm.cmd --prefix frontend run build -- --outDir $dist
if ($LASTEXITCODE) { throw 'Renderer build failed' }
.\.venv\Scripts\python.exe -B scripts\offline_zip.py --electron $electron --dist $dist --target $target
if ($LASTEXITCODE) { throw 'ZIP build failed' }
Get-ChildItem -LiteralPath $target -File
```

每次使用新目录。保留输出 ZIP 和旁置清单 `inventory.txt`，不要打包开发目录、暂存目录或用户数据。

## 验收范围

试用时记录 Windows 版本、用户权限、断网条件、中文路径首启耗时、双窗空闲 CPU 与内存、长局内存变化。用隔离的合成日志连续完成两局，检查重启去重、升级保留数据和回退恢复。未实测的环境和指标保留为待验。合成日志无法验证真实客户端表现，物理多屏与不同缩放下的交互仍需单独验证。
