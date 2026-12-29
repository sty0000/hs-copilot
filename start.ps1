param([switch]$TrackerOnly)

$ErrorActionPreference = 'Stop'
$RootDir = $PSScriptRoot
$FrontendDir = Join-Path $RootDir 'frontend'
$Python = Join-Path $RootDir '.venv\Scripts\python.exe'
$NpmCmd = (Get-Command npm.cmd -ErrorAction SilentlyContinue).Source

if (-not $NpmCmd -or -not (Get-Command node.exe -ErrorAction SilentlyContinue)) {
  throw 'Install Node.js and npm, then reopen PowerShell.'
}
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
  throw 'Missing .venv. Run py -3.13 -m venv .venv and install backend requirements.'
}
& $Python -B -c "import fastapi, uvicorn, httpx, hslog, hearthstone, mss, PIL, imagehash, numpy"
if ($LASTEXITCODE -ne 0) { throw 'Run .\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt' }
foreach ($Name in @('tsc', 'vite')) {
  if (-not (Test-Path -LiteralPath (Join-Path $FrontendDir "node_modules\.bin\$Name.cmd") -PathType Leaf)) {
    throw 'Missing frontend dependencies. Run npm.cmd --prefix frontend ci'
  }
}
# The npm Electron launcher can download a missing executable. Start the local binary directly.
$ElectronDir = if ($env:ELECTRON_OVERRIDE_DIST_PATH) { $env:ELECTRON_OVERRIDE_DIST_PATH } else {
  Join-Path $FrontendDir 'node_modules\electron\dist'
}
$ElectronExe = Join-Path $ElectronDir 'electron.exe'
if (-not (Test-Path -LiteralPath $ElectronExe -PathType Leaf)) {
  throw 'Missing Electron runtime. Check ELECTRON_OVERRIDE_DIST_PATH or run node frontend/node_modules/electron/install.js during dependency setup.'
}
$ElectronExe = (Resolve-Path -LiteralPath $ElectronExe).Path
$Dev = $env:HS_DEV
Push-Location $FrontendDir
try {
  $env:HS_DEV = $null
  & node.exe -e "require('./electron/runtime-paths.cjs').getRuntimeDirectories({projectRoot: process.cwd(), env: process.env})"
  if ($LASTEXITCODE -ne 0) { throw 'Check the application data and log directory overrides.' }
  & $NpmCmd run build
  if ($LASTEXITCODE -ne 0) { throw "Frontend build failed (exit $LASTEXITCODE)." }
  $ElectronArguments = @('electron/main.cjs')
  if ($TrackerOnly) { $ElectronArguments += '--tracker-only' }
  Start-Process -FilePath $ElectronExe -ArgumentList $ElectronArguments -WorkingDirectory $FrontendDir -WindowStyle Hidden
} finally {
  $env:HS_DEV = $Dev
  Pop-Location
}
