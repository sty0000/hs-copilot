$ErrorActionPreference = 'Stop'
$RootDir = if ($PSScriptRoot) { Split-Path -Parent $PSScriptRoot } else { (Get-Location).Path }
$FrontendDir = Join-Path $RootDir 'frontend'
$NpmCmd = (Get-Command npm.cmd -ErrorAction SilentlyContinue).Source

if (-not $NpmCmd) { throw '未找到 npm.cmd，请先安装 Node.js。' }
if (-not (Test-Path (Join-Path $FrontendDir 'node_modules'))) {
  throw '未安装前端依赖。请先执行 .\scripts\build-exe.ps1 或 npm --prefix frontend install。'
}

$ElectronCmd = Join-Path $FrontendDir 'node_modules\.bin\electron.cmd'
if (-not (Test-Path $ElectronCmd)) { throw '未找到 Electron 依赖，请先执行 npm --prefix frontend install。' }

Remove-Item Env:HS_DEV -ErrorAction SilentlyContinue
Push-Location $FrontendDir
try {
  & $NpmCmd run build
  if ($LASTEXITCODE -ne 0) { throw "前端构建失败（退出码 $LASTEXITCODE）。" }
} finally {
  Pop-Location
}

Start-Process -FilePath $ElectronCmd -ArgumentList 'electron/main.cjs' -WorkingDirectory $FrontendDir -WindowStyle Hidden
