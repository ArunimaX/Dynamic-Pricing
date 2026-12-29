# UC4 Phase 5.1 Architecture

## Overview

Phase 5.1 integrates **five specialist agents** around a single PostgreSQL 16 system of record, an append-only hash-chained audit log, a transactional event outbox with lease-fenced worker delivery, a FastAPI decision API with role/category checks, and a React 19 + TypeScript cockpit.

All agents strictly obey the repository invariants:
- Agents never import each other or `mockworld`; they communicate only through PostgreSQL tables and `events.outbox`.
- All monetary arithmetic uses `Decimal` / PostgreSQL `NUMERIC` inside pure functions in `engines/`.
- All agent impacts are labelled `ESTIMATE`.
- No price, stock transfer, or promotion executes automatically (`DISABLED_NO_COMMERCIAL_ACTION_EXECUTED` / `DISABLED_NO_PROMOTION_EXECUTED`).

```mermaid
flowchart TB
  subgraph Data["PostgreSQL 16 (Migrations 001-031)"]
    CORE["core.* / facts.*"]
    FC["forecasting.* / demand.*"]
    INVDB["inventory.*"]
    COMMDB["commodity.*"]
    PROMODB["promotion.*"]
    COMDB["commercial.*"]
    OUTBOX["events.outbox / delivery / receipt"]
    AUDIT["audit.log (append-only hash-chained)"]
  end

  CORE --> COMP["1. Competitive Pricing Agent"]
  CORE --> INV["2. Inventory Intelligence Agent"]
  CORE --> COMM["3. Commodity Intelligence Agent"]
  CORE --> PROMO["4. Promotion Optimization Agent"]
  FC --> INV
  FC --> COM["5. Commercial Decision Agent"]
  COMP -->|"competitive.recommendation.created.v1"| OUTBOX
  INV -->|"inventory.recommendation.*"| OUTBOX
  COMM -->|"commodity.*"| OUTBOX
  PROMO -->|"promotion.recommendation.*"| OUTBOX
  OUTBOX --> COM
  COM --> COMDB
  COM --> OUTBOX

  subgraph Human["Human-in-the-Loop"]
    API["FastAPI (63 operations)"]
    UI["React/TypeScript Cockpit (8 routes)"]
  end

  Data <--> API
  API <--> UI
  API -->|"approve / reject + reason"| AUDIT
```

## Components

| Layer | Modules | Responsibility |
|---|---|---|
| Specialist Agents | `agents/competitive`, `agents/inventory`, `agents/commodity`, `agents/promotion`, `agents/commercial` | LangGraph workflows producing typed Pydantic recommendations with explicit provenance. |
| Pure Engines | `engines/competitive.py`, `engines/forecasting/`, `engines/replenishment.py`, `engines/inventory.py`, `engines/inventory_risk.py`, `engines/commodity*.py`, `engines/promotion.py`, `engines/commercial_decision.py` | Deterministic `Decimal` calculations, policy enforcement, sensitivity bounds, and fulfillment checks. |
| Contracts & Policy | `contracts/`, `policy/*.json` | Shared typed models and externalized business rules. |
| Event Bus | `infra/events/` | Transactional outbox publishing, `FOR UPDATE SKIP LOCKED` claiming, wall-clock lease fencing, retries, dead-letter queue, requeue, and idempotent consumer receipts. |
| Concurrency & Serialization | Migrations `030`, `031` | Database-enforced evidence-scope guard rows and transaction-scoped locks protecting approval against concurrent cost, price, stock, reservation, commitment, funding, store-membership, and planning-cycle mutations. |
| API & Cockpit | `api/main.py`, `api/promotion_routes.py`, `api/repo.py`, `ui/cockpit/` | 63 OpenAPI operations, server-side RBAC/category scoping, and 8-route React/TS operator console. |

## Historical Records

Earlier phase ADRs (`docs/adr-phase-*.md`, `docs/ARCHITECTURE-v1.md`) are preserved as historical decision records. Current Phase 5.1 event invariants are also summarized in [../five-agent-event-flow.md](../five-agent-event-flow.md).
