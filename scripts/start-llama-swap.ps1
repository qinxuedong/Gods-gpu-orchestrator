# 启动 llama-swap v286 底座（默认后台监听 127.0.0.1:9001）
param(
    [string]$Listen = '127.0.0.1:9001',
    [switch]$Foreground
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$exe = Join-Path $root 'bin\llama-swap-v286\llama-swap.exe'
$localCfg = Join-Path $root '.local\configs\llama-swap.yaml'
$cfg = if (Test-Path $localCfg) { $localCfg } else { Join-Path $root 'configs\llama-swap.yaml' }
$logDir = Join-Path $root 'logs'
$outLog = Join-Path $logDir 'llama-swap.out.log'
$errLog = Join-Path $logDir 'llama-swap.err.log'
$pidFile = Join-Path $logDir 'llama-swap.pid'

if (-not (Test-Path $exe)) {
    Write-Host "未检测到 llama-swap 底座，正在自动从本仓库 Release 安装并校验..." -ForegroundColor Yellow
    & (Join-Path $PSScriptRoot 'install-llama-swap.ps1')
}
if (-not (Test-Path $exe)) { throw "未找到 llama-swap 可执行文件: $exe" }
if (-not (Test-Path $cfg)) { throw "未找到配置文件: $cfg" }
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

# 先检查是否已有运行实例
if (Test-Path $pidFile) {
    $oldPid = (Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1).Trim()
    if ($oldPid -match '^\d+$' -and (Get-Process -Id ([int]$oldPid) -ErrorAction SilentlyContinue)) {
        Write-Host "llama-swap 已在运行 (PID: $oldPid)" -ForegroundColor Yellow
        exit 0
    }
}

# 启动前先做配置校验，避免带错拉起
& $exe -config $cfg -validate
if ($LASTEXITCODE -ne 0) { throw "llama-swap 配置校验失败 (exit=$LASTEXITCODE)" }

if ($Foreground) {
    Set-Location $root
    & $exe -config $cfg -listen $Listen -watch-config
    exit $LASTEXITCODE
}

# 简单日志轮转
foreach ($f in @($outLog, $errLog)) {
    if ((Test-Path $f) -and ((Get-Item $f).Length -gt 20MB)) {
        Move-Item $f ($f + '.old') -Force
    }
}

$p = Start-Process -FilePath $exe `
    -ArgumentList '-config', "`"$cfg`"", '-listen', $Listen, '-watch-config' `
    -WorkingDirectory $root `
    -RedirectStandardOutput $outLog `
    -RedirectStandardError $errLog `
    -WindowStyle Hidden `
    -PassThru

$p.Id | Set-Content -Path $pidFile -Encoding ascii

# 等待端口就绪
$port = [int](($Listen -split ':')[-1])
$ready = $false
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Milliseconds 300
    if ($p.HasExited) {
        $err = Get-Content $errLog -Tail 30 -ErrorAction SilentlyContinue
        throw "llama-swap 提前退出 (code=$($p.ExitCode)):`n$($err -join "`n")"
    }
    try {
        $r = Invoke-WebRequest -Uri "http://127.0.0.1:$port/health" -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
        if ($r.StatusCode -eq 200) { $ready = $true; break }
    } catch { }
}

if (-not $ready) {
    throw "llama-swap 在 9 秒内未响应 http://127.0.0.1:$port/health"
}

Write-Host "llama-swap v286 已启动: http://$Listen (PID: $($p.Id))" -ForegroundColor Green
