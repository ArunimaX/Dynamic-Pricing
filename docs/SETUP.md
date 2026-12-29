# Setup: Run Dynamic Pricing (UC4) Locally

This guide covers Windows 11, macOS, and Linux local setup.

> **MVP v1 vs Phase 5.1:** `scripts/run_v1.ps1` and `scripts/run_v1.sh` start the **original Competitive-only MVP v1 demo**. Follow Section 3 below to run the complete **Phase 5.1 five-agent system**.

## 1. Install once

| Tool | Why | Windows | Linux / macOS | Check |
|---|---|---|---|---|
| Git | Version control | `winget install -e --id Git.Git` | `apt/brew install git` | `git --version` |
| Python **3.12** | Backend, agents, tests | `winget install -e --id Python.Python.3.12` | `pyenv` / `apt` / `brew` | `python --version` |
| Docker | PostgreSQL 16 container | `winget install -e --id Docker.DockerDesktop` | Docker Engine / Desktop | `docker info` |
| Node.js 22+ (CI: 24) | React/TypeScript cockpit | `winget install -e --id OpenJS.NodeJS.LTS` | `nvm` / NodeSource / `brew` | `node --version` |
| Ollama *(optional)* | Local LLM explanations | `winget install -e --id Ollama.Ollama` | `ollama.com/download` | `ollama list` |

> **Low-RAM laptops (8 GB or less):** create `C:\Users\<you>\.wslconfig` with `[wsl2]` / `memory=3GB` / `processors=4` / `swap=4GB`, then run `wsl --shutdown`.
>
> **Ollama is optional.** With `LLM_ENABLED=false` (CI default), every explanation uses the deterministic template.

## 2. Original MVP v1 quickstart (Competitive-only)

**Windows (PowerShell):**
```powershell
.\scripts\run_v1.ps1 -Fresh      # clean demo
.\scripts\run_v1.ps1             # keep existing decisions
```

**macOS / Linux / Git Bash:**
```bash
./scripts/run_v1.sh --fresh
```

## 3. Full Phase 5.1 five-agent manual setup

From the repository root:

```bash
# Python environment & config
python3.12 -m venv .venv
source .venv/bin/activate                 # Windows: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env                      # Windows: Copy-Item .env.example .env

# PostgreSQL 16 on port 5433, migrations 001-031, synthetic world
docker compose up -d
python -m db.migrate
python -m mockworld.load

# Run all five agents
python -m agents.competitive
python -m agents.inventory
python -m agents.commodity
python -m agents.promotion
python -m agents.commercial

# Start FastAPI (http://localhost:8000/docs)
python -m uvicorn api.main:app --reload --port 8000
```

In a **new** terminal, start the cockpit (http://localhost:5173):

```bash
cd ui/cockpit
npm ci --no-audit --no-fund
npm run dev                               # Windows PowerShell: npm.cmd run dev
```

## 4. Tests & Strict Database Mode

```bash
# Optional local skip if PG16 is not running:
python -m pytest

# Strict mode (required in CI/release acceptance — fails if PG16 is unreachable):
UC4_REQUIRE_TEST_DB=1 python -m pytest --cov=agents --cov=api --cov=contracts --cov=db --cov=engines --cov=infra --cov=policy --cov-branch

# Frontend checks:
cd ui/cockpit
npm run test:unit
npm run typecheck
npm run build
npm run test:e2e
```

Integration tests use a separate `uc4_test` database so demo data in `uc4` is untouched.

## 5. Checks against the TCS UC4 rules

| Rule | How to check | Expected |
|---|---|---|
| **UI talks only to API** | Inspect `ui/cockpit/src/*` for `5433` / `psycopg` | No matches; all calls go through `/api/*` |
| **Append-only audit chain** | `docker exec uc4-postgres psql -U uc4 -d uc4 -c "DELETE FROM audit.log"` | `ERROR: audit.log is append-only` |
| **No mockworld imports in core** | `pytest tests/architecture` | Pass |
| **Estimates labelled** | Inspect `recs.impact.kind` and UI badges | `ESTIMATE` only |
| **No auto-execution** | Inspect recommendation & approval `execution_status` | `DISABLED_NO_COMMERCIAL_ACTION_EXECUTED` / `DISABLED_NO_PROMOTION_EXECUTED` |

## 6. Common problems

| Symptom | Fix |
|---|---|
| `Docker Desktop is not running` | Open Docker Desktop and wait for "Engine running" |
| `node` does nothing in PowerShell | Use `node.exe` / `npm.cmd` (or Python runners using `scripts/cli_resolve.py`) |
| UI shows "API offline" | Start uvicorn as in Section 3; check `logs/api.err.log` |
| Port 8000 already in use | Stop the prior PID or choose another port |
| Agent prints `llm: Ollama not reachable` | Expected without Ollama; set `LLM_ENABLED=false` for quiet template mode |

## 7. Connecting with a SQL client

Host `localhost`, port `5433`, database `uc4`, user `uc4`, password `uc4_local_dev` (local dev only). See [../sql-cheatsheet.md](sql-cheatsheet.md) and [phase-5-1/runbook.md](phase-5-1/runbook.md).
