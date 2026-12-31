param(
    [switch]$QuickTests,
    [switch]$Full,
    [switch]$Desktop,
    [switch]$BatchLogs,
    [switch]$ReuseDist,
    [string]$Exe = "",
    [string]$PowerLog = "",
    [string[]]$PowerLogsDir = @(),
    [string]$CompareRef = "",
    [string]$OutDir = ""
)

$ErrorActionPreference = 'Stop'
$RootDir = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $RootDir '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Missing virtualenv Python: $Python"
}

$argsList = @('-X', 'utf8', '-B', (Join-Path $PSScriptRoot 'run_tracker_acceptance.py'))
if ($QuickTests) { $argsList += '--quick-tests' }
if ($Full)       { $argsList += '--full' }
if ($Desktop)    { $argsList += '--desktop' }
if ($BatchLogs)  { $argsList += '--batch-logs' }
if ($ReuseDist)  { $argsList += '--reuse-dist' }
if ($Exe)        { $argsList += @('--exe', $Exe) }
if ($PowerLog)   { $argsList += @('--power-log', $PowerLog) }
foreach ($dir in $PowerLogsDir) {
    if ($dir) { $argsList += @('--power-logs-dir', $dir) }
}
if ($CompareRef) { $argsList += @('--compare-ref', $CompareRef) }
if ($OutDir)     { $argsList += @('--out-dir', $OutDir) }

Push-Location $RootDir
try {
    & $Python @argsList
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
