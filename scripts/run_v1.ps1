<#
  Runs MVP v1 end to end on Windows:
    PostgreSQL (Docker) -> migrations -> mock world -> Competitive agent -> API.
  Then prints the command to start the UI.

  Usage (from the repo root, in PowerShell):
    .\scripts\run_v1.ps1            # keep existing decisions/audit, reload data, rerun agent
    .\scripts\run_v1.ps1 -Fresh     # wipe the database first (clean demo)

  If PowerShell refuses to run scripts:  powershell -ExecutionPolicy Bypass -File .\scripts\run_v1.ps1
#>
param([switch]$Fresh, [int]$ApiPort = 8000)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
New-Item -ItemType Directory -Force "$Root\logs" | Out-Null

function Step($n, $msg) { Write-Host "`n[$n] $msg" -ForegroundColor Cyan }
function Fail($msg) { Write-Host "`nSTOPPED: $msg" -ForegroundColor Red; exit 1 }

# Pick up tools installed after this window was opened (Docker, Python, Node)
$env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")

Step 1 "Checking prerequisites"
$Py = "$Root\.venv\Scripts\python.exe"
if (-not (Test-Path $Py)) {
    Write-Host "  creating .venv with Python 3.12"
    py -3.12 -m venv .venv
    if ($LASTEXITCODE -ne 0) { Fail "Python 3.12 not found. Install it: winget install -e --id Python.Python.3.12" }
}
& $Py -m pip install -q -r requirements.txt
if ($LASTEXITCODE -ne 0) { Fail "pip install failed (see output above)" }
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { Fail "Docker not found. Install Docker Desktop and open it once." }
docker info *> $null
if ($LASTEXITCODE -ne 0) { Fail "Docker Desktop is not running. Open Docker Desktop, wait for 'Engine running', then rerun." }
if (-not (Test-Path "$Root\.env")) { Copy-Item "$Root\.env.example" "$Root\.env"; Write-Host "  created .env from .env.example" }

Step 2 "Starting PostgreSQL 16 (Docker, port 5433)"
docker compose up -d
if ($LASTEXITCODE -ne 0) { Fail "docker compose up failed" }
$ok = $false
foreach ($i in 1..30) {
    $state = docker inspect -f "{{.State.Health.Status}}" uc4-postgres 2>$null
    if ($state -eq "healthy") { $ok = $true; break }
    Start-Sleep -Seconds 2
}
if (-not $ok) { Fail "PostgreSQL did not become healthy. Check: docker compose logs postgres" }
Write-Host "  postgres healthy"

Step 3 "Applying migrations$(if ($Fresh) { ' (fresh: dropping app schemas first)' })"
if ($Fresh) { & $Py -m db.migrate --reset } else { & $Py -m db.migrate }
if ($LASTEXITCODE -ne 0) { Fail "migration failed" }

Step 4 "Generating + loading the mock world (seed 42)"
& $Py -m mockworld.load
if ($LASTEXITCODE -ne 0) { Fail "mock world load failed" }

Step 5 "Running the Competitive agent"
& $Py -m agents.competitive
if ($LASTEXITCODE -ne 0) { Fail "agent failed" }

Step 6 "Starting the API on http://localhost:$ApiPort"
$busy = Get-NetTCPConnection -LocalPort $ApiPort -State Listen -ErrorAction SilentlyContinue
if ($busy) {
    Write-Host "  port $ApiPort already in use (PID $($busy[0].OwningProcess)); assuming the API is already running" -ForegroundColor Yellow
} else {
    $api = Start-Process -FilePath $Py -ArgumentList "-m", "uvicorn", "api.main:app", "--port", "$ApiPort" `
        -WorkingDirectory $Root -RedirectStandardOutput "$Root\logs\api.out.log" `
        -RedirectStandardError "$Root\logs\api.err.log" -WindowStyle Hidden -PassThru
    Set-Content -Path "$Root\logs\api.pid" -Value $api.Id -Encoding ascii
}
$health = $null
$ready = $null
foreach ($i in 1..40) {
    try {
        $health = Invoke-RestMethod "http://127.0.0.1:$ApiPort/api/health" -TimeoutSec 3
        $ready = Invoke-RestMethod "http://127.0.0.1:$ApiPort/api/ready" -TimeoutSec 3
        if ($health.status -eq "ok" -and $ready.status -eq "ok") { break }
    } catch { Start-Sleep -Seconds 1 }
}
if (-not $health -or -not $ready -or $ready.status -ne "ok") { Fail "API did not start. See logs\api.err.log" }
Write-Host "  API ok: liveness=$($health.status), database=$($ready.database)"

Step 7 "UI"
if (-not (Test-Path "$Root\ui\cockpit\node_modules")) {
    Write-Host "  installing UI packages (first run only)"
    Push-Location "$Root\ui\cockpit"; npm.cmd install --no-fund --no-audit; Pop-Location
}
Write-Host @"

  Everything is up. Open a NEW terminal and run:

      cd ui\cockpit
      npm.cmd run dev

  then open http://localhost:5173

  API docs:   http://localhost:$ApiPort/docs
  Stop API:   Stop-Process -Id (Get-Content logs\api.pid)
  Stop DB:    docker compose stop
"@ -ForegroundColor Green
