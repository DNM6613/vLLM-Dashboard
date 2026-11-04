[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
chcp 65001 > $null

Write-Host "========================================"
Write-Host "  vLLM-Dashboard"
Write-Host "========================================"

$envFile = Join-Path $PSScriptRoot ".env"
$apiHost = "0.0.0.0"
$apiPort = 5174
# Audit 2026-11-04 D-34 extension: the dev/native uvicorn path used to BYPASS
# main()'s open-auth fail-fast (zero signal, keyless start). Enforce the SAME
# explicit confirmation here, reading the key/confirm exactly the way the
# backend does (env vars win over .env — settings.py env_file=".env").
$apiKey = if ($env:VLLM_DASHBOARD_API_KEY) { $env:VLLM_DASHBOARD_API_KEY } elseif ($env:API_KEY) { $env:API_KEY } else { $null }
$allowOpenAuth = $env:DEPLOY_ALLOW_OPEN_AUTH
if (Test-Path $envFile) {
    Get-Content $envFile | ForEach-Object {
        if ($_ -match '^\s*API_HOST\s*=\s*(.+)\s*$') { $apiHost = $matches[1].Trim() }
        elseif ($_ -match '^\s*API_PORT\s*=\s*(\d+)\s*$') { $apiPort = [int]$matches[1] }
        elseif ($null -eq $apiKey -and $_ -match '^\s*(VLLM_DASHBOARD_API_KEY|API_KEY)\s*=\s*(.+)\s*$') { $apiKey = $matches[2].Trim().Trim('"') }
        elseif ([string]::IsNullOrEmpty($allowOpenAuth) -and $_ -match '^\s*DEPLOY_ALLOW_OPEN_AUTH\s*=\s*(.+)\s*$') { $allowOpenAuth = $matches[1].Trim().Trim('"') }
    }
}
if (-not $apiKey -and $allowOpenAuth -ne '1') {
    Write-Host "========================================" -ForegroundColor Red
    Write-Host '  REFUSING TO START: no API key and DEPLOY_ALLOW_OPEN_AUTH is not "1"' -ForegroundColor Red
    Write-Host "  (audit 2026-11-04 D-34 extension — the dev/native path used to start" -ForegroundColor Red
    Write-Host "   keyless with zero signal; the production path already enforces this)" -ForegroundColor Red
    Write-Host "  Two ways out:" -ForegroundColor Yellow
    Write-Host "   1) set a key:         API_KEY=<key>            in .env (recommended)" -ForegroundColor Yellow
    Write-Host "   2) confirm open auth: DEPLOY_ALLOW_OPEN_AUTH=1 in .env (trusted intranet only)" -ForegroundColor Yellow
    Write-Host "========================================" -ForegroundColor Red
    exit 1
}
if (-not $apiKey) {
    Write-Host "  WARNING: starting WITHOUT an API key — DEPLOY_ALLOW_OPEN_AUTH=1 confirms open auth (audit 2026-11-04 D-34)" -ForegroundColor Yellow
}

$pythonExe = "python"
$venvPython = Join-Path $PSScriptRoot "venv\Scripts\python.exe"
if (Test-Path $venvPython) { $pythonExe = $venvPython }

# A process on our ports is only ours if its command line matches the
# dashboard backend (uvicorn backend.main:app) or a vite dev server under
# this project directory. Anything else is left untouched.
function Test-IsDashboardProc([int]$procId) {
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId = $procId" -ErrorAction SilentlyContinue
    if (-not $proc) { return $false }
    $cmd = [string]$proc.CommandLine
    # Third fallback mirrors start.sh's is_ours (audit 2026-10-20 P3-13):
    # a vite dev server whose command line carries the project directory
    # name (covers launches started from a different cwd).
    return ($cmd -like '*backend.main:app*') -or ($cmd -like '*' + $PSScriptRoot + '*vite*') -or ($cmd -like '*vLLM-Dashboard*vite*')
}

Write-Host ""
Write-Host "Cleaning up old vLLM-Dashboard processes..."
Write-Host "  (only processes whose command line matches this project are killed; other services on these ports are left running)"
foreach ($port in @($apiPort, 5173)) {
    $oldProcs = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique
    foreach ($oldPid in $oldProcs) {
        if (Test-IsDashboardProc $oldPid) {
            Stop-Process -Id $oldPid -Force -ErrorAction SilentlyContinue
            Write-Host "  Killed PID $oldPid (port $port)"
        } else {
            Write-Host "  Skipping PID $oldPid (port $port): not a vLLM-Dashboard process"
        }
    }
}
Start-Sleep -Milliseconds 500

Write-Host ""
Write-Host "[1/2] Backend (port $apiPort)..."
$uvicornArgs = @("-m", "uvicorn", "backend.main:app", "--host", $apiHost, "--port", $apiPort)
if ($env:VLLM_DASHBOARD_DEV -eq "1") {
    $uvicornArgs += "--reload"
    Write-Host "  (dev mode: --reload enabled)"
}
$backend = Start-Process -FilePath $pythonExe -ArgumentList $uvicornArgs -PassThru -WindowStyle Normal
Write-Host "  PID: $($backend.Id)"

Write-Host "  Waiting..." -NoNewline
$ready = $false
$deadline = (Get-Date).AddSeconds(20)
while ((Get-Date) -lt $deadline) {
    if ($backend.HasExited) {
        Write-Host ""
        Write-Host "  Backend process exited unexpectedly (exit code: $($backend.ExitCode))" -ForegroundColor Red
        break
    }
    try {
        $tcp = New-Object System.Net.Sockets.TcpClient
        $tcp.Connect("127.0.0.1", $apiPort)
        if ($tcp.Connected) { $ready = $true; $tcp.Close(); break }
        $tcp.Close()
    } catch {}
    Start-Sleep -Milliseconds 500
    Write-Host "." -NoNewline
}
Write-Host ""
if ($ready) { Write-Host "  OK" } else { Write-Host "  Timeout, continue anyway" }

Write-Host ""
Write-Host "[2/2] Frontend (port 5173)..."
$npmCmd = Get-Command npm -ErrorAction SilentlyContinue
if (-not $npmCmd) {
    Write-Host "  ERROR: npm not found on PATH. Install Node.js 18+ first: https://nodejs.org/" -ForegroundColor Red
    Write-Host "  Frontend will not start (backend on port $apiPort keeps running). Re-run this script after installing Node.js" -ForegroundColor Red
    exit 1
}
# Audit 2026-11-04 D-45: node_modules that is STALE (package-lock.json
# newer than the install — a dependency update) used to be skipped, causing
# runtime "Cannot find module". `npm ci` (never rewrites the lock — unlike
# the old `npm install`, which was a lock-drift source) runs when
# node_modules is missing OR the lock file is newer than it.
$nodeModulesDir = Join-Path $PSScriptRoot "frontend\node_modules"
$lockFile = Join-Path $PSScriptRoot "frontend\package-lock.json"
$stale = $false
if (Test-Path $lockFile -and (Test-Path $nodeModulesDir)) {
    $stale = ((Get-Item $lockFile).LastWriteTimeUtc -gt (Get-Item $nodeModulesDir).LastWriteTimeUtc)
}
if (-not (Test-Path $nodeModulesDir)) {
    Write-Host "  frontend\node_modules not found, running npm ci first..." -ForegroundColor Yellow
    Push-Location (Join-Path $PSScriptRoot "frontend")
    npm ci
    Pop-Location
    if ($LASTEXITCODE -ne 0) {
        Write-Host "  ERROR: npm ci failed, frontend cannot start" -ForegroundColor Red
        exit 1
    }
    Write-Host "  npm ci done"
} elseif ($stale) {
    Write-Host "  package-lock.json is newer than node_modules — reinstalling (npm ci)..." -ForegroundColor Yellow
    Push-Location (Join-Path $PSScriptRoot "frontend")
    npm ci
    Pop-Location
    if ($LASTEXITCODE -ne 0) {
        Write-Host "  ERROR: npm ci failed, frontend cannot start" -ForegroundColor Red
        exit 1
    }
    Write-Host "  npm ci done (dependencies changed since last install)"
} else {
    Write-Host "  frontend\node_modules up to date (skipping install)" -ForegroundColor Yellow
}
Push-Location (Join-Path $PSScriptRoot "frontend")
$frontend = Start-Process -FilePath "cmd" -ArgumentList "/c", "npm run dev" -PassThru -WindowStyle Normal
Pop-Location
Write-Host "  PID: $($frontend.Id)"

Write-Host ""
Write-Host "========================================"
Write-Host "  Started"
Write-Host "========================================"
Write-Host ""
Write-Host "  Backend:  http://localhost:$apiPort"
Write-Host "  Frontend: http://localhost:5173"
Write-Host "  API Docs: http://localhost:$apiPort/docs"
Write-Host ""
Write-Host "  Press any key to stop all services..."

$null = $Host.UI.RawUI.ReadKey("NoEcho,IncludeKeyDown")

Write-Host ""
Write-Host "Stopping..."

function Stop-ProcessTree($processId) {
    if (-not $processId) { return }
    try {
        $proc = Get-Process -Id $processId -ErrorAction Stop
        $children = Get-CimInstance Win32_Process | Where-Object { $_.ParentProcessId -eq $processId }
        foreach ($child in $children) {
            Stop-ProcessTree $child.ProcessId
        }
        Stop-Process -Id $processId -Force -ErrorAction SilentlyContinue
        Write-Host "  Stopped PID $processId"
    } catch {
    }
}

Stop-ProcessTree $backend.Id

if ($frontend.Id) {
    try {
        $cmdProc = Get-Process -Id $frontend.Id -ErrorAction Stop
        $npmChildren = Get-CimInstance Win32_Process | Where-Object { $_.ParentProcessId -eq $frontend.Id }
        foreach ($npmChild in $npmChildren) {
            Stop-ProcessTree $npmChild.ProcessId
        }
        Stop-Process -Id $frontend.Id -Force -ErrorAction SilentlyContinue
        Write-Host "  Stopped frontend PID $($frontend.Id)"
    } catch {}
    try {
        $portProcs = Get-NetTCPConnection -LocalPort 5173 -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique
        foreach ($procId in $portProcs) {
            if (Test-IsDashboardProc $procId) {
                Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
                Write-Host "  Stopped node PID $procId (port 5173)"
            } else {
                Write-Host "  Skipping PID $procId (port 5173): not a vLLM-Dashboard process"
            }
        }
    } catch {}
}

Write-Host "Stopped"
