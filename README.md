# Pricing Assistant: Multi-Agent Dynamic Pricing (UC4)

**TCS × HITK CoE academic collaboration — Use Case 4: Multi-Agent Commercial Decision Network**

A human-in-the-loop retail pricing decision network powered by **five specialist agents**, deterministic `Decimal` financial engines, PostgreSQL 16 transactional event orchestration, an append-only hash-chained audit trail, and a React 19 + TypeScript cockpit.

> **Status: Phase 5.1 (Five-Agent Dynamic Pricing, Promotion Optimization & Decision Integrity).**
> Synthetic-data, human-in-the-loop demonstration. No automatic price, stock-transfer, or promotion execution is enabled (`DISABLED_NO_COMMERCIAL_ACTION_EXECUTED` / `DISABLED_NO_PROMOTION_EXECUTED`). **Phase 6 (Customer Intent, FR-4.05) has not started.**

---

## Five-Agent Architecture

Agents never import each other or `mockworld`. They exchange evidence exclusively through PostgreSQL 16 tables and the transactional `events.outbox` bus.

```mermaid
flowchart LR
  subgraph Data["PostgreSQL 16 (Migrations 001-031)"]
    MW["Synthetic World & Facts"]
    DB[(Core / Facts / Forecasting / Audit)]
    BUS["events.outbox / delivery / receipt"]
  end

  MW --> DB
  DB --> A1["1. Competitive Pricing\n(FR-4.04)"]
  DB --> A2["2. Inventory Intelligence\n(FR-4.03)"]
  DB --> A3["3. Commodity Intelligence\n(FR-4.01)"]
  DB --> A4["4. Promotion Optimization\n(FR-4.02)"]
  A1 --> BUS
  A2 --> BUS
  A3 --> BUS
  A4 --> BUS
  BUS --> A5["5. Commercial Decision\n(FR-4.06)"]
  A5 --> DB
  DB <--> API["FastAPI\n(63 OpenAPI operations)"]
  API <--> UI["React 19 + TS Cockpit\n(8 routes)"]
  UI -->|"Approve / Reject + Reason"| API
  API -->|"Hash-chained record"| AUDIT["audit.log"]
```

| Agent | Module | Role |
|---|---|---|
| **Competitive Pricing** | `agents/competitive/` | Pack-normalized price gaps, persistence rules, Monte Carlo options, grounded narrative or template fallback. |
| **Inventory Intelligence** | `agents/inventory/` | Stock risk, donor/recipient transfers, case-pack allocation, ATP tracking, reservations, and planning commitments. |
| **Commodity Intelligence** | `agents/commodity/` | Commodity index normalization, FX conversion, lag/pass-through cost impact estimates, and stale-quote filtering. |
| **Promotion Optimization** | `agents/promotion/` | Demand/duration modeling, verified supplier funding & caps, fixed/incremental costs, break-even, scenario bounds, and budget-constrained portfolios. |
| **Commercial Decision** | `agents/commercial/` | Synthesizes specialist outputs into non-duplicated alternatives (`HOLD_CURRENT_PRICE`, `HOLD_WITH_TRANSFER`, `MATCH_COMPETITOR`, `MATCH_WITH_TRANSFER`, `PROMOTE`) with full evidence lineage. |

Supporting subsystems:
- **Demand forecasting & replenishment engines** (`engines/forecasting/`, `engines/replenishment.py`, `engines/demand_*.py`) with SQL-backed historical series, temporal cutoffs, and `PERSISTED_FORECAST_BY_STORE` / `TRAILING_7D_FALLBACK` provenance.
- **Human approval & authorization** (`api/main.py`, `api/promotion_routes.py`, `infra/auth.py`): explicit role/category checks, stale-evidence conflict detection (`HTTP 409`), and database-enforced evidence-scope locking (migrations `030`–`031`).
- **Event outbox & worker** (`infra/events/`): transactional publishing, `FOR UPDATE SKIP LOCKED`, wall-clock lease fencing, retries, dead-letter queue, administrative requeue, and idempotent consumer receipts.
- **PostgreSQL 16 persistence** (`db/migrations/001_*.sql`–`031_*.sql`): immutable historical records, exact `NUMERIC` precision, and append-only hash-chained `audit.log`.
- **Cockpit UI** (`ui/cockpit/`): React 19, TypeScript, Vite, 8 routes covering decisions, promotions, portfolios, inventory, commodity, analytics, and audit history.

