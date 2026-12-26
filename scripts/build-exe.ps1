param([switch]$StageOnly)
$ErrorActionPreference = 'Stop'
$RootDir = Split-Path -Parent $PSScriptRoot
$FrontendDir = Join-Path $RootDir 'frontend'
$Python = Join-Path $RootDir '.venv\Scripts\python.exe'
$Builder = Join-Path $FrontendDir 'node_modules\.bin\electron-builder.cmd'
$Run = Join-Path $FrontendDir ('release\portable-' + [guid]::NewGuid().ToString('N'))
$Dist = Join-Path $Run 'renderer'
$Stage = Join-Path $Run 'stage'
$NpmCmd = (Get-Command npm.cmd -ErrorAction Stop).Source

foreach ($File in @($Python, $Builder, (Join-Path $RootDir 'runtime\python-embed\python.exe'))) {
  if (-not (Test-Path -LiteralPath $File -PathType Leaf)) { throw "Missing local dependency: $File" }
}
New-Item -ItemType Directory -Path $Run | Out-Null
Push-Location $FrontendDir
try {
  & $NpmCmd run build -- --outDir $Dist
  if ($LASTEXITCODE -ne 0) { throw 'Renderer build failed' }
  & $Python -B (Join-Path $PSScriptRoot 'stage_portable.py') --dist $Dist --target $Stage
  if ($LASTEXITCODE -ne 0) { throw 'Resource staging failed' }
  Write-Output "Staged resources: $Stage"
  if (-not $StageOnly) {
    & $Builder --projectDir (Join-Path $Stage 'app') --win portable --x64 --publish never
    if ($LASTEXITCODE -ne 0) { throw 'Windows packaging failed' }
    Write-Output "Local output: $Stage\release"
  }
} finally {
  Pop-Location
}
