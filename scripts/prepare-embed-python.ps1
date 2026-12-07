[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

$RootDir = if ($PSScriptRoot) { Split-Path -Parent $PSScriptRoot } else { (Get-Location).Path }
$PythonVersion = '3.13.5'
$ArchiveName = "python-$PythonVersion-embed-amd64.zip"
$DownloadUrl = "https://www.python.org/ftp/python/$PythonVersion/$ArchiveName"
$RuntimeDir = Join-Path $RootDir 'runtime\python-embed'
$ArchivePath = Join-Path $RuntimeDir $ArchiveName
$EmbeddedPython = Join-Path $RuntimeDir 'python.exe'
$PthFile = Join-Path $RuntimeDir 'python313._pth'
$SitePackages = Join-Path $RuntimeDir 'Lib\site-packages'
$Requirements = Join-Path $RootDir 'backend\requirements.txt'
$BuildPython = Join-Path $RootDir '.venv\Scripts\python.exe'

function Test-EmbeddedRuntime {
    if (-not (Test-Path -LiteralPath $EmbeddedPython)) { return $false }
    if (-not (Test-Path -LiteralPath $PthFile)) { return $false }

    $pthLines = Get-Content -LiteralPath $PthFile
    return ('Lib/site-packages' -in $pthLines) -and
        ('../backend' -in $pthLines) -and
        ('../../backend' -in $pthLines) -and
        ('import site' -in $pthLines)
}

if (-not (Test-Path -LiteralPath $BuildPython)) {
    throw "未找到项目构建 Python：$BuildPython"
}
if (-not (Test-Path -LiteralPath $Requirements)) {
    throw "未找到后端依赖清单：$Requirements"
}

New-Item -ItemType Directory -Force -Path $RuntimeDir | Out-Null

if (-not (Test-Path -LiteralPath $EmbeddedPython)) {
    if (-not (Test-Path -LiteralPath $ArchivePath)) {
        Write-Host "正在下载官方 Python Embeddable Package $PythonVersion..."
        & $BuildPython -I -c @'
import sys
import urllib.request
url, destination = sys.argv[1:]
with urllib.request.urlopen(url) as response, open(destination, "wb") as output:
    while True:
        chunk = response.read(1024 * 1024)
        if not chunk:
            break
        output.write(chunk)
'@ $DownloadUrl $ArchivePath
        if ($LASTEXITCODE -ne 0) { throw "下载 Python Embeddable Package 失败（退出码 $LASTEXITCODE）。" }
    }

    Write-Host '正在解压 Python Embeddable Package...'
    Expand-Archive -LiteralPath $ArchivePath -DestinationPath $RuntimeDir -Force
    Remove-Item -LiteralPath $ArchivePath -Force
}

if (-not (Test-Path -LiteralPath $PthFile)) {
    throw "嵌入式 Python 缺少路径配置文件：$PthFile"
}

$PthContent = @(
    'python313.zip'
    '.'
    'Lib/site-packages'
    '../backend'
    '../../backend'
    'import site'
) -join "`r`n"
[System.IO.File]::WriteAllText($PthFile, "$PthContent`r`n", [System.Text.UTF8Encoding]::new($false))

if (-not (Test-EmbeddedRuntime)) {
    throw '嵌入式 Python 路径配置未达到预期。'
}
if (Test-Path -LiteralPath $ArchivePath) {
    Remove-Item -LiteralPath $ArchivePath -Force
}

Write-Host '正在安装纯 CPU 后端依赖到嵌入式运行时...'
& $BuildPython -m pip install --no-compile --only-binary=:all: --upgrade -r $Requirements --target $SitePackages
if ($LASTEXITCODE -ne 0) { throw "嵌入式运行时依赖安装失败（退出码 $LASTEXITCODE）。" }

$PipScripts = Join-Path $SitePackages 'bin'
if (Test-Path -LiteralPath $PipScripts) {
    Remove-Item -LiteralPath $PipScripts -Recurse -Force
}

$Utf8Strict = [System.Text.UTF8Encoding]::new($false, $true)
$LocalUserName = [System.IO.Path]::GetFileName($env:USERPROFILE)
$PersonalPathPattern = '(?i)C:\\Users\\' + [regex]::Escape($LocalUserName) + '(?=\\|$)'
foreach ($File in Get-ChildItem -LiteralPath $SitePackages -File -Recurse) {
    try {
        $Content = $Utf8Strict.GetString([System.IO.File]::ReadAllBytes($File.FullName))
    } catch [System.Text.DecoderFallbackException] {
        continue
    }
    $Sanitized = [regex]::Replace($Content, $PersonalPathPattern, '%USERPROFILE%')
    $Sanitized = [regex]::Replace($Sanitized, '(?i)C:\\Users\\', '%USERPROFILE%\\')
    if ($Sanitized -cne $Content) {
        [System.IO.File]::WriteAllText($File.FullName, $Sanitized, [System.Text.UTF8Encoding]::new($false))
    }
}

& $EmbeddedPython -B -c "import fastapi, uvicorn, httpx, mss, PIL, imagehash; print('EMBED_DEPENDENCIES_OK')"
if ($LASTEXITCODE -ne 0) { throw "嵌入式 Python 核心依赖导入失败（退出码 $LASTEXITCODE）。" }

$BackendDir = Join-Path $RootDir 'backend'
& $EmbeddedPython -B -c "import sys; sys.path.insert(0, r'$BackendDir'); import app.main; print('EMBED_APP_OK')"
if ($LASTEXITCODE -ne 0) { throw "嵌入式 Python 后端模块导入失败（退出码 $LASTEXITCODE）。" }

Write-Host '嵌入式 Python 运行时准备完成。'