---

## Verified Financial Example (Promotion Reference Fixture)

Deterministic reference fixture (`£10.00` regular price, `£9.00` promo price, `£6.0050` unit cost, `80` baseline fulfilled units, `150` expected demand, `500` available stock, `£0.20/unit` funding capped at `£50.00`, `£20.00` fixed cost):

| Metric | Value |
|---|---|
| Fulfilled units | `150` |
| Supplier funding applied | `£30.00` |
| Baseline contribution | `£319.60` |
| Net contribution | `£459.25` |
| Incremental contribution | `£139.65` |
| Break-even units | `107` |

All impacts are marked **`ESTIMATE`** and calculated with explicit `Decimal` `ROUND_HALF_UP` arithmetic inside pure `engines/` functions.

---

## Installation & Quickstart

### Prerequisites
- **Git**, **Python 3.12**, **Docker Desktop** (PostgreSQL 16 on port `5433`), **Node.js 22+** (CI uses Node 24).
- **Ollama** is optional; set `LLM_ENABLED=false` (default in CI) for deterministic template explanations.

### Clone & Install Dependencies

**Windows (PowerShell):**
```powershell
git clone https://github.com/ArunimaX/Dynamic-Pricing.git
cd Dynamic-Pricing
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
cd ui\cockpit; npm.cmd ci --no-audit --no-fund; cd ..\..
```

**Linux / macOS:**
```bash
git clone https://github.com/ArunimaX/Dynamic-Pricing.git
cd Dynamic-Pricing
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
(cd ui/cockpit && npm ci --no-audit --no-fund)
```

### Start the Full Phase 5.1 System

> **Note:** `scripts/run_v1.ps1` and `scripts/run_v1.sh` start the **original Competitive-only MVP v1 demo**. Use the commands below to run the complete five-agent system.

```bash
# 1. Start PostgreSQL 16 (port 5433), migrate through 031, load synthetic world
docker compose up -d
python -m db.migrate
python -m mockworld.load

# 2. Execute the five specialist agents
python -m agents.competitive
python -m agents.inventory
python -m agents.commodity
python -m agents.promotion
python -m agents.commercial

# 3. Run the FastAPI server (http://localhost:8000/docs)
python -m uvicorn api.main:app --reload --port 8000

# 4. In a new terminal, start the React cockpit (http://localhost:5173)
cd ui/cockpit
npm run dev      # Windows PowerShell: npm.cmd run dev
```

*(Event worker processing is exposed via `infra.events.run_worker_once` and exercised end-to-end by `scripts.run_live_fullstack_acceptance`.)*

---

## Testing, Acceptance & Recovery

```bash
# Backend tests + branch coverage (strict mode fails if PG16 is unavailable)
UC4_REQUIRE_TEST_DB=1 python -m pytest --cov=agents --cov=api --cov=contracts --cov=db --cov=engines --cov=infra --cov=policy --cov-branch

# Frontend unit tests, typecheck, build, mocked Playwright E2E
cd ui/cockpit
npm run test:unit && npm run typecheck && npm run build && npm run test:e2e

# Connected five-agent acceptance + 80 integrated CLI negative controls
python -m scripts.run_phase51_final_connected --base-db-url "$BASE_DB_URL" --output-dir "$OUT_DIR" --contract-file tests/fixtures/phase51_final_r2_contract_v3.json
python -m scripts.run_phase51_final_r2_negative_controls --bundle "$OUT_DIR/phase51-final-r2-acceptance-bundle.json" --contract tests/fixtures/phase51_final_r2_contract_v3.json --output-dir "$OUT_DIR"

# Live full-stack Chromium + real production worker acceptance
python -m scripts.run_live_fullstack_acceptance --base-db-url "$BASE_DB_URL" --output-dir "$OUT_DIR"
```

