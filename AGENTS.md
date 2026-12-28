# AGENTS.md

Instructions and rules for AI coding agents working in this repository.

## Rules (must stay true in every phase)

1. Agents propose, policy checks, humans decide. No price, stock or offer action takes effect without an approval row with a reason.
2. All numbers come from pure functions in engines/. The LLM only words them, keeps the groundedness check, and always has a template fallback.
3. Agents never import each other or mockworld. They share data through the database.
4. Agent outputs are typed models from contracts/. Agent impacts are always ESTIMATE.
5. The audit log stays append-only and hash-chained.
6. Business numbers live in policy/*.json. Never invent or tune one to make a test or demo look good. New numbers are labelled ASSUMPTION and listed for human review.
7. Never edit an applied migration. Add a new numbered one.
8. Money is Decimal / NUMERIC. Simulations are seeded and deterministic.
9. Ask before adding or upgrading any dependency. Never commit .env or secrets.
10. Never delete or weaken a test to make it pass.

## Run commands

### One-command start (end to end)

Windows (PowerShell):
```powershell
.\scripts\run_v1.ps1 -Fresh    # clean demo (drops app schemas first)
.\scripts\run_v1.ps1           # keep existing decisions/audit, reload data, rerun agent
```

macOS / Linux / Git Bash:
```bash
./scripts/run_v1.sh --fresh
./scripts/run_v1.sh
```

### Manual steps (from repo root)

```powershell
docker compose up -d                              # PostgreSQL 16 on port 5433
.\.venv\Scripts\python.exe -m db.migrate          # apply SQL migrations (--reset to wipe)
.\.venv\Scripts\python.exe -m mockworld.load      # load seeded mock world (seed 42)
.\.venv\Scripts\python.exe -m agents.competitive  # run Competitive agent (--as-of YYYY-MM-DD, --show-graph)
.\.venv\Scripts\python.exe -m uvicorn api.main:app --reload --port 8000
```

### Web cockpit (UI)

```powershell
cd ui\cockpit
npm.cmd install        # first time only
npm.cmd run dev        # http://localhost:5173
npx.cmd tsc --noEmit   # type check
npm.cmd run build      # production build
```

### Tests and coverage

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m pytest --cov=engines --cov-branch
```

### Stop services

```powershell
Stop-Process -Id (Get-Content logs\api.pid)   # API (macOS/Linux: kill $(cat logs/api.pid))
docker compose stop                            # database
```
