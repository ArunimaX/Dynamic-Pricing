# ADR: Phase 2A-BV — Commercial Policy Validation, Decision Economics & Planning Separation

- **Status:** Proposed (Single-maintainer review — interim owner: `Promothesh Chatterjee`)
- **Date:** 2026-12-22
- **Scope:** Phase 2A-BV on `feature/phase-2a-inventory-foundation` (no merge, no Phase 2B, no live execution)
- **Operating model note:** Jayati, Arunima, and Indrani are temporarily unavailable. No approval is attributed to absent team members. External commercial validation and production authorization remain outstanding.

## 1. Context & Corrective Findings

### BV-01 — Shipment Planning and Receipt Separation (Commit `d1e6f12`)
`record_inbound_receipt()` previously wrote cumulative receipt revisions into `inventory.inbound_eta_revision` using the mutable `expected_arrival` from `inbound_shipment`. When `effective_shipment_state_as_of()` picked the latest revision, a receipt could resurrect an outdated ETA or mask a `DELAYED` planning status.

**Resolution:**
- Added forward-only migration `db/migrations/009_inventory_planning_separation.sql` adding `revision_kind` (`PLANNING` | `RECEIPT`) with backfill from `inbound_receipt_link.eta_revision_id` and index `ix_inv_eta_rev_planning_pit`.
- Updated `engines/inventory.py` (`CALCULATION_VERSION = "inv-engine@1.3.0"`) so `effective_shipment_state_as_of()` selects ONLY authoritative `PLANNING` revisions not referenced by `receipt_links.eta_revision_id`.
- Derived `received_qty` exclusively from eligible linked `stock_movement` rows.
- Updated `infra/inventory_store.py` so `record_inbound_receipt()` writes `revision_kind="RECEIPT"` copying ETA/expected_qty from the latest planning revision rather than the stale shipment row.
- Verified with `tests/integration/test_phase2a_bv_planning_and_reads.py` (ETA postponement `Dec 20` -> `3d=0, 7d=0, 14d=30`; `DELAYED` -> `3d=0, 7d=0, 14d=0`).

### BV-02 — Legacy Receipt-Only Inbound Quarantine (Commit `d1e6f12`)
Legacy shipments lacking an initial `PLANNING` revision cannot support bitemporal inbound projection. `project_inbound_by_horizon()` now quarantines them (`3d=0, 7d=0, 14d=0`) with `LEGACY_SHIPMENT_NO_INITIAL_REVISION` (`WARNING`).

### BV-03 — Consistent Multi-Table Evidence Reads (Commit `d1e6f12`)
Controlled 2-connection `REPEATABLE READ` test with `threading.Event` proves `load_inventory_evidence()` returns a coherent pre-commit snapshot (`0/0/0`) while a concurrent writer commits a shipment.

## 2. Commercial Economics Engine (Commit 2 — Analysis-Only)

Added zero-side-effect modules:
- `contracts/commercial_economics.py` (strict frozen Pydantic models, `Decimal` money)
- `engines/commercial_economics.py` (pure formulas: `sku_gross_profit`, `evaluate_option_economics`, `constant_elasticity_units`, `compounded_hold_erosion_units`, `evaluate_transfer_economics`)
- `policy/commercial_assumptions.v1.json` (18 items `CA-01`..`CA-18`, referencing authoritative `policy/competitive.json` without overriding it)
- `scripts/commercial_validation.py` (read-only CLI producing deterministic Markdown + JSON reports)

### Key Decision Economics
- **Competitive baseline (`2026-11-29`, `policy.competitive@1.1.0`):** `8 HOLD / 2 MATCH / 0 BEAT` (`SNK-004`, `SNK-006` are `MATCH`; zero-halo flips both to `HOLD`).
- **`OIL-006`:** `MAIN` and `DISC` both land at `£6.19` vs `£6.49` (`4.85% < 6.0%` threshold). **Decision:** keep unchanged pending sponsor review; do not tune thresholds or shocks.
- **`OIL-002`:** v1 display shows `10.08%` vs exact raw ratio `10.07435%`. **Decision:** retain v1 compatibility for current MVP; adopt raw-ratio rounding in v2.
- **`INV-S5` transfer economics (`SYNTHETIC`):** transferring `40` units (4×10 case pack) to cover `35` recovered sales costs `£4.80` (`£0.12/u`) to `£12.80` (`£0.32/u`) in freight alone. Transport-only break-even unit contribution is `£0.1371`–`£0.3657/unit`. Classified `INSUFFICIENT_FINANCIAL_EVIDENCE` because handling, donor opportunity loss, and incremental holding costs are absent.

