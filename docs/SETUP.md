# Setup: run MVP v1 on your laptop

The setup takes about 15 minutes the first time and 1 minute after that. It is written for Windows 11, and works the same on macOS and Linux with the `.sh` script.

## 1. Install once

| Tool | Why | Install (Windows) | Check |
|---|---|---|---|
| Git | version control | `winget install -e --id Git.Git` | `git --version` |
| Python **3.12** | backend, agent, tests | `winget install -e --id Python.Python.3.12` | `py -3.12 --version` |
| Docker Desktop (WSL2) | runs PostgreSQL in a container | `winget install -e --id Docker.DockerDesktop`, then open it once | `docker info` |
| Node.js 22+ | builds the React UI | `winget install -e --id OpenJS.NodeJS.LTS` | `node.exe --version` |
| Ollama *(optional)* | local LLM for nicer explanations | `winget install -e --id Ollama.Ollama` (approve the admin prompt), then `ollama pull gemma3:1b` | `ollama list` |

> **Low-RAM laptops (8 GB or less):** create `C:\Users\<you>\.wslconfig` with
> `[wsl2]` / `memory=3GB` / `processors=4` / `swap=4GB`, then run `wsl --shutdown`.
> Docker then uses at most 3 GB of RAM.
>
> **Ollama is optional.** Without it, every explanation comes from a template and the cockpit labels it "Template". Nothing breaks.

## 2. Run everything (one command)

From the repo root, in PowerShell:

```powershell
.\scripts\run_v1.ps1 -Fresh      # first time, or for a clean demo
.\scripts\run_v1.ps1             # later: keeps decisions, reloads data, reruns the agent
```

In Git Bash, macOS or Linux, run `./scripts/run_v1.sh --fresh` instead.

If PowerShell blocks scripts, run:
`powershell -ExecutionPolicy Bypass -File .\scripts\run_v1.ps1 -Fresh`

The script runs these steps in order, and stops with a clear message if one fails:

1. Creates `.venv` if it's missing, then installs `requirements.txt`. If `.env` is missing, it copies it from `.env.example`.
2. Starts PostgreSQL 16 in Docker on **port 5433**. Port 5433 avoids clashing with any PostgreSQL already on 5432.
3. Applies the SQL migrations in `db/migrations/`. With `-Fresh` it drops the app schemas first.
4. Generates the mock world (seed 42) and loads it.
5. Runs the Competitive agent for the latest data date.
6. Starts the API on http://localhost:8000. Its process ID goes in `logs/api.pid` and its output in `logs/`.
7. Prints the command that starts the UI.

Then, in a **new** terminal:

```powershell
cd ui\cockpit
npm.cmd run dev          # open http://localhost:5173
```

## 3. Doing each step by hand (useful when debugging)

```powershell
docker compose up -d                              # database
.\.venv\Scripts\python.exe -m db.migrate          # schemas + tables (--reset to wipe)
.\.venv\Scripts\python.exe -m mockworld.load      # 20 SKUs, 3 stores, 2 competitors, 8 weeks
.\.venv\Scripts\python.exe -m agents.competitive  # writes recommendations (--as-of 2026-11-25, --show-graph)
.\.venv\Scripts\python.exe -m uvicorn api.main:app --reload --port 8000
cd ui\cockpit; npm.cmd install; npm.cmd run dev
```

Run the tests with `.\.venv\Scripts\python.exe -m pytest`. They use a separate `uc4_test` database, so they never touch the demo data.

## 4. Checks against the TCS MVP rules

| Rule | How to check | Expected |
|---|---|---|
| **MVP-1**: the UI talks only to the API | `Select-String -Path ui\cockpit\src\* -Pattern "5433","psycopg"` | no matches. All calls go through `ui/cockpit/src/api.ts` to `/api/*` |
| **MVP-2**: approvals and audit are stored in PostgreSQL | approve one item in the UI, then open **History** | a new "approved" entry with your reason, and "Record intact" at the top |
| | `docker exec uc4-postgres psql -U uc4 -d uc4 -c "DELETE FROM audit.log"` | `ERROR: audit.log is append-only` |
| **MVP-3**: calculations are tested | `.\.venv\Scripts\python.exe -m pytest --cov=engines --cov-branch` | all pass. `engines/competitive.py` is at or above 90% |
| **MVP-5**: only external inputs are mocked | `pytest tests/architecture` | pass: no core package imports `mockworld`. Every fact row has `source = 'mock-world'` |
| **MVP-6**: estimates are labelled | `psql ... -c "SELECT kind, count(*) FROM recs.impact GROUP BY kind"` | only `ESTIMATE`. The UI shows a dashed **Estimate** tag and a dashed "8 in 10 outcomes" range on every profit bar |

## 5. Common problems

| Symptom | Fix |
|---|---|
| `Docker Desktop is not running` | Open Docker Desktop and wait for "Engine running" |
| `docker: command not found` in Git Bash | `export PATH="$PATH:/c/Program Files/Docker/Docker/resources/bin"` |
| `node` does nothing in PowerShell | Use `node.exe` / `npm.cmd`. A stray 0-byte `C:\Windows\System32\node` file shadows the real one |
| UI shows "API offline" | The API isn't running: rerun the script, or start uvicorn as in step 3. Check `logs\api.err.log` |
| Port 8000 already in use | `Stop-Process -Id (Get-Content logs\api.pid)` or run with `-ApiPort 8001` (then change `vite.config.ts`) |
| Agent prints `llm: Ollama not reachable` | Expected if Ollama isn't installed. Explanations use the template |
| Agent says `emitted=0 duplicates_skipped=10` | Expected on a rerun for the same day (idempotency). Use `-Fresh` for a clean slate |

## 6. Connecting with a SQL client

Use DBeaver or psql with host `localhost`, port `5433`, database `uc4`, user `uc4`, and password `uc4_local_dev` (local dev only). See [sql-cheatsheet.md](sql-cheatsheet.md) for useful queries.
