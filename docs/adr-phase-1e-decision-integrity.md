# ADR: Phase 1E — Competitive Observation & Manager Decision Integrity

- **Status:** Accepted locally on `fix/uc4-decision-integrity` (synthetic data & simulated demo identities; **not production-ready**)
- **Original baseline SHA:** `7018e31f55007f8ef2774ff3e1bc128c7f15aaf3` (`origin/arunima/mvp-v1`, PR #1 merged)
- **Policy unchanged:** `policy.competitive@1.1.0` (`gap_threshold_pct=6.0`, `margin_floor_pct=15.0`, `max_price_step_pct=12.0`, `kvi_halo_margin_per_extra_unit_gbp=0.30`, `hold_weekly_erosion_pct=0.0`)

## Decision & Defect-Closure Summary

1. **Exact raw-ratio eligibility & calendar-date observations**
   - `agents/competitive/data.py` reads full `facts.our_price` and `facts.competitor_price` histories across `[as_of - lookback + 1, as_of]` plus `core.store` count and `facts.sales_daily` coverage in **5 bounded queries** (zero per-SKU queries).
   - **Critical Phase 1E-R defect fixed:** `meets_gap_threshold()` previously defaulted to 4dp-rounded unit prices (`use_exact_source_ratio=False`). Operational code now unconditionally executes exact cross-multiplication on raw prices and pack sizes:
     `100 * our_price * competitor_pack >= (100 + threshold_pct) * competitor_price * our_pack`.
     The historical rounded check is isolated to diagnostic-only `legacy_rounded_meets_gap_threshold()` and cannot be selected by operational pricing workflows.
   - `align_dated_observations()` and `compare_competitor_candidates()` use raw `price * pack_size` cross-products for tie-breaking, preserve explicit missingness (no forward-filling), reject conflicting duplicate keys, and quarantine insufficient/invalid inputs with typed reasons and counts.
   - `response_options()` computes `MATCH`/`BEAT` targets from the raw competitor ratio prior to retail price-point rounding.
   - Full sales coverage at `(sku, store_id, sales_date)` distinguishes legitimate zero sales from missing history.

2. **Exact calculation examples & `OIL-002` display convention**
   - **£1.90 / 1.5L vs £2.39 / 2L at 6% threshold:** exact gap is **`5.9972105997...%`** (`100 * 1.90 * 2 = 380.00 < 106 * 2.39 * 1.5 = 380.010`). Diagnostic rounded 4dp unit prices (`1.2667` vs `1.1950`) yield `6.00%` (historical false positive `True`); exact operational check returns **`False`** (3-day run = `0`).
   - **£70.09 at £59.58 cost vs 15% margin floor:** exact margin `14.995006...%` displays as `15.00%`, but exact check `(70.09 - 59.58) * 100 = 1051.00 < 15 * 70.09 = 1051.35` -> **FAIL**.
   - **£1.00, cost £0.90, rival £0.89:** all options fail 15% margin floor -> fallback `HOLD` is excluded from `PENDING` and audited as `RECOMMENDATION_BLOCKED_INFEASIBLE`.
   - **`OIL-002` compatibility convention (`£3.29 / 2L` vs `£2.69 / 1.8L`):** display helper `price_gap_pct()` retains 4dp-quantized unit prices (`1.6450` vs `1.4944` -> **`10.08%`**) for compatibility with v1 contracts/tests. Exact raw ratio is **`10.07434944...%`** (`10.07%` rounded 2dp). *Recommendation for a future contract version (v2):* compute displayed gap directly from the exact raw ratio (`10.07%`) with a version bump rather than changing v1 mid-phase.

3. **Consistent gap direction, authoritative templates & LLM safety**
   - Measure preserved: `100 × (our unit price − rival unit price) / rival unit price` (e.g. £0.99 vs £0.89 -> **11.24% above rival**; rival discount from our price = **10.10%**).
   - Applied consistently across `narrator.py`, `prompts/competitive_explain_v1.md`, `RecPanel.tsx`, `Review.tsx`, `README.md`, and tests. UI reads typed `proposal` fields (never parses `evidence` prose).
   - Conditional `+` prefix prevents rendering `+-X.XX%` on negative gaps.
   - `agents/competitive/llm.py` adds `verify_semantics()` rejecting action reversals, invented certainty, and swapped existing numbers, falling back to the authoritative deterministic template.

4. **Frozen policy snapshot, durable revision conflicts & decision binding**
   - `policy.load_policy_snapshot()` validates and freezes an immutable SHA-256-fingerprinted snapshot once per cycle.
   - Migration `003_integrity_and_revisions.sql` adds nullable fingerprint columns (`policy_sha256`, `data_fingerprint`, `content_checksum`) on `recs.recommendation` and creates `recs.revision_conflict`.
   - Exact same-day replays skip cleanly; changed same-day evidence/policy records an `OPEN` revision conflict and `REVISION_CONFLICT_DETECTED` audit row without mutating approved/historical rows in place.
   - Per-SKU PostgreSQL advisory locks (`hashtextextended('national_price_sku:' || sku, 0)`) serialize overlapping national price proposals and approvals across competitors.
   - Single locked transaction with consistent lock ordering and one `business_now` read. Precedence: already decided `409` -> missing clock `503` -> expired `PENDING` commits single `RECOMMENDATION_EXPIRED` audit -> `409` (even if checksum omitted) -> out-of-scope category `403` (before checksum checks to prevent probing) -> missing `shown_checksum` on fresh `PENDING` `422` -> malformed checksum `422` -> mismatch `409` -> stale price/cost/policy/conflict/overlap `409` -> missing risk ack `422`.
   - Client `actor` in request body is ignored; server writes authenticated principal ID only.

5. **Explicit demo authentication limitations**
   - `AUTH_MODE` defaults to **`"deny"`** (fail-closed outside isolated demo/test mode).
   - `AUTH_MODE=demo` enables only unambiguously labelled **`simulated:*`** demo principals (`NOT real authentication`, no identity provider, no SSO/JWT/RBAC store). Must not be used in production.

## Final Verification Totals

- **Pytest:** **`166 passed, 0 failed`** (`21.53s`)
- **Engine coverage (`pytest --cov=engines --cov-branch --cov-report=term-missing`):**
  - `engines/competitive.py`: **`292` statements, `0` missed, `86` branches, `0` partial — `100%` coverage**
- **Frontend:** `npm ci` (`25 packages`), `npx --no-install tsc --noEmit` (exit `0`), `npm run build` (exit `0`)
- **Sensitivity (`2026-11-29`, `policy.competitive@1.1.0`):** `10` total — **`8 HOLD / 2 MATCH / 0 BEAT`**; zero-halo: **`10 HOLD`** (`SNK-004` and `SNK-006` flip `MATCH→HOLD`); `OIL-006` unchanged at `4.85% < 6.0%` pending business decision.
- **GitHub-hosted CI:** `.github/workflows/ci.yml` validated locally with `PyYAML` (`permissions: contents: read`, ephemeral PG16, pinned Python 3.12 & Node 22, no secrets/deploy). Hosted execution pending push/PR.

## Real Browser Acceptance Results (Live FastAPI + PG16 + React Cockpit)

- Verified against live backend (`http://127.0.0.1:5173`, `0` JS console errors across all journeys):
  - Initial load (`10` PENDING), `Simulated demo · simulated:demo.pricing.manager` badge, gap direction (`our unit price above`), ISO calendar dates, `Gap strength`, `Not probability of profit`, halo SKU profit vs basket contribution split.
  - Mandatory reason & risk acknowledgement gating; duplicate-click prevention on `SNK-004` (1 decision committed).
  - **Two-tab stale approval (`OIL-001`):** Tab 2 rejected (`200`); stale Tab 1 approve returned **`HTTP 409`** and displayed persistent toast `"Decision not saved (409): recommendation is already REJECTED — refreshed record."` while auto-refreshing to `Rejected`.
  - Expired item (both buttons + textarea disabled) and infeasible/blocked item (Approve disabled, Reject enabled).
  - Keyboard navigation (`ArrowDown`/`ArrowUp`/`j`/`k`).
  - Accessible `<main>` landmark wrapping `<h1>History</h1>` and intact audit timeline.
  - Textarea usability & layout at `1024×768` (`48px` height, no vertical scrollbar, zero horizontal overflow), `1280×720`, and `1440×900`.
  - Empty inbox (`All caught up` / `No price alerts need a decision right now.`).
  - Backend offline (`Offline · retrying`, `Couldn't load this. Bad Gateway`, `Try again`) and automatic recovery to `Live · updated just now`.
  - *Note:* localhost API responded faster than frame paint, so the loading skeleton was not visually captured; client-side validation blocked invalid `<3` char / unacknowledged submissions before hitting the API (`0` 422 requests in UI; API `422` paths covered by integration tests).

## Schema Compatibility, Rollback Limitations & Safe Preservation Procedure

- Migrations `001` and `002` are **untouched**.
- Migration `003_integrity_and_revisions.sql` is forward-only and purely additive (nullable columns on `recs.recommendation`, new table `recs.revision_conflict`). Tested on fresh install (`001->002->003`), v1 upgrade with `APPROVED`/`PENDING`/`EXPIRED` + approval + audit rows, repeated idempotent `migrate()`, and rollback + re-upgrade + restore (`test_rollback_export_and_restore_preserves_phase1e_data`).
- **What rollback drops (data loss warning):** rolling back `003` permanently deletes:
  1. All rows in `recs.revision_conflict`.
  2. All values in `recs.recommendation.{policy_sha256, data_fingerprint, content_checksum}`.
  *(Core v1 tables, `decisions.approval`, recommendation statuses, and append-only `audit.log` rows are preserved intact and remain hash-chained.)*
- **Mandatory export before any rollback:**
  ```sql
  \copy (SELECT id, policy_sha256, data_fingerprint, content_checksum FROM recs.recommendation WHERE content_checksum IS NOT NULL OR policy_sha256 IS NOT NULL OR data_fingerprint IS NOT NULL ORDER BY id) TO 'phase1e_rec_fingerprints.csv' CSV HEADER;
  \copy (SELECT * FROM recs.revision_conflict ORDER BY detected_at, id) TO 'phase1e_revision_conflicts.csv' CSV HEADER;
  ```
- **Rollback SQL (only after verified export):**
  ```sql
  DROP TABLE IF EXISTS recs.revision_conflict;
  ALTER TABLE recs.recommendation
      DROP COLUMN IF EXISTS content_checksum,
      DROP COLUMN IF EXISTS data_fingerprint,
      DROP COLUMN IF EXISTS policy_sha256;
  DELETE FROM public.schema_migrations
      WHERE filename = '003_integrity_and_revisions.sql';
  ```
- **Restore after re-applying `003`:** reload exported fingerprints via staging `UPDATE recs.recommendation` and reload `recs.revision_conflict` rows; verify `audit.verify_chain()` matches pre-rollback result.

## Remaining Business Assumptions (`ASSUMPTION` — unchanged)

| Key / Rule | Value | Status | Owner |
|---|---:|---|---|
| `kvi_halo_margin_per_extra_unit_gbp` | £0.30 | `ASSUMPTION` (flips `SNK-004`/`SNK-006` at £0.00) | Jayati |
| `kvi_elasticity_multiplier` | 1.8 | `ASSUMPTION` | Jayati |
| `hold_weekly_erosion_pct` | 0.0% | `ASSUMPTION` | Jayati |
| `OIL-006` gap below threshold | 4.85% < 6.0% | Pending business decision | Jayati |
| `gap_threshold_pct` / `margin_floor_pct` / `max_price_step_pct` | 6.0% / 15.0% / 12.0% | Placeholder policy rules | Jayati |

---

## Phase 1E-A1 Independent PR #2 Review Corrections

All 6 independent review findings on commit `3ecb35c` were **confirmed by failing tests first** and resolved via forward migration `004_scoped_evidence_and_stale_lifecycle.sql` (migrations `001`–`003` untouched):

1. **P0 — Competitor & Sales Evidence Freshness:** `evaluate_approvability()` now executes bounded live single-SKU evidence reads (`data.gather_sku_evidence()`) inside the approval transaction, recomputes `recommendation_evidence_fingerprint`, checks live winning competitor and threshold qualification, and rejects stale/missing/changed evidence with machine-readable `reason_codes` (`STALE_COMPETITOR_OR_SALES_EVIDENCE`, `MISSING_LIVE_COMPETITOR_EVIDENCE`, `INCOMPLETE_LIVE_SALES_COVERAGE`, `EVIDENCE_NO_LONGER_QUALIFIES`, `COMPETITOR_WINNER_CHANGED`, `STALE_MARKET_DATE`). Agent reruns now durably invalidate prior `PENDING` rows (`invalidated_at`, `invalidation_reason`, and `RECOMMENDATION_INVALIDATED_STALE_EVIDENCE` audit entry) even when zero replacement candidates are emitted.
2. **P1 — Recommendation-Scoped Fingerprints:** Separated `cycle_data_fingerprint` (full planning cycle provenance) from `recommendation_evidence_fingerprint` (canonical, order-independent SHA-256 of one SKU's product, own prices, competitor series, sales rows/coverage, windows, policy snapshot, engine version, seed, and assumptions). Changing `OIL-001` no longer conflicts unrelated `SNK-004`.
3. **P1 — Incomplete Legacy Price-Changing Proposals:** Material price changes (`recommended_option != 'HOLD'` or `current_price != new_price` or `PRICE_CHANGE`) are unconditionally blocked when missing options, prices, cost, evidence, `policy_sha256`, or complete constraint checks. Duplicate and contradictory checks return `DUPLICATE_CONSTRAINT_CHECKS` / `CONTRADICTORY_CONSTRAINT_CHECKS`.
4. **P1 — Required Live Inputs (No Silent Fallback):** Missing live `core.product`, `facts.our_price`, unit cost, competitor price, or complete sales coverage blocks approval with explicit `409` reason codes instead of falling back to historical proposal values.
5. **P2 — LLM Sentence-Level Semantic Verification:** Replaced intro-verb-only checks with independent sentence-level polarity classification (catches `"Cut the price now."` against `HOLD`, `MATCH`/`BEAT` reversals without intro verbs, multi-sentence contradictions, ambiguous alternatives, reversed `P10`/`P90` ranges, unit-price-as-profit attribution, and unsupported certainty). Fails closed to deterministic template.
6. **P2 — Authorization Ordering:** `decide()` now calls `authorize_category()` **before** status, clock, expiry, or checksum checks so out-of-scope reviewers cannot expire or mutate another category's recommendations or emit expiry audit entries.

### Phase 1E-A1 Final Verification Totals
- **Pytest:** `179 passed, 0 failed`
- **Engine coverage:** `engines/competitive.py` — `292` stmts, `0` miss, `86` branches, `0` partial (**100%**)
- **Expanded backend coverage (`--cov=engines --cov=agents --cov=api --cov=infra --cov=contracts --cov=policy --cov-branch`):** **`1,535` stmts, `82` miss, `508` branches, `38` partial — `93%` total** (`contracts/models.py`, `infra/clock.py`, `infra/db.py`, `infra/settings.py` `100%`; `data.py` `99%`; `graph.py` `95%`; `auth.py` `95%`; `repo.py` `94%`; `audit.py` `94%`; `llm.py` `93%`; `store.py` `92%`; `narrator.py` `92%`; `main.py` `91%`; `policy` `89%`).
- **Sensitivity (`2026-11-29`):** `10` total — **`8 HOLD / 2 MATCH / 0 BEAT`** (unchanged; zero-halo `10 HOLD`).
- **Browser E2E (`http://127.0.0.1:5173`, `0` console errors):** `OIL-001` showed `Blocked` badge and `Approval blocked.` banner (`EVIDENCE_NO_LONGER_QUALIFIES`) with `Approve` disabled and `Reject` enabled; unrelated `SNK-004` stayed unblocked; `#/history` showed `Record intact · 11 entries checked` and `Sunflower Oil 1L invalidated due to stale evidence (EVIDENCE_NO_LONGER_QUALIFIES)`.
- **Migration `004` rollback note:** rolling back `004` drops indexes `ix_rec_evidence_fp`, `ix_rec_agent_status_asof` and nullable columns `cycle_data_fingerprint`, `recommendation_evidence_fingerprint`, `invalidated_at`, `invalidation_reason` (export CSVs before rolling back). All v1/Phase 1E rows and append-only `audit.log` remain intact.

---

## Phase 1E-A2 Final Approval Contract, Concurrency & Recovery Closure

All **5** independent review findings on commit `4b5dd03` were confirmed by failing-first tests and closed without rewriting unrelated architecture or editing applied migrations:

1. **P1 — Required Pricing Scope Validation (`api/repo.py`):** Removed the truthy `elif sku:` bypass. Material/structured proposals now fail closed (`409`) on missing/empty/whitespace `sku`, `competitor_id`, or `category`; mismatched `scope_key`; missing `recommendation_evidence_fingerprint` (pre-004 material recommendations require regeneration); invalid/non-finite/non-positive prices (no HTTP 500); nonexistent product; inconsistent `core.product.category`; or `as_of_date > business_clock`. Legacy no-action `HOLD` stubs remain readable and distinct.
2. **P1 — Deterministic Concurrency Serialization & Invariant:**
   - *Invariant:* every material approval is attributable to an authoritative evidence version valid at the transaction's `pg_advisory_xact_lock(hashtextextended('national_price_sku:' || sku, 0))` serialization point.
   - *Coordinated supported writers:* `api/repo.decide()`, `agents/competitive/store.save()`, and `mockworld/load.load()` all acquire sorted per-SKU advisory locks. (External ad-hoc SQL writers must acquire the same advisory lock before mutating `facts.*`/`core.product` — advisory locks do not protect uncoordinated external writers.)
   - Verified deterministically using `threading.Event` and `threading.Barrier` (zero sleeps) across Cases A–E: approve-before-revision, revision-before-approve, overlapping lock hold, rolled-back revision, and two competing approvals + concurrent revision.
3. **P1 — Complete Migration 004 Export & Field-by-Field Recovery:**
   - *Quiesce writers first* (stop API & agent jobs). Export all 7 columns (`policy_sha256`, `data_fingerprint`, `content_checksum`, `cycle_data_fingerprint`, `recommendation_evidence_fingerprint`, `invalidated_at`, `invalidation_reason`) plus every `recs.revision_conflict` row (`OPEN` and `RESOLVED`) in a single repeatable-read snapshot (`BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;`).
   - Verified field-by-field exact equality (timestamps, fingerprints, invalidation reasons, conflict UUIDs, audit chain) across rollback (`004` then `003`) → reapply (`003` then `004`) → restore in `test_p1_migration_004_field_by_field_recovery`.
4. **P2 — Authoritative AI Explanation Safety:** Deterministic template is explicitly the **sole authoritative decision and numeric explanation**; optional LLM text is constrained strictly to non-contradictory supplementary notes (rejects negations, double negatives, upward price moves such as `"Raise the price now."`, reversed percentage directions, unsupported multipliers/certainty claims). UI explicitly labels optional LLM text as *non-authoritative*. Free-form prose is **not** claimed to be exhaustively verified.
5. **P2 — Structured API Error Contracts (`contracts/models.py`, `api/main.py`, `ui/cockpit/src/api.ts`):** Added typed `ApiErrorDetail(message, reason_codes, requires_regeneration)` returned across `404`/`409`/`422`/`503` (zero stack traces or raw DB internals). Frontend supports both legacy string `detail` and structured objects, mapping known codes to commercial guidance and persisting conflict toast feedback across auto-refresh.

### Phase 1E-A2 Final Totals
- **Pytest:** `196 passed, 0 failed` (`ALL_EXIT=0`)
- **Engine coverage:** `engines/competitive.py` — `292` stmts, `0` miss, `86` branches, `0` partial (**100%**)
- **Expanded backend coverage:** `1,614` stmts, `87` miss, `550` branches, `41` partial (**93%**)
- **Frontend:** `tsc --noEmit` (exit `0`), `npm run build` (exit `0`)
- **Sensitivity (`2026-11-29`):** `10` total — **`8 HOLD / 2 MATCH / 0 BEAT`**; zero-halo **`10 HOLD`**; `OIL-006` unchanged at `4.85% < 6.0%`.
- **Browser E2E (`http://127.0.0.1:5173`, `0` console errors):** verified live `OIL-001` stale banner before rerun (`EVIDENCE_NO_LONGER_QUALIFIES`), `Approve` disabled / `Reject` enabled, and two-tab `OIL-002` structured `409` (`ALREADY_DECIDED`) with persistent toast surviving refresh.
