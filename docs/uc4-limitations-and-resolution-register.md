# UC4 Limitations and Resolution Register

## Temporary Single-Maintainer Operating Model

Promothesh Chatterjee is temporarily responsible for all project workstreams (data engineering, backend, AI/ML, commercial policy analysis, orchestration, frontend, database architecture, QA, technical acceptance, and provisional synthetic-MVP business reviews) while Jayati, Arunima, and Indrani are unavailable.

**Verification distinctions (never conflated):**
1. Automated verification (pytest, coverage, PostgreSQL checks, hosted CI)
2. Separate technical review (documented adversarial diff/invariant check)
3. Single-maintainer human acceptance (interim owner: Promothesh Chatterjee — **never** attributed to absent team members)
4. External business validation (requires real retailer data or sponsor sign-off)
5. Production authorization (not granted; this is a synthetic-data MVP)

## Future Phase Ownership (Planned — Not Yet Implemented)

| Phase | Scope |
|---|---|
| `2A-BV` | Commercial policy analysis and provisional validation |
| `2A-M` | Reviewed integration acceptance of PR #3 into `arunima/mvp-v1` |
| `2B` | Transactional event outbox (`010_event_outbox.sql`) and event delivery |
| `2C` | Demand forecasting and inventory risk |
| `2D` | Inventory Allocation Agent |
| `2E` | Commercial Decision Agent |
| `2F` | Integrated inventory and commercial cockpit |
| `3` | Commodity Intelligence Agent |
| `4` | Promotion Optimisation Agent |
| `5` | Customer Intent Agent |
| `6` | Unified executive cockpit and live LLM validation |
| `7` | Production-oriented hardening, auth, monitoring, real-data integration, reliability |
| `8` | Controlled release preparation and TCS acceptance |

## Register (`L01`–`L42`)

### Inventory Integrity

| ID | Description | Impact | Severity | Planned Phase | Interim Owner | Required Evidence | Status | External Dependency |
|---|---|---|---|---|---|---|---|---|
| L01 | Out-of-order partial receipt reconstruction | Could leak future receipt qty into earlier cutoffs | High | 2A-A2 | Promothesh Chatterjee | All 4 cutoff combos from PG reload (`test_a2_01`) | VERIFIED | None |
| L02 | Data quality fingerprint collisions | `OK` vs `WARNING` could share snapshot ID | High | 2A-A2 | Promothesh Chatterjee | Distinct fingerprints (`test_a2_02`) | VERIFIED | None |
| L03 | Missing initial shipment history (pre-007 rows) | Cannot reconstruct pre-007 partial/received states | Medium | 2A-A2 | Promothesh Chatterjee | `scripts/diagnose_legacy_shipments.py` + `LEGACY_SHIPMENT_NO_INITIAL_REVISION` | IMPLEMENTED | Legacy backfill data if real |
| L04 | Receipt replay identity (`eta_revision_id`) | Replay with changed revision ID could pass silently | High | 2A-A2 | Promothesh Chatterjee | Migration `008` FK + `IdempotencyConflictError` test | VERIFIED | None |
| L05 | World isolation across queries & engine | Mixed-world contamination | High | 2A-A2 | Promothesh Chatterjee | Required `world_version` + isolation tests | VERIFIED | None |
| L06 | Inventory engine branch coverage | Defensive edge paths untested | Low | 2A-BV | Promothesh Chatterjee | `pytest --cov=engines --cov-branch` (see latest Phase 2A-BV report) | IN_PROGRESS | None |
| L07 | Inventory persistence branch coverage | Defensive store paths untested | Low | 2A-BV | Promothesh Chatterjee | Expanded coverage report | IN_PROGRESS | None |
| L08 | Consistent multi-table evidence reads | Torn reads under concurrent writes | High | 2A-BV | Promothesh Chatterjee | Controlled 2-conn `REPEATABLE READ` proof (`test_phase2a_bv_planning_and_reads.py`) | VERIFIED | None |
| L09 | Synthetic transfer-lane assumptions | Costs/lead times/case packs are placeholders | Medium | 2A-BV | Promothesh Chatterjee | `policy/commercial_assumptions.v1.json` (`CA-12`..`CA-15`) + real tariff review | PROVISIONAL_ASSUMPTION | Retailer supply chain data |
| L10 | Missing independently observed supplier evidence | Baseline receipts are `INFERRED` from deltas | Medium | 7 | Promothesh Chatterjee | Real WMS/PO feed | EXTERNAL_VALIDATION_REQUIRED | Retailer ERP/WMS |

### Commercial Policy

