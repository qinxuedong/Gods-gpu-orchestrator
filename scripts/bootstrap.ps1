# 一键环境初始化脚本（Windows）：安装 Python 依赖 + 自动拉取校验底座 + 初始化 .local 配置模板
param(
    [switch]$SkipTray
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

Write-Host "=== 1/3 安装 Python 依赖 ===" -ForegroundColor Cyan
if (Get-Command uv -ErrorAction SilentlyContinue) {
    if ($SkipTray) {
        uv sync --extra dev
    } else {
        uv sync --extra tray --extra dev
    }
    if ($LASTEXITCODE -ne 0) { throw "uv sync 失败" }
} else {
    $extras = if ($SkipTray) { ".[dev]" } else { ".[tray,dev]" }
    python -m pip install -e $extras
    if ($LASTEXITCODE -ne 0) { throw "pip install 失败" }
}

Write-Host "`n=== 2/3 安装并校验 llama-swap 底座 ===" -ForegroundColor Cyan
& (Join-Path $PSScriptRoot 'install-llama-swap.ps1')

Write-Host "`n=== 3/3 初始化本机私有配置模板（.local/configs/） ===" -ForegroundColor Cyan
$localCfgDir = Join-Path $root '.local\configs'
New-Item -ItemType Directory -Force -Path $localCfgDir | Out-Null
foreach ($name in @('llama-swap', 'gpu-gate')) {
    $dst = Join-Path $localCfgDir "$name.yaml"
    $src = Join-Path $root "configs\$name.example.yaml"
    if (-not (Test-Path $dst)) {
        Copy-Item -LiteralPath $src -Destination $dst
        Write-Host "已生成: .local\configs\$name.yaml（请按本机模型路径与显存容量编辑）" -ForegroundColor Yellow
    } else {
        Write-Host "已保留现有配置: .local\configs\$name.yaml" -ForegroundColor Green
    }
}

Write-Host "`n初始化完成！编辑 .local\configs\*.yaml 后执行 .\scripts\start-all.ps1 即可启动。" -ForegroundColor Green
