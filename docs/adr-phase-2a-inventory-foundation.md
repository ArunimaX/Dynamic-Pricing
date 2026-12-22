# ADR: Phase 2A — Inventory Data Architecture, Stock Movement Ledger & Reproducible Evidence

- **Status:** Implemented locally on `feature/phase-2a-inventory-foundation` (NOT committed/pushed/merged; synthetic data only; **not production-ready**)
- **Base SHA:** `b2a04cbc517f2d1c99c36c08a1dbc83284d4564f` (`origin/arunima/mvp-v1`, PR #2 merged)
- **Original competitive world version preserved:** `w1-44d77103e6` (`mockworld/config.py` and `mockworld/generate.py` **untouched**)
- **Inventory scenario pack version:** `inv-pack-v1.0.0` (`mockworld/inventory_scenarios.py`)
- **Calculation engine version:** `inv-engine@1.0.0` (`engines/inventory.py`)
- **Schema version:** `1.0.0` (`contracts/inventory.py`)

---

## 1. Business Objective & TCS FR-4.03 Mapping

Phase 2A establishes the **immutable, point-in-time reproducible inventory evidence foundation** required before implementing the Inventory AI Agent, forecasting engine, commercial orchestrator, or event outbox (Phase 2B+).

| TCS FR-4.03 Capability | Phase 2A Artifact |
|---|---|
| Multi-echelon location model (stores + DCs) | `inventory.location` (links `STORE` rows directly to `core.store` without duplication) |
| Inter-location lane constraints | `inventory.transfer_lane` (lead time, capacity, case pack, unit cost, `is_assumption=true`) |
| Tamper-resistant stock ledger | `inventory.stock_movement` (append-only, idempotent, signed, compensating reversals only) |
| ATP & reservation accounting | `inventory.reservation` + `engines.inventory.compute_atp()` (preserves negative `raw_atp`) |
| Inbound visibility & partial receipt tracking | `inventory.inbound_shipment`, `inventory.inbound_eta_revision`, `inventory.inbound_receipt_link` |
| Reproducible point-in-time snapshots | `inventory.snapshot` (dual-cutoff `business_cutoff` / `knowledge_cutoff` + SHA-256 fingerprint) |
| Explicit reconciliation | `inventory.reconciliation` (never silently manufactures adjustments) |
| Typed agent-safe contracts | `contracts/inventory.py` (no `mockworld` import allowed in `agents/`, `engines/`, `api/`, `infra/`) |

---

## 2. Database Schema (`005_inventory_foundation.sql`)

Forward-only additive migration creating schema `inventory`. Migrations `001`–`004` are **untouched**.

```mermaid
erDiagram
    core_product ||--o{ inventory_stock_movement : sku
    core_store ||--o| inventory_location : store_id
    inventory_location ||--o{ inventory_transfer_lane : origin_or_dest
    inventory_location ||--o{ inventory_stock_movement : location_id
    inventory_location ||--o{ inventory_reservation : location_id
    inventory_location ||--o{ inventory_inbound_shipment : dest_or_origin
    inventory_stock_movement ||--o| inventory_stock_movement : reverses_movement_id
    inventory_inbound_shipment ||--o{ inventory_inbound_eta_revision : shipment_id
    inventory_inbound_shipment ||--o{ inventory_inbound_receipt_link : shipment_id
    inventory_stock_movement ||--o| inventory_inbound_receipt_link : movement_id
    inventory_location ||--o{ inventory_snapshot : location_id
    inventory_location ||--o{ inventory_reconciliation : location_id
```

### Immutability & Integrity Triggers
- `inventory.forbid_change()` blocks `UPDATE`, `DELETE`, and `TRUNCATE` on `stock_movement`, `inbound_eta_revision`, `inbound_receipt_link`, `snapshot`, and `reconciliation` (and blocks `DELETE`/`TRUNCATE` on `reservation`, and `TRUNCATE` on `inbound_shipment`).
- `inventory.validate_reversal()` enforces: target exists, target is not itself a `REVERSAL`, matching `(sku, location_id, scenario_id)`, `quantity = -orig.quantity`, `event_time >= orig.event_time`. `UNIQUE(reverses_movement_id)` blocks repeated reversals.
- `inventory.validate_reservation_transition()` locks identity/quantity/time fields and permits transitions only from `ACTIVE` → `EXPIRED | RELEASED | CONSUMED`.
- `inventory.validate_receipt_link()` locks the parent shipment `FOR UPDATE`, rejects cancelled shipments, verifies scope and movement type/quantity, and prevents cumulative linked receipts from exceeding `ordered_qty`. `UNIQUE(movement_id)` prevents receipt double-counting.
- Database `CHECK` constraints enforce:
  - Movement signs (`OPENING_BALANCE >= 0`; `SUPPLIER_RECEIPT|TRANSFER_IN|RETURN > 0`; `SALE|TRANSFER_OUT|WASTE|SHRINKAGE < 0`; `ADJUSTMENT|REVERSAL <> 0`)
  - `raw_atp = physical_stock - reserved_stock - unavailable_stock`
  - `usable_atp = GREATEST(0, raw_atp)`
  - `commercially_available = GREATEST(0, usable_atp - safety_stock)`
  - `difference = observed_stock - expected_stock`
  - `origin_location_id <> destination_location_id`

---

## 3. Inventory Accounting Equations (`engines/inventory.py`)

Pure Python (`Decimal` money, integer units, zero DB/LLM/network/mockworld imports):

1. **Closing Stock Identity:**
   ```text
   closing_stock = opening_balance
                 + supplier_receipts + transfers_in + returns
                 + sales + transfers_out + waste + shrinkage   (stored signed negative)
                 + adjustments + reversals_net
   ```
   Compensating `REVERSAL` movements remain alongside originals; duplicate reversals are rejected.

2. **ATP & Commercial Availability (negative stock never hidden):**
   ```text
   raw_atp                = on_hand - active_reservations - unavailable_stock
   usable_atp             = max(0, raw_atp)
   commercially_available = max(0, usable_atp - safety_stock)
   ```
   Confirmed inbound is **never** added to `on_hand` or `raw_atp`; it is projected separately per horizon (`3d`, `7d`, `14d`), excluding `CANCELLED`, `RECEIVED`, and `DELAYED` shipments.

3. **Transfer Conservation:**
   ```text
   in_transit_qty(transfer_ref) = dispatched_qty - received_qty >= 0
   ```
   At dispatch, origin `on_hand` decreases and `in_transit_qty` increases; at receipt, `in_transit_qty` decreases and destination `on_hand` increases. Any `received_qty > dispatched_qty` triggers `TRANSFER_CONSERVATION_VIOLATION` (`ERROR`).

---

## 4. Existing Baseline Generator Audit & Reconstruction

Audited against `mockworld/config.py` and `mockworld/generate.py` (`world_version = w1-44d77103e6`, seed `42`, `56` days `2026-10-05` to `2026-11-29`):

- **Opening stock:** `int(round(base * ORDER_UP_TO_DAYS))` (`ORDER_UP_TO_DAYS = 12`).
- **Replenishment policy:** `REORDER_POINT_DAYS = 4`, `ORDER_UP_TO_DAYS = 12`, `REPLENISH_LEAD_DAYS = 2`.
- **Sales:** `Poisson(base * weekday * rel ** elasticity)` capped by `on_hand` (`min(demand, on_hand)`). Hidden ground-truth demand is **not** exposed to agents.
- **Diagnostic verification (exact match to independent reference):**
  - SKU-store series: `60` (`20 × 3`)
  - Stock observations: `3,360`
  - Consecutive transitions: `3,300`
  - Positive inferred receipt events: `331` (`59,616` total units)
  - Negative unexplained differences: `0`
  - Closing zero-stock days: `0`
  - Total observed sales units: `67,745`
  - First-day implied opening before sales (`2026-10-05`): `15,544` units (min closing `6`, max closing `797`)
- **Inferred vs Observed classification:**
  - `facts.sales_daily` → `SALE`, `evidence_origin = OBSERVED`
  - Day 0 opening balance (`closing_0 + units_0`) → `OPENING_BALANCE`, `evidence_origin = INFERRED` (reconciliation status `UNKNOWN_OPENING`; pre-history PO/arrival unknown)
  - Positive daily transitions (`closing_t - closing_{t-1} + units_t > 0`) → `SUPPLIER_RECEIPT`, `evidence_origin = INFERRED` (supplier identity, PO number, and exact arrival clock unknown)
  - Negative unexplained transitions → surfaced as `DISCREPANCY` reconciliation rows (never silently absorbed).

---

## 5. Point-in-Time Correctness (Dual-Time Model)

Every operational record carries both:
- **`event_time` / `effective_at`** — when the physical/business event occurred
- **`available_at`** — when the system first knew about it (knowledge time)

Snapshot generation filters strictly on `event_time <= business_cutoff` AND `available_at <= knowledge_cutoff`:
- Late-arriving receipts and backdated corrections are excluded until `knowledge_cutoff >= available_at`.
- Reservation releases/consumptions carry `released_available_at` / `consumed_available_at` so late-reported releases remain active under earlier cutoffs.
- Inbound shipments evaluate the latest `inbound_eta_revision` known at `(business_cutoff, knowledge_cutoff)`.
- Regenerating a snapshot at its original cutoffs yields the exact same `evidence_fingerprint` and deterministic `snapshot_id`.

### Scoped Evidence Fingerprint
Canonical SHA-256 over `calculation_version`, `sku`, `location_id`, `scenario_id`, `business_cutoff`, `knowledge_cutoff`, `unavailable_stock`, `safety_stock`, `horizons_days`, and canonically sorted movements/reservations/effective-shipment-states. Independent of row ordering, unrelated SKUs/locations, and volatile wall-clock timestamps.

---

## 6. Synthetic Inventory Scenarios (`INV-S0` .. `INV-S9`)

Separately versioned in `mockworld/inventory_scenarios.py` (`inv-pack-v1.0.0`). Fixtures and expected balances only — no automated recommendations, pricing, or transfers.

| ID | Description | Key Expected Balance |
|---|---|---|
| `INV-S0` | Healthy stock | `OIL-001` @ `ST-N01`: phys `242`, res `12`, ATP `230`, comm `210` (`OK`) |
| `INV-S1` | Regional shortage | `OIL-002` @ `ST-N01`: phys `18`, res `6`, unavail `5`, ATP `7`, comm `0`, inb `3d=0 / 7d=80` |
| `INV-S2` | Warehouse surplus | `SNK-004` @ `WH-CENT01`: phys `720`, unavail `10`, ATP `710`, comm `660`, in-transit out `0` |
| `INV-S3` | Delayed supplier shipment | `OIL-004` @ `ST-N01`: phys `30`, inb `3d/7d/14d=0` (`WARNING`, ETA revision `DELAYED`) |
| `INV-S4` | Excess active reservations | `SNK-006` @ `ST-N01`: phys `30`, res `45`, unavail `5`, raw ATP **`-20`**, usable `0`, comm `0` (`WARNING`) |
| `INV-S5` | Competitor undercut + thin stock | `SNK-004` @ `ST-N01`: phys `120`, res `20`, unavail `0`, safety `10`, ATP **`100`**, comm **`90`**; HOLD `85` / MATCH `125` → incremental **`35`**; donor spare `30` (case pack `10`) → shortage **`5`**; post-horizon shipment excluded; feasible alt donor spare `40` → shortage **`0`** |
| `INV-S6` | Reconciliation discrepancy | `OIL-007` @ `ST-N01`: expected `85`, observed `78`, diff **`-7`** (`DISCREPANCY`) |
| `INV-S7` | In-transit transfer | `SNK-001`: `WH-CENT01` `150` + `ST-N01` `30` + in-transit `50` = **`230`** (`conserved=true`) |
| `INV-S8` | Demand spike | `SNK-008` @ `ST-S01`: phys `0`, ATP `0`, comm `0` |
| `INV-S9` | Perishable overstock | `SNK-009` @ `ST-M01`: phys `320` (after `WASTE -12`, `SHRINKAGE -3`), unavail `20`, ATP `300`, comm `285` |

---

## 7. Loader Compatibility & Concurrency Guarantees

- `mockworld/load.py` **no longer executes `TRUNCATE ... CASCADE`** in ordinary loads.
  - Empty DB → initial bulk `COPY`.
  - Different `world_version` → raises `WorldVersionConflict` (never overwrites history).
  - `mode="replay"` or any existing immutable `inventory.*` rows → strictly non-destructive `INSERT ... ON CONFLICT DO NOTHING`.
  - Same `world_version` with no immutable `inventory.*` rows → non-cascading refresh of `core.*`/`facts.*` preserving `recs.*`, `decisions.*`, `audit.*`.
  - `mode="reset"` requires `allow_destructive_reset=True` **and** refuses if immutable inventory rows exist.
- `db/migrate.py` places `"inventory"` first in `APP_SCHEMAS` for disposable `migrate(..., reset=True)`.
- Shared sorted per-SKU advisory-lock protocol `pg_advisory_xact_lock(hashtextextended('national_price_sku:' || sku, 0))` across `api/repo.decide()`, `agents/competitive/store.save()`, `mockworld/load.load()`, and `infra/inventory_store.py`.

---

## 8. Migration, Rollback & Recovery Procedure

- `005_inventory_foundation.sql` is purely additive; rollback affects only schema `inventory`.
- **Mandatory export before any rollback on non-disposable DBs:** export all `inventory.*` tables (`location`, `transfer_lane`, `stock_movement`, `reservation`, `inbound_shipment`, `inbound_eta_revision`, `inbound_receipt_link`, `snapshot`, `reconciliation`) in FK order.
- **Rollback SQL (disposable / after verified export only):**
  ```sql
  DROP SCHEMA IF EXISTS inventory CASCADE;
  DELETE FROM public.schema_migrations WHERE filename IN ('005_inventory_foundation.sql', '006_inventory_hardening.sql');
  ```
- Reapply with `python -m db.migrate`, then restore exported records in FK order and verify `evidence_fingerprint` equality field-by-field.

---

## 9. Remaining Synthetic Assumptions (`ASSUMPTION`)

- All transfer lane parameters (`lead_time_days`, `max_capacity_units`, `case_pack_units = 10`, `unit_transfer_cost` GBP `0.12–0.32`) are synthetic placeholders (`is_assumption=true`).
- All `INV-S0`–`INV-S9` quantities, safety stocks, reservations, and ETAs are synthetic test fixtures — not production defaults.
- **Stock availability does not establish financial profitability:** `INV-S5` demonstrates physical/transfer feasibility only (e.g., alternative donor spare `40` resolves the `35`-unit shortage without proving transfer cost or margin impact makes `MATCH` profitable).
- All Phase 1E competitive assumptions (`kvi_halo_margin_per_extra_unit_gbp = £0.30`, `kvi_elasticity_multiplier = 1.8`, `hold_weekly_erosion_pct = 0.0%`, `OIL-006 = 4.85% < 6.0%`) remain **unchanged**.

---

## 10. Phase 2B Architecture Handoff

Phase 2B (Inventory Agent + Event Outbox) should build directly on top of Phase 2A without modifying `005` or `006`:
1. Add forward migration `007_event_outbox.sql` (`outbox.event`) publishing `INVENTORY_SNAPSHOT_CREATED`, `INVENTORY_DISCREPANCY_DETECTED`, and `INBOUND_DELAY_RECORDED`.
2. Implement `agents/inventory/` consuming `infra/inventory_store.load_inventory_evidence()` + `engines/inventory.build_snapshot()` (never importing `mockworld` or `agents.competitive`).
3. Keep commercial pricing vs inventory constraint coordination database-mediated (reading immutable `inventory.snapshot` + `recs.recommendation` under shared per-SKU advisory locks).

---

## 11. Phase 2A-R Hardening Audit Additions

- **Confirmed & Fixed Defects:**
  1. **Conflicting duplicate idempotency silent-skip** (`infra/inventory_store.py`): `append_movements()`, `insert_reservations()`, `insert_shipments()`, `record_inbound_receipt()`, and `persist_snapshot()` previously returned `skipped=1` on conflicting payloads. Now verify all canonical fields on conflict and raise `IdempotencyConflictError` (rolling back the entire transaction atomically).
  2. **Cross-world reversal & receipt-link validation** (`db/migrations/006_inventory_hardening.sql`, forward migration leaving `005` untouched): `inventory.validate_reversal()` and `inventory.validate_receipt_link()` now reject `world_version` mismatches.
  3. **Python reversal scope/world/time checks** (`engines/inventory.py`): `compute_closing_stock()` now validates matching `sku`, `location_id`, `scenario_id`, `world_version`, and `event_time >= orig.event_time`.
  4. **Receipt-before-dispatch conservation check** (`engines/inventory.py`): `compute_transfer_conservation()` flags `conserved=False` when `TRANSFER_IN` precedes `TRANSFER_OUT` for a `transfer_ref`.
  5. **Dataset integrity beyond `world_version`** (`mockworld/load.py`): `_verify_stored_world_matches()` verifies row counts AND canonical SHA-256 content hashes for all 7 `core.*`/`facts.*` tables during replay, raising `DatasetIntegrityError` on modified sales, deleted prices, or missing snapshots.
- **Disproved Finding:** Initial inspection suspected `received - (-m.quantity)` in `compute_transfer_conservation()` doubled `TRANSFER_IN` reversals; algebraically `m.quantity = -Q` yields `Q - (+Q) = 0`. Simplified to `+ m.quantity` and verified with unit test.
- **Final Verified Metrics (Phase 2A-R):**
  - Baseline arithmetic identity: `15,544 + 59,616 - 67,745 = 7,415` (`60` series, `3,360` stock rows, `3,300` transitions, `331` inferred receipts).
  - Tests: **`219 passed, 0 failed`**.
  - Coverage: `engines/competitive.py` **`100%`**, `engines/inventory.py` **`97%`**, `contracts/inventory.py` **`98%`**, `infra/inventory_store.py` **`91%`**, expanded backend **`94%`**.
  - Full 9-table export → rollback (`006` + `005`) → reapply → restore passed with exact field-by-field equality and intact Phase 1E audit chain.

---

## 12. Phase 2A-A1 Independent Review Remediation (`inv-engine@1.1.0`, Migration `007`)

Phase 2B's future transactional event outbox must use **`008_event_outbox.sql`** (`007_inventory_temporal_integrity.sql` is reserved exclusively for Phase 2A-A1 corrective hardening; migrations `001`–`006` remain **untouched**).

| Finding | Affected Code | Corrective Mechanism | Regression Test | Result |
|---|---|---|---|---|
| **A** Snapshot evidence completeness | `engines/inventory.py`, `infra/inventory_store.py` | Bumped to `inv-engine@1.1.0`; `build_snapshot()` collects eligible counterparty transfer legs & reversals affecting `location_id` and hashes them in `compute_evidence_fingerprint()`; `load_inventory_evidence()` loads matching counterparty rows | `test_correction_a_origin_fingerprint_tracks_counterparty_transfer_evidence`, `test_correction_d_e_f_isolation_counterparty_reload_and_full_idempotency` | PASS |
| **B** Bitemporal shipment reconstruction | `007_inventory_temporal_integrity.sql`, `contracts/inventory.py`, `engines/inventory.py`, `infra/inventory_store.py` | Added `is_initial` flag + partial unique index on `inventory.inbound_eta_revision`; `insert_shipments()` persists immutable initial state; `effective_shipment_state_as_of()` never falls back to mutable later-state rows; legacy un-versioned partial/received rows emit `LEGACY_SHIPMENT_NO_INITIAL_REVISION` | `test_correction_b_bitemporal_shipment_reconstruction_after_receipt_reload` | PASS |
| **C** Transfer prefix conservation | `engines/inventory.py` | Replaced final-balance-only check with chronological prefix replay using deterministic simultaneous-timestamp ordering (`TRANSFER_OUT` → `REVERSAL(TRANSFER_IN)` → `TRANSFER_IN` → `REVERSAL(TRANSFER_OUT)`); records `min_in_transit_qty` and `violation_time` | `test_correction_c_transfer_prefix_conservation_catches_intermediate_deficit` | PASS |
| **D** World-version isolation | `engines/inventory.py`, `infra/inventory_store.py` | Required explicit non-empty `world_version` (not `'unknown'`) in `build_snapshot()`, `reconcile_stock_balance()`, and `reconstruct_baseline_series()`; filtered all helpers and DB loads by `world_version` | `test_correction_d_world_version_isolation_and_required_world_version`, `test_correction_d_e_f_isolation_counterparty_reload_and_full_idempotency` | PASS |
| **E** Reservation temporal fingerprints | `engines/inventory.py`, `007_inventory_temporal_integrity.sql` | `_reservation_effective_state()` strips ineligible future/late-reported `released_at`/`consumed_at` timestamps before hashing; DB trigger locks metadata and previously recorded terminal timestamps | `test_correction_e_reservation_late_release_keeps_historical_fingerprint_identical`, `test_correction_d_e_f_isolation_counterparty_reload_and_full_idempotency` | PASS |
| **F** Complete idempotency enforcement | `infra/inventory_store.py` | Enforced full-field conflict checks raising `IdempotencyConflictError` across `persist_snapshot()` (all 17 fields), `persist_reconciliations()`, `insert_shipments()` (against immutable `is_initial` revision), `record_inbound_receipt()` (rejects unlinked movements), and `append_eta_revision()` | `test_correction_d_e_f_isolation_counterparty_reload_and_full_idempotency` | PASS |
| **G** Confirmed inbound policy | `engines/inventory.py` | `ASSUMPTION — pending business validation by Jayati`: explicit `CONFIRMED_INBOUND_STATUSES = {CONFIRMED, IN_TRANSIT, PARTIALLY_RECEIVED}`; excludes `ORDERED`, `DELAYED`, `CANCELLED`, `RECEIVED`, and overdue (`eta <= bc`) | `test_correction_g_confirmed_inbound_policy_and_horizon_boundaries` | PASS |

---

## 13. Phase 2A-A2 Final Receipt Evidence & Legacy Recovery (`inv-engine@1.2.0`, Migration `008`)

Phase 2B's future transactional event outbox must use **`009_event_outbox.sql`** (`008_inventory_receipt_evidence.sql` binds `inbound_receipt_link.eta_revision_id` to `inbound_eta_revision.revision_id`; migrations `001`–`007` remain **untouched**).

- **A2-01 Out-of-order partial receipts:** `effective_shipment_state_as_of()` computes `received_qty` directly from individually eligible linked `stock_movement` rows (`event_time <= bc AND available_at <= kc`, netting eligible reversals) rather than cumulative `received_qty` cached on an ETA revision. Verified all four cutoff combinations (`Dec 4/4 -> 0/100`, `Dec 4/7 -> 30/70`, `Dec 5/5 -> 40/60`, `Dec 7/7 -> 70/30`) from PostgreSQL reload.
- **A2-02 Quality-inclusive snapshot identity:** canonical structured `quality_issues` (`code`, `severity`, `sku`, `location_id`, `ref`) are included in `compute_evidence_fingerprint()` so `OK` vs `WARNING` (e.g., legacy excluded shipment) cannot share a snapshot ID.
- **A2-03 Legacy shipment diagnostics:** added read-only [diagnose_legacy_shipments.py](file:///C:/Users/PromotheshChatterjee/Documents/GitHub/uc4-inventory-foundation/scripts/diagnose_legacy_shipments.py) classifying recoverable vs quarantined pre-007 shipments without fabricating historical ETAs or statuses.
- **A2-04 Receipt replay identity:** `record_inbound_receipt()` persists and validates `eta_revision_id` on `inventory.inbound_receipt_link`, rejecting replays with changed revision IDs.
- **A2-05 Consistent multi-table reads:** `load_inventory_evidence()` executes inside `REPEATABLE READ` isolation so all five table reads share one atomic MVCC snapshot.
- **Operating model & limitation register:** see [uc4-limitations-and-resolution-register.md](file:///C:/Users/PromotheshChatterjee/Documents/GitHub/uc4-inventory-foundation/docs/uc4-limitations-and-resolution-register.md) (`L01`–`L42`, interim owner: Promothesh Chatterjee).
