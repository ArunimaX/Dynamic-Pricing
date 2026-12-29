# UC4 Phase 5.1 — Independent Review Handoff

**GOVERNANCE STATUS:** STAGE A COMPLETE (LOCAL, UNCOMMITTED, UNSTAGED).  
**PUBLICATION STATUS:** **DISABLED** — awaiting explicit post-review user authorization.

- **Original `origin/main` SHA:** `3707b3fa1c55b8285fef92cb77a957cb4302e615`
- **Local verification branch:** `integration/phase-5-1-final` (unchanged HEAD `3707b3fa1c55b8285fef92cb77a957cb4302e615`)
- **Isolated worktree:** `<HOME>/Documents/GitHub/uc4-phase51-final`
- **Staged files:** `0` | **Commits created:** `0` | **Remote changes:** `0`
- **Protected file (`docs/assumptions.md` in original worktree):** preserved byte-identical (`62923D34C62B860378A7385D9C40165D616F0B1B199B716D0D3A742D6F1B9FB4`)

## Key Engineering Corrections
See `docs/phase-5-1-defect-register.md` for D01–D18 root causes, fixes, and regression test IDs:
- D01: Removed silent baseline demand fallback in `engines/promotion.py::generate_promotion_grid`.
- D02: Added authoritative ledger/snapshot stock ceiling in `agents/promotion/data.py` & `consumer.py`.
- D03: Recomputed verified supplier funding dynamically against capped commercial fulfillment (`PROMOTE → HOLD_CURRENT_PRICE` reversal proven).
- D04: Enforced remaining-budget ceiling `min(auth_limit - committed, caller_limit)` inside category lock.
- D05: Committed durable reservation expiry (`mark_reservation_expired_if_due`), normalized `<= now()`, joined `draft-plans`.
- D06/D07: Added `--discover --dry-run` mode to `scripts/plan_promotions.py` (never invents demand).
- D08: Verified `10/10` repeated concurrent `£300` vs `£300` approvals against `£500` cycle budget.
- D09: Added integrated `Promotions` workspace tab to `ui/cockpit/` using real `/api/promotion/*` APIs.
- D11: Executed live API matrix with real persisted UUIDs (`42/42` GET `200`, anonymous `/api/promotion/summary` `403`, `/api/health` `200`).
- D14: Verified two-DB `pg_dump`/`pg_restore` across `63` total tables (`39` populated, `20` `audit.log` rows, `0` mismatches).
- D18: Added 25 genuinely distinct executable commodity engine scenarios.

## Remaining External / Out-of-Scope Limitations
- Physical execution remains **disabled** (`DISABLED_NO_COMMERCIAL_ACTION_EXECUTED` / `DISABLED_NO_PROMOTION_EXECUTED`).
- Demo principals (`simulated:true`) are not enterprise SSO/RBAC.
- Real retailer calibration, supplier contract verification, and causal promotion elasticity require real retailer data.
- FreshRetailNet-50K `eval.parquet` was NOT accessed; frozen Phase 4 protocol untouched.
- Customer Intent Agent (`FR-4.05`) remains a future Phase 6 deliverable.
- Dedicated live non-mocked Playwright runner against FastAPI + PG16 is documented for Stage B/Phase 6; this run executed all `29/29` fixture Playwright e2e tests alongside live `TestClient` API matrix & `494` PG16 pytest tests.

## Reproducible Verification Commands
```powershell
python -m pip check
python -m compileall agents api contracts db engines infra scripts
python -m pytest -q -ra --cov=engines --cov=agents --cov=api --cov=contracts --cov=infra --cov=policy --cov-branch
cd ui/cockpit && npm ci --no-audit --no-fund && npm run test:unit && npm run typecheck && npm run build && npm run test:e2e
```
