# 注册 Windows 登录自启计划任务（可按需传入要禁用的旧计划任务名）
param(
    [string[]]$DisableLegacyTasks = @()
)

$ErrorActionPreference = 'Stop'
$taskName = 'Gods GPU Orchestrator'
$startScript = Join-Path $PSScriptRoot 'start-all.ps1'

if (-not (Test-Path $startScript)) {
    throw "未找到启动脚本: $startScript"
}

foreach ($legacy in $DisableLegacyTasks) {
    $t = Get-ScheduledTask -TaskName $legacy -ErrorAction SilentlyContinue
    if ($t) {
        Disable-ScheduledTask -TaskName $legacy | Out-Null
        Write-Host "已禁用旧计划任务（保留定义便于回滚）: $legacy" -ForegroundColor Yellow
    }
}

$action = New-ScheduledTaskAction `
    -Execute 'powershell.exe' `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$startScript`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 0)

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Description '登录后自动启动 llama-swap (:9001) 与 gpu-gate 全中文调度网关 (:9000)' `
    -Force | Out-Null

Write-Host "已注册开机登录自启任务: $taskName" -ForegroundColor Green
Write-Host "如需立即通过计划任务启动: Start-ScheduledTask -TaskName '$taskName'" -ForegroundColor DarkGray