Verified **Phase 5.1-FINAL-R2** baseline:
- **Backend pytest (PG16):** `596 passed`, `0` failed, `0` errors, `0` skipped; **90.3499%** combined branch coverage.
- **Connected acceptance:** `43/43` mandatory financial fields, `643/643` checks, `80/80` integrated CLI negative controls.
- **Database & transactions:** `9/9` migration paths (`001→031`, `023–030→031`), `21/21` concurrency scenarios, `81/81` interleavings, `18/18` carry-forward transaction cases, `10/10` fingerprint compatibility cases.
- **API & auth:** `63/63` operations, `171/171` acceptance cases, `441/441` auth matrix, `4/4` spoof controls, `16/16` negative controls, `7/7` mutation controls.
- **Live full-stack & frontend:** `56` unit tests, `33` mocked E2E tests, `7/7` live Chromium tests, `12/12` worker scenarios, valid audit chain (`102` rows).
- **Recovery:** Dual independent `pg_restore` databases, `64/64` tables populated, `46/46` reconciliation checks & `30/30` functional checks per restore.

---

## Known Limitations

- **Synthetic data only:** No real-world retail accuracy, elasticity, or profit-lift guarantee.
- **Demo-header authentication:** Local interactive demos use `AUTH_MODE=demo` headers; CI defaults to fail-closed `AUTH_MODE=deny`. Enterprise SSO is out of scope.
- **Policy assumptions:** Thresholds and assumptions live in `policy/*.json` and [`docs/assumptions.md`](docs/assumptions.md).
- **Chromium-only live browser certification:** Firefox/WebKit are not certified locally.
- **No automatic operational execution:** Human approval with reason is mandatory; execution remains disabled.

---

## Roadmap

| Phase | Scope | Status |
|---|---|---|
| **MVP v1–v4 / Phase 1–5.1** | Five-agent pricing, inventory, commodity, promotion optimization, commercial orchestration, portfolios, event outbox, DB locking, recovery, cockpit | Complete (synthetic demo) |
| **Phase 6** | **Customer Intent Agent (`FR-4.05`)** and downstream integration | Not started |

---

## Documentation

| Document | Purpose |
|---|---|
| [docs/phase-5-1/architecture.md](docs/phase-5-1/architecture.md) | Current Phase 5.1 five-agent architecture |
| [docs/phase-5-1/acceptance.md](docs/phase-5-1/acceptance.md) | Verified acceptance matrices and negative controls |
| [docs/phase-5-1/runbook.md](docs/phase-5-1/runbook.md) | Setup, run, test, and recovery commands |
| [docs/phase-5-1/limitations.md](docs/phase-5-1/limitations.md) | Scope boundaries and honest limitations |
| [docs/SETUP.md](docs/SETUP.md) | Detailed local setup & troubleshooting |
| [docs/five-agent-event-flow.md](docs/five-agent-event-flow.md) | Outbox event contracts and invariants |
| [docs/assumptions.md](docs/assumptions.md) | Protected business assumptions |

Historical phase ADRs (`docs/adr-phase-*.md`) and `docs/ARCHITECTURE-v1.md` are retained as historical records.

---

## Team

| Name | Role |
|---|---|
| Arunima | Scrum Master & lead developer |
| Jayati | Business analyst: pricing rules, research, acceptance tests |
| Promothesh | Data: mock world, database, SQL, backend & integration |
| Indrani | Frontend & QA: web cockpit, testing |

*Academic project in collaboration with TCS. All data is synthetic.*
