# 停止 llama-swap 底座及其托管的全部子进程树
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
$pidFile = Join-Path $root 'logs\llama-swap.pid'

if (Test-Path $pidFile) {
    $procId = (Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1).Trim()
    if ($procId -match '^\d+$') {
        $proc = Get-Process -Id ([int]$procId) -ErrorAction SilentlyContinue
        if ($proc) {
            Write-Host "正在停止 llama-swap (PID: $procId) 及其子进程树..." -ForegroundColor Cyan
            # 先尝试触发 llama-swap 卸载已驻留模型（若接口不可达则直接强杀）
            try { Invoke-RestMethod -Uri 'http://127.0.0.1:9001/unload' -TimeoutSec 5 | Out-Null } catch { }
            & taskkill.exe /PID ([int]$procId) /T /F 2>&1 | Out-Null
            Write-Host "已停止。" -ForegroundColor Green
        }
    }
    Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
} else {
    Write-Host "未找到 PID 文件 ($pidFile)，检查是否存在残留 llama-swap.exe 进程..." -ForegroundColor Yellow
    Get-Process -Name 'llama-swap' -ErrorAction SilentlyContinue | ForEach-Object {
        & taskkill.exe /PID $_.Id /T /F 2>&1 | Out-Null
        Write-Host "已清理 llama-swap (PID: $($_.Id))" -ForegroundColor Green
    }
}
