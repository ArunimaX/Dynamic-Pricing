# Architecture: MVP v1

Written for someone who has never used LangGraph, FastAPI or PostgreSQL before.

## 1. The big picture

```mermaid
flowchart LR
    subgraph Mock["Mock world (MVP-5: only external inputs are fake)"]
        G[mockworld/generate.py<br/>seed 42] --> L[mockworld/load.py]
    end
    subgraph DB["PostgreSQL 16 (Docker, port 5433)"]
        CORE[(core.*<br/>products, stores,<br/>competitors)]
        FACTS[(facts.*<br/>prices, sales, stock)]
        RECS[(recs.*<br/>recommendations,<br/>impacts)]
        DEC[(decisions.approval)]
        AUD[(audit.log<br/>hash-chained)]
        LLM[(llm.call_log)]
    end
    subgraph Agent["Competitive agent (LangGraph)"]
        direction TB
        A1[gather] --> A2[compute] --> A3[explain] --> A4[validate] --> A5[emit]
    end
    ENG[engines/competitive.py<br/>pure maths] -.called by.-> A2
    POL[policy/competitive.json<br/>thresholds] -.read by.-> A2
    OLL[Ollama gemma3:1b<br/>optional] -.LangChain.-> A3
    API[FastAPI<br/>api/main.py]
    UI[React cockpit<br/>ui/cockpit]

    L --> CORE & FACTS
    CORE & FACTS --> A1
    A5 --> RECS & AUD & LLM
    RECS --> API
    API --> DEC & AUD
    UI <-->|/api/* only<br/>MVP-1| API
```

**Rules you'll see enforced in code:**
- **Agents propose, policy checks, humans decide.** Nothing changes a price without an approval row.
- **Typed contracts** (`contracts/models.py`). An agent can only emit a `Recommendation` that passes validation.
- **Deterministic core, LLM at the edges.** The maths lives in `engines/`, has no I/O, and is fully tested. The LLM only *phrases* numbers that were already computed.
- **Traceability.** Every recommendation stores its evidence, model versions and data snapshot id. Every write adds an audit row.

## 2. Folders

| Folder | What it is | Talks to |
|---|---|---|
| `mockworld/` | Fake retail world generator plus loader | database (write) |
| `db/` | SQL migrations, `migrate.py`, and `init/` (creates the test DB) | database |
| `contracts/` | Pydantic models: the shared "language" between agents and the API | nothing (pure) |
| `engines/` | Pure calculation functions (gap %, persistence, Monte Carlo, guardrails) | nothing (pure) |
| `policy/` | Business thresholds as JSON (owned by the BA) | nothing |
| `agents/competitive/` | The LangGraph agent: `graph.py` wiring, `data.py` SQL reads, `llm.py` LangChain, `narrator.py` templates, `store.py` writes | database, Ollama |
| `prompts/` | Versioned LLM prompt files | read by `llm.py` |
| `infra/` | Settings (`.env`), DB engine, audit hash chain | database |
| `api/` | FastAPI: `main.py` routes, `repo.py` SQL (request bodies use `contracts.DecisionRequest`) | database |
| `ui/cockpit/` | React + Vite + TypeScript | API only |
| `tests/` | `unit/` (no DB), `integration/` (test DB), `data/`, `architecture/` | test DB `uc4_test` |
| `scripts/` | `run_v1.ps1` / `run_v1.sh` one-command start | everything |

> Why `infra/` and not `platform/`? `platform` is a Python standard-library module, so naming our folder that breaks imports.

## 3. How LangGraph is used

LangGraph runs a **graph of steps (nodes) that share one state dictionary**. Each node gets the state and returns only the keys it changed. LangGraph merges those changes and moves on to the next node.

```mermaid
graph TD;
    start([start]) --> gather;
    gather --> compute;
    compute -. no gaps found .-> stop([end]);
    compute -. gaps found .-> explain;
    explain --> validate;
    validate --> emit;
    emit --> stop;
```

| Node | Reads | Writes to state | File |
|---|---|---|---|
| `gather` | DB: products, our prices, 14 days of competitor prices, sales | `gathered` | `agents/competitive/data.py` |
| `compute` | `gathered` + policy | `candidates`: each persistent gap with HOLD/MATCH/BEAT options, guardrail results, chosen option, confidence | calls `engines/competitive.py` |
| `explain` | `candidates` | a `narrative` + `narrative_source` on each candidate, plus `llm_logs` | `agents/competitive/llm.py` |
| `validate` | `candidates` | `recommendations` (typed `Recommendation` objects). An invalid item goes to `errors` and doesn't crash the run | `contracts/` |
| `emit` | `recommendations`, `llm_logs` | `emitted` ids. Everything is written in **one transaction** | `agents/competitive/store.py` |

The state type is `AgentState` in `graph.py`, and the wiring is `build_graph()`. Print the live diagram with `python -m agents.competitive --show-graph`.

