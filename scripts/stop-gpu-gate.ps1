# 停止 gpu-gate 网关进程
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
$pidFile = Join-Path $root 'logs\gpu-gate.pid'

if (Test-Path $pidFile) {
    $procId = (Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1).Trim()
    if ($procId -match '^\d+$') {
        & taskkill.exe /PID ([int]$procId) /T /F 2>&1 | Out-Null
        Write-Host "已停止 gpu-gate (PID: $procId)" -ForegroundColor Green
    }
    Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
} else {
    Write-Host "未找到 PID 文件 ($pidFile)" -ForegroundColor Yellow
}