| ID | Description | Impact | Severity | Planned Phase | Interim Owner | Required Evidence | Status | External Dependency |
|---|---|---|---|---|---|---|---|---|
| L11 | KVI halo assumption (`£0.30/extra unit`) | Zero halo flips all `MATCH` to `HOLD` | High | 2A-BV | Promothesh Chatterjee | `scripts/commercial_validation.py` + `CA-01` | PROVISIONAL_ASSUMPTION | Retailer basket data |
| L12 | KVI elasticity multiplier (`1.8`) | Drives KVI price-cut sensitivity | Medium | 2A-BV | Promothesh Chatterjee | `scripts/commercial_validation.py` + `CA-02` | PROVISIONAL_ASSUMPTION | Retailer sales history |
| L13 | HOLD weekly erosion (`0.0%`) | Under-prices long-run share loss | Medium | 2A-BV | Promothesh Chatterjee | Joint halo × erosion sweep + `CA-04` | PROVISIONAL_ASSUMPTION | Business sponsor |
| L14 | `OIL-006` threshold decision (`4.85% < 6.0%`) | Planted shock stays below alert threshold | Low | 2A-BV | Promothesh Chatterjee | `docs/adr-phase-2a-commercial-validation.md` + `CA-05` | EXTERNAL_VALIDATION_REQUIRED | Commercial sponsor |
| L15 | `OIL-002` display convention (`10.08%` vs `10.07435%`) | Minor display rounding divergence vs raw ratio | Low | 2A-BV | Promothesh Chatterjee | v1 retained; raw-ratio rounding planned for v2 | PROVISIONAL_DECISION | None |
| L16 | Confirmed inbound policy (`ORDERED` excluded) | Controls supply planning conservatism | Medium | 2A-BV | Promothesh Chatterjee | `CA-09` / `CA-10` + BV-01 planning separation (`009`) | PROVISIONAL_ASSUMPTION | Supply chain owner |
| L17 | Transfer profitability | Stock feasibility does not imply net profit | High | 2A-BV / 2D | Promothesh Chatterjee | `engines/commercial_economics.py` (`INV-S5` transport-only BE `£0.1371`–`£0.3657/u`) | IMPLEMENTED_ANALYSIS_ONLY | Real freight/handling costs |
| L18 | Financial uncertainty and sensitivity | Conditional model scenarios only | Medium | 2A-BV / 2C | Promothesh Chatterjee | `scripts/commercial_validation.py` deterministic sweeps | IMPLEMENTED_ANALYSIS_ONLY | Historical data |
| L19 | Product cannibalisation | Cross-SKU demand shifts unmodelled | Medium | 2C / 4 | Promothesh Chatterjee | Cross-elasticity model | DEFERRED | Retailer panel data |
| L20 | Customer offer fairness | Targeted offer ethics/compliance | Medium | 5 | Promothesh Chatterjee | Policy guardrails | DEFERRED | Legal/commercial |

### AI and Orchestration

| ID | Description | Impact | Severity | Planned Phase | Interim Owner | Required Evidence | Status | External Dependency |
|---|---|---|---|---|---|---|---|---|
| L21 | Transactional event outbox (`010`–`012`) | Reliable cross-agent eventing | High | 2B / 2B-M | Promothesh Chatterjee | All 4 producers + `clock_timestamp()` fencing + `Promothesh/mvp1` CI + fail-closed requeue + real `F04`/`F06`/`F10` | VERIFIED_MVP | Real agent consumers (2C–2E), IdP RBAC/retention (7) |
| L22 | Demand forecasting, uncertainty, risk & replenishment (Phase 2C-1..2C-8) | Replaces flat/prior demand | High | 2C-1..2C-8 | Promothesh Chatterjee | Baselines, Croston/SBA/TSB, NumPy Ridge (A/B/C), residual bootstrap quantiles, stockout/overstock risk, safety stock/replenishment, migration `013`, 3 event types, 6 read-only APIs | VERIFIED_MVP_SYNTHETIC | Real POS data, optional GBDT libs, empirical elasticity calibration |
| L23 | Inventory Allocation Agent (Phase 2D, TCS FR-4.03) | Proposes transfers/replenishment | High | 2D | Promothesh Chatterjee | Phase 2D-0 fixes + `engines/allocation.py` (exact enum + INV-S5) + LangGraph `agents/inventory/` + migration `014` + transactional approvals (`DISABLED_NO_STOCK_MOVED`) + APIs | VERIFIED_MVP_SYNTHETIC | Real supplier costs, live WMS/PO execution, Phase 2E Commercial Decision Agent |
| L24 | Commercial Decision Agent (Phase 2E, TCS FR-4.06) | Combines pricing + stock constraints | High | 2E | Promothesh Chatterjee | `engines/commercial_decision.py` + LangGraph `agents/commercial/` + migration `016` + 6 APIs (`DISABLED_NO_COMMERCIAL_ACTION_EXECUTED`) + E1–E6/E10 tests + real HTTP 2-thread concurrency test | VERIFIED_MVP_SYNTHETIC | Real POS/margin data, Commodity/Promotion/Intent agents, stakeholder sign-off |
| L25 | Multi-agent conflict resolution | Mediates competing proposals | High | 2E | Promothesh Chatterjee | Deterministic hard-constraint policy + `HOLD` fallback + escalation events implemented in Phase 2E | PARTIALLY_IMPLEMENTED | Cross-agent event orchestration with future agents (Phase 3+) |
| L26 | Commodity Intelligence Agent | Input-cost signal tracking | Medium | 3 | Promothesh Chatterjee | Agent suite | DEFERRED | Commodity feeds |
| L27 | Promotion Optimisation Agent | Promo planning | Medium | 4 | Promothesh Chatterjee | Agent suite | DEFERRED | None |
| L28 | Customer Intent Agent | Targeted offer signals | Medium | 5 | Promothesh Chatterjee | Agent suite | DEFERRED | None |
| L29 | Live Ollama validation | Optional local LLM narrative testing | Low | 6 | Promothesh Chatterjee | Live groundedness eval | DEFERRED | Local Ollama runtime |
| L30 | Model monitoring and drift | Detects silent degradation | Medium | 7 | Promothesh Chatterjee | Drift dashboard/alerts | DEFERRED | None |

