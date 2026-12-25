# 一键停止 Gods GPU Orchestrator 完整栈（gpu-gate + llama-swap 及托管子进程）
$ErrorActionPreference = 'Continue'
$scriptDir = $PSScriptRoot

& (Join-Path $scriptDir 'stop-gpu-gate.ps1')
& (Join-Path $scriptDir 'stop-llama-swap.ps1')
