# 卸载 Gods GPU Orchestrator 自启计划任务（可按需传入要恢复的旧计划任务名）
param(
    [string[]]$RestoreLegacyTasks = @()
)

$ErrorActionPreference = 'Continue'
$taskName = 'Gods GPU Orchestrator'

$existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($existing) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    Write-Host "已卸载自启任务: $taskName" -ForegroundColor Green
} else {
    Write-Host "未找到自启任务: $taskName" -ForegroundColor Yellow
}

foreach ($legacy in $RestoreLegacyTasks) {
    $t = Get-ScheduledTask -TaskName $legacy -ErrorAction SilentlyContinue
    if ($t) {
        Enable-ScheduledTask -TaskName $legacy | Out-Null
        Write-Host "已恢复旧计划任务: $legacy" -ForegroundColor Cyan
    }
}