Why a graph instead of a plain function? In v3 the orchestrator adds branching, retries and human-in-the-loop pauses. LangGraph gives us those features without rewriting the steps.

## 4. How LangChain is used (the `explain` node)

1. `llm.load_prompt()` reads `prompts/competitive_explain_v1.md` into a LangChain **ChatPromptTemplate** (a system message plus a human message), and hashes it.
2. `llm.make_llm()` returns a **ChatOllama** model (`gemma3:1b`, temperature 0). If `LLM_ENABLED=false`, or Ollama isn't reachable, or the model isn't pulled, it returns `None` with a reason.
3. `prompt | model` is a LangChain **chain**. We invoke it with the computed facts.
4. **Groundedness check:** every number in the LLM's answer must appear in the facts. If the model invents a number, the answer is thrown away and the **template** text is used instead (`narrative_source = 'template'`).
5. Every call, whether OK, UNGROUNDED, ERROR or SKIPPED_BUDGET, is logged in `llm.call_log` with the prompt id and hash, model, latency and output. There is a budget of 8 calls per run.

In tests, the model is swapped for LangChain's `FakeListChatModel`, injected through LangGraph's `config["configurable"]["llm"]`. The tests are deterministic and need no Ollama.

## 5. One request, from click to database row

*The pricing manager clicks **Approve** on "Milk Chocolate Bar 100g vs Discounter" with the reason "Gap persistent, margin ok".*

1. **Browser.** `pages/RecPanel.tsx` → `DecisionBar.submit("approve")` → `api.decide(id, "approve", reason, shown_checksum)` in `src/api.ts`. That function sends `POST /api/recommendations/<id>/approve` with the body `{"reason": "...", "shown_checksum": "ab12..."}`.
2. **Vite dev server** proxies `/api/*` to `http://localhost:8000` (`vite.config.ts`).
3. **FastAPI** (`api/main.py`, `approve()`) validates the body with `DecisionRequest` (`contracts/models.py`). A missing or too-short reason gets an automatic **422**.
4. **`api/repo.py` → `decide()`** opens **one transaction** (`engine.begin()`):
   1. `SELECT ... FOR UPDATE` locks the recommendation row, so two people clicking at once can't both win.
   2. If the status isn't `PENDING`, it returns **409**. It then recomputes the checksum of what the reviewer saw. If that differs from `shown_checksum`, it returns **409** ("changed since you viewed it").
   3. `INSERT INTO decisions.approval (...)` records the actor, outcome, reason and checksum.
   4. `UPDATE recs.recommendation SET status = 'APPROVED'`.
   5. `infra/audit.append()` takes an advisory lock, reads the last audit hash, and computes `sha256(prev_hash + actor + action + subject + payload + ts)`. It then inserts the `RECOMMENDATION_APPROVED` row into `audit.log`.
   6. Commit. **All four writes happen together, or none do.**
5. The API answers `{"status": "APPROVED", "audit_hash": "..."}`. The UI reloads the recommendation and shows the decision.
6. **Proof:** the History page calls `GET /api/audit`, which re-verifies the whole chain (`verify_chain`) and shows "Record intact". A database trigger blocks `UPDATE` and `DELETE` on `audit.log`.

## 6. Expiry and the simulated business clock

Because the data is simulated, expiry is **never** checked against the computer's wall clock (that would expire a fresh demo immediately). Instead, `infra/clock.py` defines one business clock:

- **Default:** end of the latest `facts.our_price` date (`23:59:59 UTC`). For the seeded world ending `2026-11-29`, recommendations emitted with a 7-day TTL expire at `2026-12-06T23:59:00Z` and remain valid in a fresh demo.
- **Test override:** `BUSINESS_CLOCK_OVERRIDE` (ISO-8601 date or datetime) is read from settings for automated tests only and is not set in `.env`.
- **On approve/reject (`api/repo.py`):** If a `PENDING` item is at or past `expires_at`, the transaction updates `status = 'EXPIRED'` and appends one `RECOMMENDATION_EXPIRED` audit row, **commits** cleanly when the `with engine.begin()` block exits, and only **then** raises `Conflict` so FastAPI returns HTTP `409`. A repeat attempt sees `status = 'EXPIRED'` and returns `409` without adding a second audit row.
- **On agent start (`agents/competitive/graph.py`):** `gather_node` calls `expire_stale()` before gathering data, so stale `PENDING` items are expired even when a run finds no new gaps.

## 7. Where to look when something breaks

| Symptom | Look at |
|---|---|
| Agent finds nothing | `policy/competitive.json` thresholds; `SELECT max(price_date) FROM facts.competitor_price` |
| Odd numbers in a recommendation | `engines/competitive.py` and its tests in `tests/unit/test_engines_competitive.py` |
| Narrative always "Template" | Agent output line `llm: ...`; table `llm.call_log` |
| UI empty or erroring | `http://localhost:8000/docs`; `logs/api.err.log`; browser dev tools, Network tab |
| Audit chain invalid | `GET /api/audit` → `chain.broken_at_seq` |