## 3. Real-Retailer Calibration Plan (Required Before Production)
1. **Multi-item POS basket transactions** -> empirical `kvi_halo_margin_per_extra_unit_gbp` (`CA-01`).
2. **Longitudinal price/volume panel with promo & rival controls** -> category elasticity priors & KVI multiplier (`CA-02`, `CA-03`).
3. **Competitor gap duration vs retention history** -> `hold_weekly_erosion_pct` (`CA-04`).
4. **Supplier OTIF & lead-time SLA** -> `CONFIRMED_INBOUND_STATUSES` & overdue policy (`CA-09`, `CA-10`).
5. **Carrier tariff card, DC handling costs, & SKU master** -> full transfer profitability (`CA-12`..`CA-15`, `CA-18`).
6. **Live WMS goods-receipt feed** -> replace `INFERRED` baseline receipts (`CA-17`).

## 4. Provisional Single-Maintainer Decision Summary (`Promothesh Chatterjee`)

| Item | Proposed Provisional Decision | Status | External Validation Required |
|---|---|---|---|
| `kvi_halo_margin_per_extra_unit_gbp` | Retain `£0.30/extra unit` for synthetic MVP | `PROVISIONAL` | Multi-item POS basket data |
| `kvi_elasticity_multiplier` | Retain `1.8` for synthetic MVP | `PROVISIONAL` | Price/volume panel |
| `hold_weekly_erosion_pct` | Retain `0.0%` baseline (sensitivity reported) | `PROVISIONAL` | Sponsor retention data |
| `OIL-006` threshold | Keep `6.0%` threshold (no shock tuning) | `PROVISIONAL` | Commercial sponsor |
| `OIL-002` rounding | Keep v1 display; adopt raw ratio in v2 | `PROVISIONAL` | None (internal v2 spec) |
| `CONFIRMED_INBOUND_STATUSES` | Retain `{CONFIRMED, IN_TRANSIT, PARTIALLY_RECEIVED}` | `PROVISIONAL` | Supplier OTIF history |
| `INV-S5` profitability | Report transport-only break-even; do NOT call profitable | `MATHEMATICALLY_VERIFIED` | Carrier/handling cost card |
| Phase 2B outbox migration | Renumber planned outbox to `010_event_outbox.sql` | `PLANNED` | None |

## 5. Phase 2A-M1 Bounded Pre-Merge Corrections

- **M1-01 (Populated `008→009` upgrade):** Confirmed `SQLSTATE P0001` from `trg_inv_eta_rev_append_only`. Fixed in `db/migrate.py` with a single-transaction `ACCESS EXCLUSIVE` lock disabling and immediately re-enabling only `trg_inv_eta_rev_append_only` around the unmodified `009_inventory_planning_separation.sql` text (never uses `session_replication_role`). Verified upgrade, idempotency, injected-failure atomic rollback, and post-upgrade `UPDATE`/`DELETE` rejection in `tests/integration/test_phase2a_m1_migration_and_provenance.py`.
- **M1-02 (Legacy receipt provenance):** Shipments with null `eta_revision_id` receipt links and no `is_initial=True` planning revision are quarantined (`3d/7d/14d=0`) with `LEGACY_AMBIGUOUS_RECEIPT_PROVENANCE` (`WARNING`).
- **M1-03 (Financial input validation):** Ordinary costs (`unit_transfer_cost`, `handling_cost_total`, `donor_opportunity_loss`, `incremental_holding_cost`, `additional_incremental_costs`) must be finite non-negative `Decimal` values; booleans coerced as ints and invalid currency codes are rejected; legitimate negative `unit_sales_contribution` remains permitted.
- **M1-04 (`INV-S5` traceability):** `_inv_s5_transfer_economics()` now derives directly from `mockworld.inventory_scenarios.build_scenario_packs()["INV-S5"]` (`SNK-004`, not `OIL-001`), reporting both constrained (`ST-M01`, `30`) and feasible alt (`WH-CENT01`, `40`) donors.
- **M1-05 (Paired uncertainty):** Added CRN paired delta diagnostics (`summarize_paired_deltas`, `simulate_paired_option_delta`) reporting mean, P10/P50/P90, `P(Δ>0)`, `P(Δ<0)`, `P(Δ=0)`, conditional mean loss, and `E[min(Δ,0)]`, separate from marginal median differences.
- **M1-06 (Report completeness):** Added `OIL-001` point vs grid-switch reconciliation (`£0.3057` vs `£0.31`), joint halo × elasticity sweep, `OIL-006` exact `x.x9` boundaries (`£6.09` / `£6.59`), `OIL-002` exact 2dp (`10.07%`), and elasticity evidence readiness summary.