### Frontend and Operations

| ID | Description | Impact | Severity | Planned Phase | Interim Owner | Required Evidence | Status | External Dependency |
|---|---|---|---|---|---|---|---|---|
| L31 | Inventory cockpit | Surfaces ATP/inbound/reconciliation UI | Medium | 2F | Promothesh Chatterjee | Browser E2E | DEFERRED | None |
| L32 | Unified executive cockpit | Cross-agent decision workspace | Medium | 6 | Promothesh Chatterjee | Browser E2E | DEFERRED | None |
| L33 | Production authentication | `AUTH_MODE=demo` uses `simulated:*` only | High | 7 | Promothesh Chatterjee | OIDC/JWT integration | EXTERNAL_VALIDATION_REQUIRED | Corporate IdP |
| L34 | Role-based access control | Category/role enforcement from IdP | High | 7 | Promothesh Chatterjee | RBAC audit | DEFERRED | Corporate IdP |
| L35 | Branch protection & review governance | `arunima/mvp-v1` currently unprotected | Medium | 2A-M / 7 | Promothesh Chatterjee | GitHub ruleset config | OPEN | Repo admin |
| L36 | GitHub Actions maintenance | Upgrade `actions/checkout@v4` & `setup-node@v4` off Node 20 warning | Low | 7 | Promothesh Chatterjee | Green CI without deprecation | OPEN | None |
| L37 | Centralized observability | Logs, metrics, tracing | Medium | 7 | Promothesh Chatterjee | Telemetry stack | DEFERRED | Hosting env |
| L38 | Backup and disaster recovery | Automated PG backups + restore drills | High | 7 | Promothesh Chatterjee | Scheduled restore test | DEFERRED | Hosting env |
| L39 | Load and resilience testing | Sustained concurrency verification | Medium | 7 | Promothesh Chatterjee | Load test report | DEFERRED | None |
| L40 | Real retailer data integration | Replaces seeded mock world | High | 7 | Promothesh Chatterjee | ETL contract + DQ checks | EXTERNAL_VALIDATION_REQUIRED | Partner retailer |
| L41 | Controlled deployment and rollback | No store price changes enabled in MVP | High | 8 | Promothesh Chatterjee | Staging rehearsal | DEFERRED | Sponsor approval |
| L42 | TCS acceptance & requirement traceability | Formal academic/industry sign-off | Medium | 8 | Promothesh Chatterjee | Final traceability pack | OPEN | TCS review |

## Phase 2A-BV Corrective Additions

| ID | Description | Resolution | Status |
|---|---|---|---|
| BV-01 | Receipt revisions overwrote planning ETA/DELAYED status | Forward migration `009_inventory_planning_separation.sql` (`revision_kind`), `inv-engine@1.3.0`, `test_phase2a_bv_planning_and_reads.py` | VERIFIED |
| BV-02 | Receipt-only legacy shipments lacked quarantine in horizon projection | `LEGACY_SHIPMENT_NO_INITIAL_REVISION` (`WARNING`), `3d/7d/14d=0` | VERIFIED |

## Phase 2A-M1 Pre-Merge Corrective Additions

