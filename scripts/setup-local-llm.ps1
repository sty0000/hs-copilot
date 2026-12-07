param(
    [string]$LlamaCppTag = 'b13004',
    [string]$LlamaCppRuntimeAsset = 'cudart-llama-bin-win-cuda-13.5-x64.zip',
    [string]$LlamaCppBinaryAsset = 'llama-b13004-bin-win-cuda-13.5-x64.zip',
    [string]$ModelRepo = 'unsloth/Qwen3.5-9B-GGUF',
    [string]$ModelRevision = '3885219b6810b007914f3a7950a8d1b469d598a5',
    [string]$ModelFile = 'Qwen3.5-9B-Q4_K_M.gguf'
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$runtime = Join-Path $root 'runtime'
$llamaRoot = Join-Path $runtime "llama-cpp\$LlamaCppTag"
$modelRoot = Join-Path $runtime 'models'
$manifestRoot = Join-Path $runtime 'manifests'
$python = Join-Path $root '.venv\Scripts\python.exe'
New-Item -ItemType Directory -Force -Path $llamaRoot, $modelRoot, $manifestRoot | Out-Null

function Download-File([string]$Url, [string]$Destination, [long]$MinimumBytes) {
    $partial = "$Destination.part"
    if (Test-Path $partial) { throw "发现未完成下载：$partial；为保护已下载数据，未自动覆盖或删除。" }
    if (Test-Path $Destination) { return }
    & $python (Join-Path $PSScriptRoot 'download_stream.py') --url "$Url" --destination $partial --minimum-bytes $MinimumBytes
    Move-Item $partial $Destination
}

function Install-Archive([string]$Asset) {
    $url = "https://github.com/ggml-org/llama.cpp/releases/download/$LlamaCppTag/$Asset"
    $archive = Join-Path $runtime $Asset
    if (-not (Test-Path $archive)) { Download-File $url $archive 100MB }
    Expand-Archive -Path $archive -DestinationPath $llamaRoot -Force
    return [PSCustomObject]@{ Asset = $Asset; Url = $url; Archive = $archive }
}

$runtimeArchive = Install-Archive $LlamaCppRuntimeAsset
$binaryArchive = Install-Archive $LlamaCppBinaryAsset
$server = Get-ChildItem -Path $llamaRoot -Filter 'llama-server.exe' -File -Recurse | Select-Object -First 1
if (-not $server) { throw '解压的 CUDA runtime 与 binary 包均未包含 llama-server.exe' }
if ($server.DirectoryName -ne $llamaRoot) {
    Get-ChildItem -Path $server.DirectoryName -File | Move-Item -Destination $llamaRoot -Force
    $server = Get-Item (Join-Path $llamaRoot 'llama-server.exe')
}

$modelPath = Join-Path $modelRoot $ModelFile
$modelUrl = "https://huggingface.co/$ModelRepo/resolve/$ModelRevision/${ModelFile}?download=true"
if (-not (Test-Path $modelPath)) {
    try {
        Download-File $modelUrl $modelPath 5GB
    } catch {
        $mirrorUrl = "https://hf-mirror.com/$ModelRepo/resolve/$ModelRevision/${ModelFile}?download=true"
        Download-File $mirrorUrl $modelPath 5GB
    }
}

$manifest = [ordered]@{
    llama_cpp_tag = $LlamaCppTag
    llama_cpp_runtime_asset = $runtimeArchive.Asset
    llama_cpp_runtime_url = $runtimeArchive.Url
    llama_cpp_runtime_sha256 = (Get-FileHash -Algorithm SHA256 $runtimeArchive.Archive).Hash
    llama_cpp_binary_asset = $binaryArchive.Asset
    llama_cpp_binary_url = $binaryArchive.Url
    llama_cpp_binary_sha256 = (Get-FileHash -Algorithm SHA256 $binaryArchive.Archive).Hash
    model_repo = $ModelRepo
    model_revision = $ModelRevision
    model_file = $ModelFile
    model_bytes = (Get-Item $modelPath).Length
    model_sha256 = (Get-FileHash -Algorithm SHA256 $modelPath).Hash
    downloaded_at = (Get-Date).ToUniversalTime().ToString('o')
}
$manifest | ConvertTo-Json | Set-Content -Encoding utf8 (Join-Path $manifestRoot 'local-llm.json')
& $server.FullName --version
