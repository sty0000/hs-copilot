$ErrorActionPreference = 'Stop'
$RootDir = if ($PSScriptRoot) { Split-Path -Parent $PSScriptRoot } else { (Get-Location).Path }
$FrontendDir = Join-Path $RootDir 'frontend'
$EmbedPython = Join-Path $RootDir 'runtime\python-embed\python.exe'
$PrepareEmbedPython = Join-Path $PSScriptRoot 'prepare-embed-python.ps1'
$NpmCmd = (Get-Command npm.cmd -ErrorAction SilentlyContinue).Source
$DatabasePath = Join-Path $RootDir 'backend\data\hs-copilot.db'

if (-not $NpmCmd) { throw '未找到 npm.cmd，请先安装 Node.js。' }
if (-not (Test-Path -LiteralPath $EmbedPython)) {
  & $PrepareEmbedPython
  if ($LASTEXITCODE -ne 0) { throw "嵌入式 Python 运行时准备失败（退出码 $LASTEXITCODE）。" }
}

if (Test-Path -LiteralPath $DatabasePath) {
  $ApiKeyCheck = @'
import sqlite3
import sys

connection = sqlite3.connect(sys.argv[1])
try:
    table_exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'llm_endpoints'"
    ).fetchone()
    has_stored_key = table_exists and connection.execute(
        "SELECT 1 FROM llm_endpoints WHERE api_key IS NOT NULL AND trim(api_key) <> '' LIMIT 1"
    ).fetchone()
finally:
    connection.close()
raise SystemExit(1 if has_stored_key else 0)
'@
  & $EmbedPython -c $ApiKeyCheck $DatabasePath
  if ($LASTEXITCODE -ne 0) {
    throw '检测到 backend/data/hs-copilot.db 的 llm_endpoints 含非空 api_key（明文或本机加密凭据），已中止打包。'
  }
}

Push-Location $FrontendDir
try {
  & $NpmCmd ci
  if ($LASTEXITCODE -ne 0) { throw "前端依赖安装失败（退出码 $LASTEXITCODE）。" }

  & $NpmCmd run build
  if ($LASTEXITCODE -ne 0) { throw "前端构建失败（退出码 $LASTEXITCODE）。" }

  & $NpmCmd run package:win
  if ($LASTEXITCODE -ne 0) { throw "Windows 打包失败（退出码 $LASTEXITCODE）。" }
} finally {
  Pop-Location
}
