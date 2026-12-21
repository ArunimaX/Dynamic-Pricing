# Pricing Assistant: Multi-Agent Dynamic Pricing (UC4)

**TCS × HITK CoE academic collaboration, Use Case 4: Multi-Agent Commercial Decision Network**

AI agents watch the market and suggest price changes. A person approves or rejects each one with a reason, and every step is recorded in a tamper-evident history.

> **Status: MVP v1.** One agent (Competitive price gaps) works end to end: data → agent → database → API → web cockpit → approval → audit trail. The next versions add more agents and an orchestrator. See the [Roadmap](#roadmap).

---

## The idea

Retail pricing decisions are often **slow, manual and reactive**. A competitor cuts a price, and it takes days or weeks for anyone to notice and respond. That costs sales, or margin, or both.

The Pricing Assistant changes this:

1. **Agents watch signals.** Each agent specialises in one kind of signal: competitor prices, stock levels, promotions, commodity costs, customer demand.
2. **Agents propose, they don't act.** An agent turns what it sees into a *typed recommendation*. Each recommendation includes the options it considered, the expected impact (as a range, clearly marked as an **estimate**), the evidence, and the business rules it checked.
3. **Policy decides what is allowed.** Hard business rules (for example "keep at least 15% margin" or "never cut a price by more than 12% at once") are written as configuration, not buried in code.
4. **Humans decide.** A pricing manager reviews each suggestion in a simple web cockpit and approves or rejects it, with a reason.
5. **Everything is traceable.** Every suggestion and decision is written to an append-only, hash-chained audit log, so any later edit to the record can be detected.

### What v1 does, in one example

> On *Milk Chocolate Bar 100g*, our unit price has been **11.2% above** The Discounter's for **8 consecutive days** (their price is **10.1% below** ours).
> The assistant compares three conditional model scenarios over the next 4 weeks: *keep our price*, *match theirs*, and *go below*.
> Going below would break two pricing rules, so it is not allowed. Matching has the highest P50 estimated gross margin:
> **about £853 (P10–P90 scenario range £692 to £1,040) vs £554 if we do nothing.**
> Suggestion: **lower the price from £0.99 to £0.89.** A pricing manager approves it with the reason "Gap has lasted too long", and the decision appears in the history. Decision recorded. No store price changed.

---

## How it works

```mermaid
flowchart LR
    MW[Mock world<br/>seeded generator] --> DB[(PostgreSQL)]
    DB --> AG[Competitive agent<br/>LangGraph]
    ENG[Pricing engine<br/>pure maths] -.-> AG
    POL[Policy<br/>JSON rules] -.-> AG
    LLM[Local LLM<br/>optional] -.-> AG
    AG -->|recommendations + audit| DB
    DB <--> API[FastAPI]
    API <--> UI[Web cockpit<br/>React]
    UI -->|approve / reject + reason| API
```

The **Competitive agent** is a [LangGraph](https://langchain-ai.github.io/langgraph/) graph with five steps:

| Step | What it does |
|---|---|
| **gather** | Reads 14 days of our prices, competitor prices and sales from the database |
| **compute** | Compares prices *per litre / kg*, so different pack sizes are compared fairly. It keeps only gaps that lasted ≥ 3 days, simulates *keep / match / go below* 1,000 times each, and checks every option against the pricing rules |
| **explain** | Writes a short summary. It uses a local LLM ([Ollama](https://ollama.com) via LangChain) if one is running, and rejects any LLM text containing a number we didn't calculate. Otherwise it uses a fixed template |
| **validate** | Turns each result into a typed `Recommendation` (Pydantic). Invalid items are dropped and reported |
| **emit** | Saves the recommendations, their estimated impacts and an audit entry in one database transaction |

### Design principles

| Rule | What it means in the code |
|---|---|
| Agents propose, policy checks, humans decide | No price changes without an approval row with a reason |
| Typed contracts | Agents can only output models defined in [`contracts/`](contracts/models.py) |
| Deterministic core, LLM at the edges | All numbers come from [`engines/`](engines/competitive.py): pure functions, fully tested. The LLM only phrases them |
| Estimates are never shown as facts | Every impact is stored with a kind (`ESTIMATE`, enforced by the database) and shown with a dashed *Estimate* label |
| Traceability | Recommendations store their evidence, model versions and data snapshot. The audit log is hash-chained and append-only |
| The UI only talks to the API | The browser never connects to the database |

---

## Tech stack

| Layer | Technology |
|---|---|
| Agent orchestration | LangGraph, LangChain (`langchain-ollama`) |
| Optional local LLM | Ollama with `gemma3:1b` (small enough for an 8 GB laptop) |
| Calculations | Python 3.12, NumPy (Monte Carlo simulation), `Decimal` for money |
| Contracts | Pydantic v2 |
| Database | PostgreSQL 16 in Docker, accessed with SQLAlchemy 2 Core + psycopg 3 |
| API | FastAPI + Uvicorn |
| Web cockpit | React 19 + TypeScript + Vite |
| Tests | pytest, pytest-cov |

All Python and npm packages are pinned to exact versions ([`requirements.txt`](requirements.txt), [`ui/cockpit/package.json`](ui/cockpit/package.json)).

---

## Installation

### Prerequisites

| Tool | Version | Windows install | Check |
|---|---|---|---|
| Git | any recent | `winget install -e --id Git.Git` | `git --version` |
| Python | **3.12** | `winget install -e --id Python.Python.3.12` | `py -3.12 --version` |
| Docker Desktop | with WSL2 | `winget install -e --id Docker.DockerDesktop`, then open it once | `docker info` |
| Node.js | 22 or newer | `winget install -e --id OpenJS.NodeJS.LTS` | `node --version` |
| Ollama *(optional)* | any | `winget install -e --id Ollama.Ollama`, then `ollama pull gemma3:1b` | `ollama list` |

On macOS or Linux, install the same tools with your package manager and use the `.sh` script below.

> **Ollama is optional.** Without it, summaries come from a template and are labelled as such. Everything else works the same.
>
> **8 GB RAM or less?** Limit Docker's memory. See [docs/SETUP.md](docs/SETUP.md#1-install-once).

### Get the code

```bash
git clone <repo-url>
cd Dynamic-Pricing
```

### Run everything with one command

**Windows (PowerShell):**

```powershell
.\scripts\run_v1.ps1 -Fresh
```

If scripts are blocked, run `powershell -ExecutionPolicy Bypass -File .\scripts\run_v1.ps1 -Fresh`.

**macOS / Linux / Git Bash:**

```bash
./scripts/run_v1.sh --fresh
```

The script:
1. creates the Python virtual environment (`.venv`) and installs dependencies;
2. creates `.env` from [`.env.example`](.env.example) if it's missing;
3. starts PostgreSQL in Docker on port **5433** (5433 avoids clashing with a local PostgreSQL on 5432);
4. creates the database tables;
5. generates the mock world (seed 42) and loads it;
6. runs the Competitive agent;
7. starts the API on **http://localhost:8000**.

`-Fresh` / `--fresh` wipes the database for a clean demo. Leave it out to keep earlier decisions.

### Start the web cockpit

In a **new** terminal:

```bash
cd ui/cockpit
npm install        # first time only
npm run dev        # on Windows PowerShell: npm.cmd run dev
```

Open **http://localhost:5173**.

| Address | What |
|---|---|
| http://localhost:5173 | Web cockpit |
| http://localhost:8000/docs | Interactive API documentation |
| `localhost:5433` | PostgreSQL. Database `uc4`, user `uc4`, password `uc4_local_dev` (local development only) |

### Stop

```powershell
Stop-Process -Id (Get-Content logs\api.pid)   # API  (macOS/Linux: kill $(cat logs/api.pid))
docker compose stop                            # database
```

Step-by-step manual commands and troubleshooting are in **[docs/SETUP.md](docs/SETUP.md)**.

---

## Using the cockpit

1. **Decisions** lists every product where a competitor has been cheaper for several days.
2. Click an item to see:
   - the **suggestion** in plain words;
   - **what's happening** (both prices and the daily gap);
   - the **expected profit** of each option, with a dashed *Estimate* range;
   - any rule that blocks an option.
3. Write or pick a **reason**, then **Approve** or **Reject**. The cockpit moves on to the next item.
4. **History** shows every suggestion and decision in order, and checks that the record hasn't been altered.

The screen refreshes itself every 10 seconds. Use ↑ / ↓ to move between items.

---

## Running the agent and the tests

```bash
# from the repo root, with the venv active (Windows: .\.venv\Scripts\activate)
python -m agents.competitive                     # run the agent for the latest data date
python -m agents.competitive --as-of 2026-11-25  # ...for a specific simulated date
python -m agents.competitive --show-graph        # print the LangGraph as a Mermaid diagram

python -m pytest                                 # all tests (unit, data, integration, architecture)
python -m pytest --cov=engines --cov-branch      # coverage of the pricing maths
```

Integration tests use a separate `uc4_test` database, so they never touch the demo data. The pricing engine has 100% branch coverage.

---

## Project structure

```
Dynamic-Pricing/
├── agents/competitive/   LangGraph agent: graph.py (wiring), data.py (SQL reads), llm.py (LangChain),
│                         narrator.py (template text), store.py (writes)
├── api/                  FastAPI app: main.py (routes), repo.py (SQL + approve/reject transaction)
├── contracts/            Pydantic models shared by agents and API (Recommendation, DecisionRequest, ...)
├── engines/              Pure pricing maths: unit price, gap, persistence, Monte Carlo options, rules
├── policy/               Business rules as JSON (thresholds, margin floor, max price step, ...)
├── prompts/              Versioned LLM prompt files
├── infra/                Settings (.env), database engine, hash-chained audit log
├── db/                   SQL migrations + migrate.py
├── mockworld/            Seeded generator for the mock retail world + bulk loader
├── ui/cockpit/           React + Vite + TypeScript web cockpit
├── tests/                unit/ · integration/ · data/ · architecture/
├── scripts/              run_v1.ps1 / run_v1.sh: one-command start
├── docs/                 Setup, architecture and team guides
├── docker-compose.yml    PostgreSQL 16
└── .env.example          Configuration template (copy to .env)
```

---

## Configuration

All settings come from `.env` (copied from [`.env.example`](.env.example)). Nothing is hard-coded.

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `postgresql+psycopg://uc4:…@localhost:5433/uc4` | Demo database |
| `TEST_DATABASE_URL` | `…/uc4_test` | Test database |
| `LLM_ENABLED` | `true` | Set `false` to always use template summaries |
| `OLLAMA_BASE_URL` / `OLLAMA_MODEL` | `http://localhost:11434` / `gemma3:1b` | Local LLM |
| `LLM_MAX_CALLS_PER_RUN` | `8` | LLM budget per agent run |
| `UI_ORIGIN` | `http://localhost:5173` | Allowed browser origin (CORS) |

Business thresholds (gap ≥ 6%, ≥ 3 days, margin ≥ 15%, price step ≤ 12%, 4-week horizon, …) live in [`policy/competitive.json`](policy/competitive.json) and can be changed without touching code.

---

## Data

All data in v1 is **mock data**. It is generated deterministically (seed 42) by [`mockworld/`](mockworld/) and labelled `source = 'mock-world'` in every row:

- 20 products in 2 categories (cooking oils, snacks), 6 of them price-sensitive "known-value items"
- 3 stores, 2 competitors (a discounter and a mainstream rival), 8 weeks of daily prices, sales and stock
- planted events for the agent to discover, e.g. a competitor price cut and short promotions

Agents never import the generator. They only see the database. A test enforces this.

---

## Known limitations (v1)

- One agent only; national prices only (no per-store pricing).
- Two model inputs are placeholder assumptions awaiting business validation: shoppers being more price-sensitive on known-value items, and the basket profit from extra shoppers.
- The "keep our price" estimate assumes sales stay at recent levels.
- No login yet. The approver's name is free text.
- The LLM summary path has been tested with a fake model; it needs a live Ollama check.

---

## Roadmap

| Version | Goal |
|---|---|
| **v1** ✅ | One agent end to end: Competitive price gaps → cockpit → approval → audit |
| **v2** | Second agent (Inventory stock risk), a fuller mock world (≈120 SKUs, 30 stores), cockpit overview |
| **v3** | Orchestrator agent: combines suggestions, resolves conflicts, risk tiers |
| **v4** | Remaining agents (Promotion, Commodity, Customer intent), full cockpit, demo scenario |

---

## Documentation

| Document | For |
|---|---|
| [docs/SETUP.md](docs/SETUP.md) | Detailed setup, manual steps, troubleshooting, MVP rule checks |
| [docs/ARCHITECTURE-v1.md](docs/ARCHITECTURE-v1.md) | How it all fits together, for beginners: LangGraph, LangChain, one click traced to a database row |
| [docs/v1-walkthrough.md](docs/v1-walkthrough.md) | One page per team member: what you own and where to start |
| [docs/sql-cheatsheet.md](docs/sql-cheatsheet.md) | Useful SQL queries against the demo database |

---

## Team

| Name | Role |
|---|---|
| Arunima | Scrum Master & lead developer |
| Jayati | Business analyst: pricing rules, research, acceptance tests |
| Promothesh | Data: mock world, database, SQL |
| Indrani | Frontend & QA: web cockpit, testing |

*Academic project in collaboration with TCS. All data is synthetic.*
