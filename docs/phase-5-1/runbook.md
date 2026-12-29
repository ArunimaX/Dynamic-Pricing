# UC4 Phase 5.1 Runbook

## Environment Configuration

Copy `.env.example` to `.env` for local development. Key variables:

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `postgresql+psycopg://uc4:uc4_local_dev@localhost:5433/uc4` | Demo/app database (local dev only) |
| `TEST_DATABASE_URL` | `postgresql+psycopg://uc4:uc4_local_dev@localhost:5433/uc4_test` | Isolated pytest database |
| `UC4_REQUIRE_TEST_DB` | unset | Set to `1` in CI/release acceptance so missing PG16 fails instead of skipping |
| `LLM_ENABLED` | `true` (CI: `false`) | Set `false` for deterministic template-only explanations |
| `AUTH_MODE` | `demo` (CI: `deny`) | Fail-closed auth mode in CI; isolated demo headers only for local/live browser demos |
| `UI_ORIGIN` | `http://localhost:5173` | Allowed CORS origin |

## Starting PostgreSQL & Migrating

```bash
docker compose up -d
python -m db.migrate
python -m mockworld.load
```

## Running the Five Agents & Event Worker

```bash
python -m agents.competitive
python -m agents.inventory
python -m agents.commodity
python -m agents.promotion
python -m agents.commercial
```

For continuous development with API and UI:

```bash
python -m uvicorn api.main:app --reload --port 8000
cd ui/cockpit && npm install && npm run dev
```

*(Note: `scripts/run_v1.ps1` and `scripts/run_v1.sh` start the original Competitive-only MVP v1 demo.)*

## Verification Commands

```bash
# Strict backend suite with branch coverage (requires disposable PG16)
UC4_REQUIRE_TEST_DB=1 python -m pytest --cov=agents --cov=api --cov=contracts --cov=db --cov=engines --cov=infra --cov=policy --cov-branch

# Frontend unit, typecheck, build, and mocked Chromium E2E
cd ui/cockpit
npm ci --no-audit --no-fund
npm run test:unit
npm run typecheck
npm run build
npm run test:e2e

# Connected five-agent acceptance + 80 integrated negative controls
python -m scripts.run_phase51_final_connected --base-db-url "$BASE_DB_URL" --output-dir "$OUT_DIR" --contract-file tests/fixtures/phase51_final_r2_contract_v3.json
python -m scripts.run_phase51_final_r2_negative_controls --bundle "$OUT_DIR/phase51-final-r2-acceptance-bundle.json" --contract tests/fixtures/phase51_final_r2_contract_v3.json --output-dir "$OUT_DIR"

# Live full-stack browser + real production worker acceptance
python -m scripts.run_live_fullstack_acceptance --base-db-url "$BASE_DB_URL" --output-dir "$OUT_DIR"
```

All acceptance runners resolve `npm` and `npx` via `scripts/cli_resolve.py` (`shutil.which`) so the same commands work on Windows, Linux, and macOS.

## Rollback & Recovery Notes

- Historical migrations `001–031` are forward-only and immutable. Never edit an applied migration.
- To restore from a `pg_dump` backup, restore into a fresh empty PostgreSQL 16 database, run `audit.verify_chain`, and confirm table counts and business checks before pointing any API instance at the restored database.
- `audit.log`, `events.outbox`, and immutable recommendation/decision records cannot be updated or deleted under normal application triggers.
