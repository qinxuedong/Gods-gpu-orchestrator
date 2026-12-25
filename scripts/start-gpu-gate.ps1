# 启动 gpu-gate 统一优先队列网关（默认监听 0.0.0.0:9000）
param(
    [string]$HostAddr = '0.0.0.0',
    [int]$Port = 9000,
    [switch]$Foreground,
    [switch]$NoTray
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$localCfg = Join-Path $root '.local\configs\gpu-gate.yaml'
$cfg = if (Test-Path $localCfg) { $localCfg } else { Join-Path $root 'configs\gpu-gate.yaml' }
$logDir = Join-Path $root 'logs'
$outLog = Join-Path $logDir 'gpu-gate.out.log'
$errLog = Join-Path $logDir 'gpu-gate.err.log'
$pidFile = Join-Path $logDir 'gpu-gate.pid'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$env:PYTHONPATH = Join-Path $root 'src'
$py = (Get-Command python -ErrorAction Stop).Source

$argsList = @('-m', 'gpu_gate.main', '--config', "`"$cfg`"", '--host', $HostAddr, '--port', "$Port")
if ($NoTray) { $argsList += '--no-tray' }

if ($Foreground) {
    Set-Location $root
    & $py -m gpu_gate.main --config $cfg --host $HostAddr --port $Port $(if ($NoTray) { '--no-tray' })
    exit $LASTEXITCODE
}

$p = Start-Process -FilePath $py `
    -ArgumentList $argsList `
    -WorkingDirectory $root `
    -RedirectStandardOutput $outLog `
    -RedirectStandardError $errLog `
    -WindowStyle Hidden `
    -PassThru

$p.Id | Set-Content -Path $pidFile -Encoding ascii

for ($i = 0; $i -lt 25; $i++) {
    Start-Sleep -Milliseconds 300
    if ($p.HasExited) {
        $err = Get-Content $errLog -Tail 30 -ErrorAction SilentlyContinue
        throw "gpu-gate 提前退出:`n$($err -join "`n")"
    }
    try {
        $r = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 2 -ErrorAction Stop
        if ($r.status -eq 'ok') {
            Write-Host "gpu-gate 已启动: http://127.0.0.1:$Port/ (PID: $($p.Id))" -ForegroundColor Green
            exit 0
        }
    } catch { }
}
throw "gpu-gate 在 7.5 秒内未响应 http://127.0.0.1:$Port/health"
