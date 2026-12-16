#Requires -Version 5.1
#Requires -RunAsAdministrator
# Local evidence collector. No downloads, configuration changes or process injection.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$ToolsDir,
    [int[]]$AppPid,
    [ValidateRange(10,180)][int]$Seconds = 45,
    [switch]$Sysmon
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo '.venv\Scripts\python.exe'
$tools = (Resolve-Path -LiteralPath $ToolsDir).Path
$uuid = [guid]::NewGuid().ToString('N')
$session = "HsAudit_$uuid"
$folder = Join-Path $repo ".local\win11-audit\$uuid"
$provider = '{E02A841C-75A3-4FA7-AFC8-AE09CF9B7F23}'
$etl = Join-Path $folder 'api.etl'
$pml = Join-Path $folder 'trace.pml'
$proc = Join-Path $tools 'Procmon64.exe'
$csv = Join-Path $folder 'procmon.csv'
$logman = Join-Path $env:SystemRoot 'System32\logman.exe'

function Save-ToolOutput([string]$Tool, [string[]]$Arguments, [string]$File) {
    $lines = & (Join-Path $tools $Tool) @Arguments
    if ($LASTEXITCODE -ne 0 -or -not $lines) { throw "Failed to capture $Tool" }
    $lines | Set-Content -LiteralPath (Join-Path $folder $File) -Encoding UTF8
}

function Invoke-ProcmonCommand([string]$Arguments) {
    $job = Start-Process -FilePath $proc -ArgumentList $Arguments -WindowStyle Hidden -PassThru -Wait
    if ($job.ExitCode -ne 0) { throw "Procmon failed: $($job.ExitCode)" }
}

function Get-IdentityStamp([int]$ProcessNumber) {
    $item = Get-Process -Id $ProcessNumber -ErrorAction Stop
    return "$($item.ProcessName)|$($item.StartTime.ToUniversalTime().Ticks)"
}

function Save-Snapshot([string]$Phase) {
    foreach ($app in $AppPid) {
        if ((Get-IdentityStamp $app) -ne $identity[$app]) { throw "PID changed: $app" }
        Save-ToolOutput 'Handle64.exe' @('-a','-p',"$app") "handles-$Phase-$app.txt"
    }
    Save-ToolOutput 'Tcpvcon64.exe' @('-a','-c','-n') "tcp-$Phase.csv"
}

function Get-EventFields($Record) {
    $data = @{}
    $xml = [xml]$Record.ToXml()
    foreach ($node in $xml.Event.EventData.Data) {
        $data[$node.GetAttribute('Name')] = $node.InnerText
    }
    return $data
}

