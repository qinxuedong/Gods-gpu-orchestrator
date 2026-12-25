# 一键启动 Gods GPU Orchestrator 完整栈（llama-swap :9001 + gpu-gate :9000）
param(
    [switch]$NoTray
)

$ErrorActionPreference = 'Stop'
$scriptDir = $PSScriptRoot

& (Join-Path $scriptDir 'start-llama-swap.ps1')
if ($NoTray) {
    & (Join-Path $scriptDir 'start-gpu-gate.ps1') -NoTray
} else {
    & (Join-Path $scriptDir 'start-gpu-gate.ps1')
}

Write-Host ""
Write-Host "Gods GPU Orchestrator 已全部就绪：" -ForegroundColor Green
Write-Host "  全中文控制台与 API 网关 : http://127.0.0.1:9000/"
Write-Host "  ComfyUI 代理入口       : http://127.0.0.1:9000/comfyui/"
Write-Host "  底层 llama-swap 控制台 : http://127.0.0.1:9001/"
