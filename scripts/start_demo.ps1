<#
.SYNOPSIS
    Starts the whole FaultProof AI demo with one command: the three demo systems (Docker), the recovery executor, the
    backend with the Chaos Lab switched on, the dashboard and real traffic for all three systems. Opens the dashboard.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\start_demo.ps1          # start (first run also installs)
    powershell -ExecutionPolicy Bypass -File scripts\start_demo.ps1 -Stop    # stop what it started (Docker keeps running)

.NOTES
    Needs Docker Desktop (running), Python 3.11 and Node.js LTS. Without an API key the agents use the mock LLM; for
    Gemini set LLM_PROVIDER, LLM_MODEL and LLM_API_KEY in .env. Logs: .demo\logs\. Process ids: .demo\pids.txt.
#>
param(
    [switch]$Stop,        # stop the processes this script started
    [switch]$NoBuild,     # do not rebuild the demo images (faster when nothing changed)
    [switch]$NoTraffic,   # do not start the traffic generators
    [switch]$NoBrowser    # do not open the dashboard
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Demo = Join-Path $Root '.demo'
$Logs = Join-Path $Demo 'logs'
$PidFile = Join-Path $Demo 'pids.txt'
$Python = Join-Path $Root 'backend\.venv\Scripts\python.exe'
$Compose = @('-f', 'compose.yaml', '-f', 'compose.chaos.yaml', '-f', 'compose.fileproc.yaml')

function Say([string]$Text, [string]$Color = 'Cyan') { Write-Host "[demo] $Text" -ForegroundColor $Color }

function Test-Url([string]$Url) {
    try { $null = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 3; return $true } catch { return $false }
}

function Wait-Url([string]$Url, [int]$Seconds, [string]$What) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        if (Test-Url $Url) { Say "$What is up ($Url)" 'Green'; return }
        Start-Sleep -Seconds 2
    }
    throw "$What did not answer at $Url within $Seconds s (logs: $Logs)"
}

# A line of .demo\pids.txt: "<pid> <start time> <name>". The start time tells our process apart from an unrelated one that got
# the same pid after a reboot or a crash, so a stale file never makes -Stop kill somebody else's program.
function Get-DemoProcesses {
    if (-not (Test-Path $PidFile)) { return @() }
    foreach ($line in Get-Content $PidFile) {
        $parts = $line -split ' ', 3
        if ($parts.Count -lt 3) { continue }
        $proc = Get-Process -Id ([int]$parts[0]) -ErrorAction SilentlyContinue
        $alive = $null -ne $proc -and $proc.StartTime.ToFileTimeUtc().ToString() -eq $parts[1]
        [pscustomobject]@{ Id = [int]$parts[0]; Name = $parts[2]; Alive = $alive }
    }
}

function Stop-Demo {
    if (-not (Test-Path $PidFile)) { Say 'nothing to stop (no .demo\pids.txt)'; return }
    foreach ($p in Get-DemoProcesses) {
        if ($p.Alive) {
            $null = & taskkill.exe /PID $p.Id /T /F 2>&1   # the whole tree (npm starts node, uvicorn may start workers)
            Say "stopped $($p.Name) (pid $($p.Id))"
        } else {
            Say "$($p.Name) was not running any more"
        }
    }
    Remove-Item $PidFile -Force
    Say 'Docker containers keep running; stop them with: docker compose -f compose.yaml -f compose.chaos.yaml -f compose.fileproc.yaml stop'
}