foreach ($tool in 'Handle64.exe','ListDLLs64.exe','Tcpvcon64.exe','Procmon64.exe') {
    $file = Join-Path $tools $tool
    $sig = Get-AuthenticodeSignature -LiteralPath $file
    if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notmatch 'O=Microsoft Corporation') {
        throw "Missing or unverified Microsoft tool: $tool"
    }
}
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Project venv unavailable' }
if (Get-Process -Name 'Procmon*' -ErrorAction SilentlyContinue) { throw 'Existing Procmon session, refusing to interfere' }
$games = @(Get-Process -Name Hearthstone -ErrorAction Stop)
if ($games.Count -ne 1) { throw 'Require exactly one running Hearthstone.exe' }
$game = $games[0]
$gamePid = $game.Id
$gameStamp = Get-IdentityStamp $gamePid
$gameDir = Split-Path -Parent $game.Path
$blizzardDir = Join-Path $env:LOCALAPPDATA 'Blizzard'
New-Item -Path $folder -ItemType Directory -Force | Out-Null
Write-Output "Local evidence: $folder"
Save-ToolOutput 'ListDLLs64.exe' @("$gamePid") 'dll-before.txt'
$started = Get-Date
$etwStarted = $false
$monitor = $null
try {
    & $logman start $session -p $provider 0xFFFFFFFFFFFFFFFF 5 -o $etl -ets
    if ($LASTEXITCODE -ne 0) { throw 'ETW session failed' }
    $etwStarted = $true
    $monitor = Start-Process -FilePath $proc -ArgumentList ('/Quiet /Minimized /NoFilter /BackingFile "{0}"' -f $pml) -WindowStyle Hidden -PassThru
    Invoke-ProcmonCommand '/WaitForIdle'
    if (-not $AppPid) {
        $answer = Read-Host 'Start the application without elevation now. Enter monitored PIDs separated by commas'
        $AppPid = [int[]]($answer -split ',')
    }
    if (-not $AppPid -or $AppPid -contains $gamePid -or $AppPid -contains $PID) { throw 'Invalid audit subject' }
    $identity = @{}
    foreach ($app in $AppPid) { $identity[$app] = Get-IdentityStamp $app }
    Save-Snapshot 'start'
    Write-Output "Observe normal read-only log activity for $Seconds seconds"
    Start-Sleep -Seconds $Seconds
    Save-Snapshot 'end'
    if ((Get-IdentityStamp $gamePid) -ne $gameStamp) { throw 'Game process changed' }
    Save-ToolOutput 'ListDLLs64.exe' @("$gamePid") 'dll-after.txt'
    if ($monitor.HasExited) { throw 'Procmon ended before the observation finished' }
    $ended = Get-Date
}
finally {
    try {
        if ($monitor -and -not $monitor.HasExited) { Invoke-ProcmonCommand '/Terminate' }
    } finally {
        if ($etwStarted) {
            & $logman stop $session -ets
            if ($LASTEXITCODE -ne 0) { throw 'ETW session did not close normally' }
        }
    }
}
Invoke-ProcmonCommand ('/Quiet /OpenLog "{0}" /SaveAs "{1}"' -f $pml,$csv)
if (-not (Test-Path -LiteralPath $csv)) { throw 'Procmon export missing' }

# Use provider fields, never localized message text. Empty channels are not a pass.
Get-WinEvent -Path $etl -Oldest | Where-Object {
    $_.ProviderId -eq [guid]$provider -and $_.Id -eq 5
} | ForEach-Object {
    $fields = Get-EventFields $_
    [pscustomobject]@{SourcePID=$_.ProcessId; TargetPID=$fields['TargetProcessId']}
} | Export-Csv -LiteralPath (Join-Path $folder 'etw.csv') -Encoding UTF8 -NoTypeInformation

Get-WinEvent -FilterHashtable @{LogName='Security';Id=5156,5157;StartTime=$started;EndTime=$ended} | ForEach-Object {
    $fields = Get-EventFields $_
    [pscustomobject]@{ProcessID=$fields['ProcessID'];DestAddress=$fields['DestAddress']}
} | Export-Csv -LiteralPath (Join-Path $folder 'wfp.csv') -Encoding UTF8 -NoTypeInformation
if ($Sysmon) {
    $query = @{LogName='Microsoft-Windows-Sysmon/Operational';Id=10;StartTime=$started;EndTime=$ended}
    Get-WinEvent -FilterHashtable $query | ForEach-Object {
        $fields = Get-EventFields $_
        [pscustomobject]@{SourcePID=$fields['SourceProcessId']; TargetPID=$fields['TargetProcessId']}
    } | Export-Csv -LiteralPath (Join-Path $folder 'sysmon.csv') -Encoding UTF8 -NoTypeInformation
}
@{
    complete=$true; game_pid=$gamePid; app_pids=@($AppPid); game_dir=$gameDir
    blizzard_dir=$blizzardDir; sysmon=[bool]$Sysmon; identity=$identity.Values
    start_utc=$started.ToUniversalTime().ToString('o'); end_utc=$ended.ToUniversalTime().ToString('o')
} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $folder 'run.json') -Encoding UTF8
& $python -B -I (Join-Path $PSScriptRoot 'verify_audit_outputs.py') $folder
exit $LASTEXITCODE
