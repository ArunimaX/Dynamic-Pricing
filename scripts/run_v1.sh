#!/usr/bin/env bash
# Runs MVP v1 end to end (Git Bash on Windows, macOS, Linux):
#   PostgreSQL (Docker) -> migrations -> mock world -> Competitive agent -> API.
# Then prints the command to start the UI.
#
# Usage (from the repo root):
#   ./scripts/run_v1.sh           # keep existing decisions/audit, reload data, rerun agent
#   ./scripts/run_v1.sh --fresh   # wipe the database first (clean demo)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
mkdir -p logs
API_PORT="${API_PORT:-8000}"
FRESH=""
[[ "${1:-}" == "--fresh" ]] && FRESH="--reset"

step() { printf '\n\033[36m[%s] %s\033[0m\n' "$1" "$2"; }
fail() { printf '\n\033[31mSTOPPED: %s\033[0m\n' "$1"; exit 1; }

# Docker Desktop on Windows is not on Git Bash's PATH by default
[[ -d "/c/Program Files/Docker/Docker/resources/bin" ]] && export PATH="$PATH:/c/Program Files/Docker/Docker/resources/bin"

step 1 "Checking prerequisites"
if [[ -x .venv/Scripts/python.exe ]]; then PY=.venv/Scripts/python.exe
elif [[ -x .venv/bin/python ]]; then PY=.venv/bin/python
else
  echo "  creating .venv"
  (py -3.12 -m venv .venv 2>/dev/null || python3.12 -m venv .venv) || fail "Python 3.12 not found"
  [[ -x .venv/Scripts/python.exe ]] && PY=.venv/Scripts/python.exe || PY=.venv/bin/python
fi
"$PY" -m pip install -q -r requirements.txt || fail "pip install failed"
command -v docker >/dev/null || fail "Docker not found. Install Docker Desktop and open it once."
docker info >/dev/null 2>&1 || fail "Docker Desktop is not running. Open it, wait for 'Engine running', rerun."
[[ -f .env ]] || { cp .env.example .env; echo "  created .env from .env.example"; }

step 2 "Starting PostgreSQL 16 (Docker, port 5433)"
docker compose up -d || fail "docker compose up failed"
for _ in $(seq 1 30); do
  [[ "$(docker inspect -f '{{.State.Health.Status}}' uc4-postgres 2>/dev/null)" == "healthy" ]] && break
  sleep 2
done
[[ "$(docker inspect -f '{{.State.Health.Status}}' uc4-postgres)" == "healthy" ]] || fail "PostgreSQL not healthy: docker compose logs postgres"
echo "  postgres healthy"

step 3 "Applying migrations ${FRESH:+(fresh: dropping app schemas first)}"
"$PY" -m db.migrate $FRESH || fail "migration failed"

step 4 "Generating + loading the mock world (seed 42)"
"$PY" -m mockworld.load || fail "mock world load failed"

step 5 "Running the Competitive agent"
"$PY" -m agents.competitive || fail "agent failed"

step 6 "Starting the API on http://localhost:$API_PORT"
if curl -sf "http://127.0.0.1:$API_PORT/api/health" >/dev/null; then
  echo "  API already running"
else
  nohup "$PY" -m uvicorn api.main:app --port "$API_PORT" > logs/api.log 2>&1 &
  echo $! > logs/api.pid
fi
for _ in $(seq 1 20); do
  curl -sf "http://127.0.0.1:$API_PORT/api/health" >/dev/null && break
  sleep 1
done
HEALTH="$(curl -sf "http://127.0.0.1:$API_PORT/api/health")" || fail "API did not start: see logs/api.log"
echo "  API ok: $HEALTH"

step 7 "UI"
NPM=npm; command -v npm.cmd >/dev/null && NPM=npm.cmd
[[ -d ui/cockpit/node_modules ]] || (cd ui/cockpit && "$NPM" install --no-fund --no-audit)
cat <<EOF

  Everything is up. In a NEW terminal run:

      cd ui/cockpit && $NPM run dev

  then open http://localhost:5173

  API docs:  http://localhost:$API_PORT/docs
  Stop API:  kill \$(cat logs/api.pid)
  Stop DB:   docker compose stop
EOF
