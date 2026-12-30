<#
.SYNOPSIS
  Start a reproducible local four-role Dynamic Pricing demo against `uc4_collaboration_demo`.

.DESCRIPTION
  - Never modifies `.env`, `uc4`, `uc4_demo`, or `uc4_provenance_demo`.
  - Ensures PostgreSQL (`uc4-postgres`) is running and healthy.
  - Provisions `uc4_collaboration_demo` if absent (cloning `uc4_provenance_demo` if present,
    or creating a fresh DB + loading mockworld), applies pending migrations 001-025,
    and verifies schema, foreign keys, immutability triggers, and audit chain.
  - Starts FastAPI (`APP_ENV=development`, `AUTH_MODE=demo`) on http://127.0.0.1:8000
    and Vite (`VITE_AUTH_MODE=demo`) on http://localhost:5173 (no Entra ID required).

.EXAMPLE
  .\scripts\start_collaboration_demo.ps1
  .\scripts\start_collaboration_demo.ps1 -Stop
#>
param(
  [switch]$Stop,
  [switch]$KeepAlive,
  [int]$ApiPort = 8000,
  [int]$UiPort = 5173
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
New-Item -ItemType Directory -Force "$Root\logs" | Out-Null

function Step($n, $msg) { Write-Host "`n[$n] $msg" -ForegroundColor Cyan }
function Fail($msg) { Write-Host "`nSTOPPED: $msg" -ForegroundColor Red; exit 1 }

$ApiPidFile = "$Root\logs\collab-api.pid"
$UiPidFile = "$Root\logs\collab-vite.pid"

if ($Stop) {
  foreach ($pf in @($ApiPidFile, $UiPidFile)) {
    if (Test-Path $pf) {
      $procId = (Get-Content $pf -ErrorAction SilentlyContinue | Select-Object -First 1)
      if ($procId -match '^\d+$') {
        Stop-Process -Id ([int]$procId) -Force -ErrorAction SilentlyContinue
        Write-Host "Stopped PID $procId ($pf)"
      }
      Remove-Item $pf -Force -ErrorAction SilentlyContinue
    }
  }
  foreach ($p in @($ApiPort, $UiPort)) {
    Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue | ForEach-Object {
      Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue
      Write-Host "Stopped listener PID $($_.OwningProcess) on port $p"
    }
  }
  exit 0
}

Step 1 "Checking prerequisites"
$Py = "$Root\.venv\Scripts\python.exe"
if (-not (Test-Path $Py)) { Fail "Virtual environment python not found at $Py" }
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { Fail "Docker not found." }
docker info *> $null
if ($LASTEXITCODE -ne 0) { Fail "Docker Desktop is not running." }
if (-not (Get-Command npm.cmd -ErrorAction SilentlyContinue)) { Fail "npm.cmd not found (Node.js required)." }

Step 2 "Ensuring PostgreSQL 16 (uc4-postgres) is healthy"
$curHealth = (docker inspect -f "{{.State.Health.Status}}" uc4-postgres 2>$null)
if ($curHealth -ne "healthy") {
  docker inspect uc4-postgres *> $null
  if ($LASTEXITCODE -eq 0) {
    docker start uc4-postgres *> $null
    if ($LASTEXITCODE -ne 0) { Fail "docker start uc4-postgres failed" }
  } else {
    docker compose up -d
    if ($LASTEXITCODE -ne 0) { Fail "docker compose up failed" }
  }
}
$pgOk = $false
foreach ($i in 1..30) {
  $state = docker inspect -f "{{.State.Health.Status}}" uc4-postgres 2>$null
  if ($state -eq "healthy") { $pgOk = $true; break }
  Start-Sleep -Seconds 2
}
if (-not $pgOk) { Fail "PostgreSQL did not become healthy." }
Write-Host "  uc4-postgres healthy"

Step 3 "Provisioning and verifying uc4_collaboration_demo (migrations 001-025)"
$TargetDb = "uc4_collaboration_demo"
$exists = (docker exec uc4-postgres psql -U uc4 -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '$TargetDb'").Trim()
if ($exists -ne "1") {
  $provExists = (docker exec uc4-postgres psql -U uc4 -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = 'uc4_provenance_demo'").Trim()
  if ($provExists -eq "1") {
    Write-Host "  cloning uc4_provenance_demo -> $TargetDb"
    docker exec uc4-postgres psql -U uc4 -d postgres -c "CREATE DATABASE $TargetDb OWNER uc4 TEMPLATE uc4_provenance_demo;"
    if ($LASTEXITCODE -ne 0) { Fail "Failed to clone uc4_provenance_demo into $TargetDb (close active connections to uc4_provenance_demo first)." }
    $seedNeeded = $false
  } else {
    Write-Host "  creating fresh $TargetDb"
    docker exec uc4-postgres psql -U uc4 -d postgres -c "CREATE DATABASE $TargetDb OWNER uc4;"
    if ($LASTEXITCODE -ne 0) { Fail "Failed to create $TargetDb" }
    $seedNeeded = $true
  }
} else {
  $seedNeeded = $false
}

# Build target DB URL in process env without printing credentials
$DbUrl = & $Py -c "from sqlalchemy.engine import make_url; from infra.settings import get_settings; print(make_url(get_settings().database_url).set(database='$TargetDb').render_as_string(hide_password=False))"
if ($LASTEXITCODE -ne 0 -or -not $DbUrl) { Fail "Failed to construct target database URL." }

$env:APP_ENV = "development"
$env:AUTH_MODE = "demo"
$env:VITE_AUTH_MODE = "demo"
$env:DATABASE_URL = $DbUrl
$env:TEST_DATABASE_URL = $DbUrl

& $Py -m db.migrate
if ($LASTEXITCODE -ne 0) { Fail "Migration failed on $TargetDb" }
if ($seedNeeded) {
  & $Py -m mockworld.load
  if ($LASTEXITCODE -ne 0) { Fail "mockworld.load failed on $TargetDb" }
}
& $Py "$Root\scripts\ci_verify_db.py" --mode schema --expected-db $TargetDb --check-idempotent
if ($LASTEXITCODE -ne 0) { Fail "Schema/idempotency verification failed on $TargetDb" }

Step 4 "Starting FastAPI backend (http://127.0.0.1:$ApiPort) and Vite UI (http://localhost:$UiPort)"
$busyApi = Get-NetTCPConnection -LocalPort $ApiPort -State Listen -ErrorAction SilentlyContinue
if ($busyApi) { Fail "Port $ApiPort is already in use (PID $($busyApi[0].OwningProcess)). Stop existing server first." }
$busyUi = Get-NetTCPConnection -LocalPort $UiPort -State Listen -ErrorAction SilentlyContinue
if ($busyUi) { Fail "Port $UiPort is already in use (PID $($busyUi[0].OwningProcess)). Stop existing server first." }

$api = Start-Process -FilePath $Py -ArgumentList "-m", "uvicorn", "api.main:app", "--host", "127.0.0.1", "--port", "$ApiPort" `
  -WorkingDirectory $Root -RedirectStandardOutput "$Root\logs\collab-api.out.log" `
  -RedirectStandardError "$Root\logs\collab-api.err.log" -WindowStyle Hidden -PassThru
Set-Content -Path $ApiPidFile -Value $api.Id -Encoding ascii

if (-not (Test-Path "$Root\ui\cockpit\node_modules")) {
  Push-Location "$Root\ui\cockpit"; npm.cmd ci --no-audit --no-fund; Pop-Location
}
$ui = Start-Process -FilePath "npm.cmd" -ArgumentList "run", "dev", "--", "--port", "$UiPort", "--strictPort" `
  -WorkingDirectory "$Root\ui\cockpit" -RedirectStandardOutput "$Root\logs\collab-vite.out.log" `
  -RedirectStandardError "$Root\logs\collab-vite.err.log" -WindowStyle Hidden -PassThru
Set-Content -Path $UiPidFile -Value $ui.Id -Encoding ascii

$apiOk = $false
foreach ($i in 1..40) {
  try {
    $h = Invoke-RestMethod "http://127.0.0.1:$ApiPort/api/health" -TimeoutSec 2
    $r = Invoke-RestMethod "http://127.0.0.1:$ApiPort/api/ready" -TimeoutSec 2
    $cfg = Invoke-RestMethod "http://127.0.0.1:$ApiPort/api/auth/config" -TimeoutSec 2
    if ($h.status -eq "ok" -and $r.database -eq "ok" -and $cfg.auth_mode -eq "demo") { $apiOk = $true; break }
  } catch { Start-Sleep -Seconds 1 }
}
if (-not $apiOk) { Fail "FastAPI failed health/auth check. Inspect logs\collab-api.err.log" }

$uiOk = $false
foreach ($i in 1..30) {
  try {
    $resp = Invoke-WebRequest -UseBasicParsing "http://localhost:$UiPort" -TimeoutSec 2
    if ($resp.StatusCode -eq 200) { $uiOk = $true; break }
  } catch { Start-Sleep -Seconds 1 }
}
if (-not $uiOk) { Fail "Vite UI failed check. Inspect logs\collab-vite.err.log" }

Write-Host @"

  Four-role local demo is ready (AUTH_MODE=demo, DB=$TargetDb):
    UI (Decisions):       http://localhost:$UiPort/#/decisions
    UI (My Submissions):  http://localhost:$UiPort/#/submissions
    UI (Review Queue):    http://localhost:$UiPort/#/review-queue
    UI (Team Review):     http://localhost:$UiPort/#/team-review
    API Health:           http://127.0.0.1:$ApiPort/api/health

  Stop both servers:      .\scripts\start_collaboration_demo.ps1 -Stop
"@ -ForegroundColor Green

if ($KeepAlive) {
  Write-Host "KeepAlive enabled; waiting on FastAPI (PID $($api.Id))..." -ForegroundColor DarkGray
  Wait-Process -Id $api.Id
}