| ID | Description | Resolution | Permanent Test | Status | Interim Owner |
|---|---|---|---|---|---|
| M1-01 | Populated `008→009` upgrade blocked by `trg_inv_eta_rev_append_only` (`P0001`) | Transactional `ACCESS EXCLUSIVE` single-trigger compat wrapper in `db/migrate.py`; migrations `001`–`009` unchanged | `test_m1_01_populated_008_to_009_upgrade_and_immutability`, `test_m1_01_injected_failure_rolls_back_atomically` | VERIFIED | Promothesh Chatterjee |
| M1-02 | Legacy null `eta_revision_id` receipt link could inherit `PLANNING` default | Quarantine with `LEGACY_AMBIGUOUS_RECEIPT_PROVENANCE` (`WARNING`), `3d/7d/14d=0` | `test_m1_02_null_eta_link_without_initial_plan_is_quarantined` | VERIFIED | Promothesh Chatterjee |
| M1-03 | Negative ordinary freight cost produced fake `FINANCIALLY_PROFITABLE` | Strict finite non-negative ordinary cost validation + int/bool/currency checks | `test_m1_03_negative_ordinary_costs_and_bad_types_rejected` | VERIFIED | Promothesh Chatterjee |
| M1-04 | `INV-S5` report used `OIL-001` instead of authoritative `SNK-004` | Derived directly from `build_scenario_packs()["INV-S5"]` with both donors | `test_m1_04_inv_s5_uses_authoritative_snk_004` | VERIFIED | Promothesh Chatterjee |
| M1-05 | Difference of marginal medians confused with median of paired deltas | Added `summarize_paired_deltas` & `simulate_paired_option_delta` (CRN) | `test_m1_05_paired_median_differs_from_diff_of_medians` | VERIFIED | Promothesh Chatterjee |
| M1-06 | Missing halo reconciliation, joint elasticity sweep, `OIL-006` boundaries, `OIL-002` 2dp, readiness | Implemented in `scripts/commercial_validation.py` | Determinism verified (`JSON`/`MD`) | VERIFIED | Promothesh Chatterjee |

## Phase 3-I Shared Integration & Stabilization Additions

See [phase-3i-acceptance-matrix.md](phase-3i-acceptance-matrix.md) for full `A01`–`A20` and `I01`–`I12` reconciliation. Historical entries above are preserved intact.

| ID | Description | Resolution | Evidence | Status | Owner |
|---|---|---|---|---|---|
| 3I-01 | Reviewed Indrani snapshot (`15e53e2c`) provenance, migration `019`, and cockpit integration | Fast-forward integrated onto `Promothesh/mvp1` preserving all 6 commits | `tests/unit/test_phase6b_commercial_provenance.py`, `tests/integration/test_phase6b_commercial_provenance_db.py`, `test_phase5d_malformed_recommendation_json.py` | `PASS_WITH_DOCUMENTED_LIMITATION` (no `BEFORE TRUNCATE` trigger on `commercial.recommendation`) | Promothesh Chatterjee / Indrani Dutta |
| 3I-02 | Pandas copy-on-write read-only array defect in Ridge (`ValueError: assignment destination is read-only`) | Added `copy=True` in both `fit_ridge` and `predict_ridge` in `engines/forecasting/regression.py` | `tests/unit/test_ridge_float_frame.py` + `tests/unit/test_phase2c_forecasting.py` (`13 passed`), full suite (`416 passed`) | `PASS_VERIFIED` | Promothesh Chatterjee |
| 3I-03 | FreshRetailNet-50K bounded research pilot (DuckDB 2.0.1 isolated) | Reproduced pinned `train.parquet` SHA-256 and 4 expanding windows; documented in `docs/adr-real-data-and-training-foundation.md` | Macro WAPE: Seasonal Naive `0.4126`, Prev-week Mean `0.3524`, Direct Ridge `0.3501` (`0.67%` < `1.0%` rule) | `PASS_WITH_DOCUMENTED_LIMITATION` (exploratory only; not promoted) | Promothesh Chatterjee |
| 3I-04 | Frontend branch CI gap & parallel workflow handoff | Added `Indrani/mvp1` to `.github/workflows/ci.yml` push triggers; added `docs/frontend-integration-handoff.md` and `docs/parallel-development-workflow.md` | CI workflow edit + isolated `tsc --noEmit && vite build` | `PASS_VERIFIED` (`Indrani/mvp1` must merge `Promothesh/mvp1` to receive trigger) | Promothesh Chatterjee / Indrani Dutta |
| 3I-05 | Live browser E2E walkthrough & `UI-02`–`UI-10` | Tracked in `docs/frontend-integration-handoff.md` (Indrani-owned frontend left unmodified) | Static build passed; browser E2E pending | `BLOCKED_FRONTEND_DEPENDENCY` | Indrani Dutta |
