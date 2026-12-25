# 一键安装并校验 llama-swap 底座（Windows）
# 优先从本仓库 GitHub Releases 拉取随仓分发包，未命中时自动回退至上游官方 Releases。
param(
    [string]$Version = 'v286',
    [string]$BundleReleaseTag = 'v0.2.0',
    [string]$BundleRepo = 'qinxuedong/Gods-gpu-orchestrator',
    [string]$UpstreamRepo = 'mostlygeek/llama-swap',
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$verNum = $Version.TrimStart('v')
$binDir = Join-Path $root 'bin'
$targetDir = Join-Path $binDir "llama-swap-$Version"
$targetExe = Join-Path $targetDir 'llama-swap.exe'

if ((Test-Path $targetExe) -and -not $Force) {
    Write-Host "已存在 llama-swap ${Version}: $targetExe" -ForegroundColor Green
    exit 0
}

$arch = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'arm64' } else { 'amd64' }
$assetName = "llama-swap_${verNum}_windows_${arch}.zip"
$sumName = "llama-swap_${verNum}_checksums.txt"

New-Item -ItemType Directory -Force -Path $binDir | Out-Null
$zipPath = Join-Path $binDir $assetName
$sumPath = Join-Path $binDir $sumName

function Download-Pair([string]$BaseUrl) {
    Write-Host "尝试下载校验文件: $BaseUrl/$sumName" -ForegroundColor DarkGray
    curl.exe -fsSL --retry 3 -o $sumPath "$BaseUrl/$sumName"
    if ($LASTEXITCODE -ne 0) { return $false }
    Write-Host "正在下载底座压缩包: $BaseUrl/$assetName" -ForegroundColor Cyan
    curl.exe -fL --retry 3 -o $zipPath "$BaseUrl/$assetName"
    return ($LASTEXITCODE -eq 0)
}

$bundleUrl = "https://github.com/$BundleRepo/releases/download/$BundleReleaseTag"
$upstreamUrl = "https://github.com/$UpstreamRepo/releases/download/$Version"

$downloaded = Download-Pair $bundleUrl
if (-not $downloaded) {
    Write-Host "本仓库 Release 未命中当前平台资产，自动回退至上游官方 Release..." -ForegroundColor Yellow
    $downloaded = Download-Pair $upstreamUrl
}
if (-not $downloaded) {
    throw "下载 $assetName 失败，请检查网络或手动放入 $binDir"
}

$sumLine = Get-Content $sumPath | Where-Object { $_ -match [regex]::Escape($assetName) } | Select-Object -First 1
if (-not $sumLine) {
    throw "校验文件中未找到 $assetName 的哈希记录"
}
$expected = ($sumLine.Trim() -split '\s+')[0].ToLower()
$actual = (Get-FileHash -Path $zipPath -Algorithm SHA256).Hash.ToLower()
if ($expected -ne $actual) {
    Remove-Item $zipPath -Force -ErrorAction SilentlyContinue
    throw "SHA256 校验失败！期望: $expected，实际: $actual"
}
Write-Host "SHA256 校验通过: $actual" -ForegroundColor Green

New-Item -ItemType Directory -Force -Path $targetDir | Out-Null
Expand-Archive -Path $zipPath -DestinationPath $targetDir -Force

if (-not (Test-Path $targetExe)) {
    throw "解压完成但未找到 $targetExe"
}

$verOut = & $targetExe --version 2>&1
Write-Host "llama-swap 安装就绪: $verOut" -ForegroundColor Green
