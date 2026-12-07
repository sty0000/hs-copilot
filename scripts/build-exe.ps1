$ErrorActionPreference = 'Stop'
$RootDir = if ($PSScriptRoot) { Split-Path -Parent $PSScriptRoot } else { (Get-Location).Path }
$FrontendDir = Join-Path $RootDir 'frontend'
$EmbedPython = Join-Path $RootDir 'runtime\python-embed\python.exe'
$PrepareEmbedPython = Join-Path $PSScriptRoot 'prepare-embed-python.ps1'
$NpmCmd = (Get-Command npm.cmd -ErrorAction SilentlyContinue).Source

if (-not $NpmCmd) { throw '未找到 npm.cmd，请先安装 Node.js。' }
if (-not (Test-Path -LiteralPath $EmbedPython)) {
  & $PrepareEmbedPython
  if ($LASTEXITCODE -ne 0) { throw "嵌入式 Python 运行时准备失败（退出码 $LASTEXITCODE）。" }
}

Push-Location $FrontendDir
try {
  & $NpmCmd install
  if ($LASTEXITCODE -ne 0) { throw "前端依赖安装失败（退出码 $LASTEXITCODE）。" }

  & $NpmCmd run build
  if ($LASTEXITCODE -ne 0) { throw "前端构建失败（退出码 $LASTEXITCODE）。" }

  & $NpmCmd run package:win
  if ($LASTEXITCODE -ne 0) { throw "Windows 打包失败（退出码 $LASTEXITCODE）。" }
} finally {
  Pop-Location
}
