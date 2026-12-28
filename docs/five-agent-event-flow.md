# Five-Agent Event Flow (TCS × HITK UC4 Dynamic Pricing)

Implemented specialists communicate **exclusively** through PostgreSQL transactional outbox events (`events.outbox`) and persisted evidence — never via direct agent-to-agent imports or calls.

```mermaid
flowchart LR
  FACTS["Synthetic Facts\n(core / facts / commodity)"] --> COMP["1. Competitive Agent\n(FR-4.04)"]
  FACTS --> INV["2. Inventory Allocation\n(FR-4.03)"]
  FACTS --> COMM["3. Commodity Intelligence\n(FR-4.01)"]
  FACTS --> PROMO["4. Promotion Optimization\n(FR-4.02)"]

  COMP -->|"competitive.recommendation.created.v1"| BUS["events.outbox\n(transactional)"]
  INV -->|"inventory.recommendation.created.v1\ninventory.recommendation.decided.v1"| BUS
  COMM -->|"commodity.cost_estimated.v1\ncommodity.recommendation.created.v1"| BUS
  PROMO -->|"promotion.recommendation.created.v1\npromotion.recommendation.decided.v1"| BUS

  BUS --> ORCH["5. Commercial Decision Orchestrator\n(FR-4.06)"]
  ORCH -->|"commercial.recommendation.created.v1\ncommercial.escalation_required.v1"| HUMAN["Human Review API\n(FR-4.07)"]
  HUMAN -->|"APPROVED / REJECTED"| AUDIT["audit.log\n(append-only hash-chained)"]
```

## Key Invariants
1. **No loops:** `commercial_decision_agent.v1` never subscribes to `commercial.*` events.
2. **Idempotent delivery:** `events.delivery` enforces `(event_id, consumer_id)` uniqueness with wall-clock lease fencing and retry/dead-letter handling.
3. **Authoritative DB evidence:** Consumers resolve scoped facts (`world_version`, `scenario_id`, `sku`, `business_date`, `knowledge_cutoff`) from PostgreSQL; caller payloads cannot override DB category, price, cost, currency, or verified supplier funding.
4. **Disabled execution:** Every decision carries `DISABLED_NO_COMMERCIAL_ACTION_EXECUTED` / `DISABLED_NO_PROMOTION_EXECUTED`. Customer Intent (`FR-4.05`) remains a future Phase 6 deliverable.
