# Development Branch Strategy (Phase 2B-M)

## Permanent Branch Structure
- **`main`** — Default branch. Final accepted MVP is merged into `main` **only** through an explicitly authorized, reviewed pull request. No direct pushes.
- **`Promothesh/mvp1`** — Promothesh Chatterjee's single permanent consolidated development branch for all backend, PostgreSQL, data engineering, AI/ML, forecasting, orchestration, and CI/CD work. Created from verified Phase 2B HEAD `56522165309868b612ff2613b266435e7bf7e12b`.
- **`feature/indrani-executive-cockpit`** — Indrani's independent frontend development branch (base: `arunima/mvp-v1` / `Promothesh/mvp1` as coordinated). Backend API contracts remain backward compatible or explicitly versioned.
- **`arunima/mvp-v1`** & earlier feature branches (`fix/uc4-decision-integrity`, `feature/phase-2a-inventory-foundation`, `feature/phase-2b-event-outbox`) — Preserved unmodified as historical development record. Never force-pushed or deleted.

## Governance Rules
- Every phase receives an immutable commit and verified GitHub Actions CI run on `Promothesh/mvp1`.
- No automatic merges, no automatic deployments, and no live price/stock execution.
- Single-maintainer acceptance during temporary team unavailability is explicitly recorded and never misrepresented as independent second-person review or empirical business validation.

## Technical Roadmap (Continuing on `Promothesh/mvp1`)
- **Phase 2C** — Demand Forecasting and Inventory Intelligence (`2C-1` dataset pipeline → `2C-2` statistical baselines → `2C-3` ML candidates → `2C-4` uncertainty intervals → `2C-5` lead-time demand & stockout risk → `2C-6` safety stock & replenishment → `2C-7` rolling-origin validation → `2C-8` forecast events & API)
- **Phase 2D** — Inventory Allocation Agent
- **Phase 2E** — Commercial Decision Orchestrator
- **Phase 2F** — Integrated Commercial Cockpit
- **Phase 3** — Commodity Intelligence Agent
- **Phase 4** — Promotion Optimization Agent
- **Phase 5** — Customer Intent Agent
- **Phase 6** — Unified Multi-Agent Intelligence & Explainability
- **Phase 7** — Enterprise Security, Observability, MLOps, Real Data & Hardening
- **Phase 8** — End-to-End Acceptance, Business Validation & Reviewed `main` Integration
