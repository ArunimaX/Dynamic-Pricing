# UC4 Phase 5.1 Acceptance Summary

This document records the verified Phase 5.1-FINAL-R2 acceptance baseline prior to repository publication. All acceptance runs executed locally against disposable PostgreSQL 16 databases using synthetic data only.

## Verified Matrices (FINAL-R2 Baseline)

| Domain | Scope | Baseline Result |
|---|---|---|
| Backend pytest | Unit, data, integration, architecture (PG16) | **596 passed**, 0 failed, 0 errors, 0 skipped |
| Backend branch coverage | `agents`, `api`, `contracts`, `db`, `engines`, `infra`, `policy` | **90.3499%** combined (stmt `11538/12457` = `92.6226%`, branch `3208/3864` = `83.0228%`) |
| Connected five-agent acceptance | Business scenarios A–H, frozen v3 contract | **43/43** mandatory financial fields, **643/643** checks |
| Integrated CLI negative controls | Shared `scripts.r3cr2_evaluator` CLI (`NC-01..49`, `M01..09`, `X01..08`, `Y01..04`, `Z01..05`, `R01..05`) | **80/80** caught with nonzero CLI exit codes |
| Database migrations | Fresh `001→031` and populated upgrades `023–030→031` | **9/9** migration paths verified |
| Transaction concurrency | Order C matrix + controlled interleavings + carry-forward `T01–T18` | **21/21** concurrency, **81/81** interleavings, **18/18** carry-forward, **10/10** fingerprint compat |
| API & authorization | OpenAPI discovery, response schemas, auth matrix, spoof & negative controls | **63/63** ops, **171/171** cases, **441/441** auth matrix, **4/4** spoof, **16/16** negative, **7/7** mutation |
| Live full-stack Chromium | Real FastAPI + PG16 + built React cockpit + production worker | **7/7** live browser specs, **12/12** worker scenarios, valid audit chain (`102` rows) |
| Frontend suites | `vitest`, `tsc --noEmit`, `vite build`, mocked Playwright E2E | **56** unit tests, **33** mocked E2E tests |
| Recovery (dual `pg_restore`) | 5 agents, 64/64 tables populated, 2 independent restores | **46/46** source & per-restore reconciliation checks, **30/30** functional checks per restore |

## Key Financial Fixture Reference (Promotion)

Verified deterministic reference fixture (`£10.00` regular, `£9.00` promo, `£6.0050` unit cost, `80` baseline fulfilled units, `150` expected demand, `500` available stock, `£0.20/unit` funding capped at `£50.00`, `£20.00` fixed cost):

| Metric | Value |
|---|---|
| Fulfilled units | `150` |
| Supplier funding applied | `£30.00` |
| Baseline contribution | `£319.60` |
| Net contribution | `£459.25` |
| Incremental contribution | `£139.65` |
| Break-even units | `107` |

## Negative-Control Protection

The shared evaluator (`scripts/r3cr2_evaluator.py`) rejects cross-SKU substitution (`R01`), fallback demand-basis substitution (`R02`), missing promotion state deltas (`R03`), stock mismatches (`R04`), invalid action names (`R05`), SQL-fabricated competitive recommendations, digest tampering, and backend-only diagnostic mode claiming full acceptance.

## Permanent Regression Runners

- Connected acceptance & matched restoration: `python -m scripts.run_phase51_final_connected`
- Integrated negative controls: `python -m scripts.run_phase51_final_r2_negative_controls`
- Live full-stack + worker acceptance: `python -m scripts.run_live_fullstack_acceptance`
- Concurrency & migration verification: `python -m scripts.verify_concurrency_matrix`, `python -m scripts.verify_migration_upgrades`
- API acceptance: `python -m scripts.run_api_acceptance`
- Dual-restore recovery: `python -m scripts.verify_db_recovery`