function Start-Part([string]$Name, [string]$Exe, [string[]]$Arguments) {
    $out = Join-Path $Logs "$Name.log"
    $err = Join-Path $Logs "$Name.err.log"
    $p = Start-Process -FilePath $Exe -ArgumentList $Arguments -WorkingDirectory $Root -WindowStyle Hidden `
        -RedirectStandardOutput $out -RedirectStandardError $err -PassThru
    Add-Content -Path $PidFile -Value "$($p.Id) $($p.StartTime.ToFileTimeUtc()) $Name"
    Say "started $Name (pid $($p.Id), log .demo\logs\$Name.log)"
}

function Find-Python311 {
    foreach ($candidate in @(@('py', '-3.11'), @('python'), @('python3'))) {
        $cmd = Get-Command $candidate[0] -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        $probe = @($candidate | Select-Object -Skip 1) + @('-c', 'import sys; print(sys.version_info[:2] == (3, 11))')
        try { $ok = & $cmd.Source @probe 2>$null } catch { continue }
        if ($ok -eq 'True') { return , @($cmd.Source) + @($candidate | Select-Object -Skip 1) }
    }
    $local = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python311\python.exe'
    if (Test-Path $local) { return , @($local) }
    throw 'Python 3.11 was not found. Install it from python.org (it must be 3.11) and run this script again.'
}

Set-Location $Root
if ($Stop) { Stop-Demo; return }

New-Item -ItemType Directory -Force -Path $Logs | Out-Null
if (Test-Path $PidFile) {
    if (@(Get-DemoProcesses | Where-Object { $_.Alive }).Count -gt 0) {
        throw 'The demo is running already. Stop it first: scripts\start_demo.ps1 -Stop'
    }
    Remove-Item $PidFile -Force   # left over from a reboot or a crash: none of its processes runs any more
    Say 'removed a stale .demo\pids.txt (its processes no longer run)'
}
foreach ($port in 8000, 8200, 5173) {
    if (Test-Url "http://127.0.0.1:$port/") { throw "Port $port is already in use. Stop whatever runs there first." }
}

# 1. Docker and the three demo systems
try { $null = & docker info 2>&1; if ($LASTEXITCODE -ne 0) { throw 'x' } } catch {
    throw 'Docker is not running. Start Docker Desktop, wait until it says "Engine running", then run this script again.'
}
Say 'starting the demo systems in Docker (the first run builds the images, a few minutes) ...'
$up = @('compose') + $Compose + @('up', '-d') + $(if ($NoBuild) { @() } else { @('--build') })
& docker @up
if ($LASTEXITCODE -ne 0) { throw 'docker compose up failed (see the output above)' }

# 2. Python environment and settings (first run only)
if (-not (Test-Path $Python)) {
    $py = Find-Python311
    Say "creating backend\.venv with $($py -join ' ') ..."
    $pyArgs = @($py | Select-Object -Skip 1) + @('-m', 'venv', 'backend\.venv')
    & $py[0] @pyArgs
    Say 'installing the Python packages (a few minutes) ...'
    & $Python -m pip install -q -r backend\requirements-dev.txt -r recovery-executor\requirements.txt
    if ($LASTEXITCODE -ne 0) { throw 'pip install failed (see the output above)' }
}
if (-not (Test-Path (Join-Path $Root '.env'))) {
    Copy-Item (Join-Path $Root '.env.example') (Join-Path $Root '.env')
    Say 'created .env from .env.example (mock LLM, no API key needed)'
}
if (-not (Test-Path (Join-Path $Root 'frontend\node_modules'))) {
    if (-not (Get-Command npm.cmd -ErrorAction SilentlyContinue)) { throw 'npm was not found. Install Node.js LTS and run this script again.' }
    Say 'installing the dashboard packages ...'
    & npm.cmd --prefix frontend install --no-audit --no-fund
    if ($LASTEXITCODE -ne 0) { throw 'npm install failed (see the output above)' }
}

# 3. Executor, backend, dashboard (the backend gets the executor and the Chaos Lab; the process environment wins over .env)
$env:FAULTPROOF_EXECUTOR_URL = 'http://127.0.0.1:8200'
$env:FAULTPROOF_CHAOS_LAB = '1'
if (Test-Url 'http://127.0.0.1:8474/version') { $env:FAULTPROOF_TOXIPROXY_URL = 'http://127.0.0.1:8474' }

Start-Part 'executor' $Python @('-m', 'uvicorn', 'executor.main:app', '--app-dir', 'recovery-executor', '--host', '127.0.0.1', '--port', '8200')
Wait-Url 'http://127.0.0.1:8200/health' 60 'recovery executor'
Start-Part 'backend' $Python @('-m', 'uvicorn', 'app.main:app', '--app-dir', 'backend', '--host', '127.0.0.1', '--port', '8000')
Wait-Url 'http://127.0.0.1:8000/api/health' 90 'backend'
Start-Part 'dashboard' 'npm.cmd' @('--prefix', 'frontend', 'run', 'dev')
Wait-Url 'http://localhost:5173/' 90 'dashboard'

# 4. Real traffic for all three systems (the monitoring judges real requests, not synthetic numbers)
if (-not $NoTraffic) {
    Wait-Url 'http://127.0.0.1:8100/checkout-test' 180 'commerce demo'
    Start-Part 'traffic-commerce' $Python @('scripts\traffic.py', '--rate', '5', '--workers', '4')
    Start-Part 'traffic-fileproc' $Python @('scripts\traffic.py', '--rate', '2', '--url', 'http://127.0.0.1:8400/files', '--json', '{}')
    Start-Part 'traffic-notification' $Python @('scripts\traffic.py', '--rate', '2', '--url', 'http://127.0.0.1:8300/notifications', '--json', '{}')
}

Say 'FaultProof AI is running: dashboard http://localhost:5173 , API http://127.0.0.1:8000/docs' 'Green'
Say 'Try it: Chaos Lab -> "Redis container stops" -> Start, or run: docker stop demo-redis'
Say 'The learned anomaly detection needs about an hour of healthy traffic before it judges (until then the dashboard says "learning").' 'Yellow'
Say 'Stop: powershell -ExecutionPolicy Bypass -File scripts\start_demo.ps1 -Stop'
if (-not $NoBrowser) { Start-Process 'http://localhost:5173' }
