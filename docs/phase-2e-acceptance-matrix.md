# Phase 2E Acceptance & Traceability Matrix

| Req ID | Description | Implementation | Test / Command | Status |
|---|---|---|---|---|
| R01 | Authoritative donor availability & HTTP lock | `infra/inventory_recommendation_store.py` | `test_2e0c_http_concurrent_donor_approvals_enforce_server_side_capacity` | IMPLEMENTED_AND_VERIFIED |
| R02 | Inventory Agent CLI & workflow | `agents/inventory/graph.py`, `__main__.py` | `python -m agents.inventory --as-of 2026-11-29 --dry-run` | PARTIALLY_IMPLEMENTED (CLI uses example scope; live DB evidence loader queued) |
| R03 | Inventory event publication | `contracts/events.py`, `infra/inventory_recommendation_store.py` | `test_inventory_agent_e2e_persistence_approval_audit_and_no_stock_moved` | PARTIALLY_IMPLEMENTED (event publication verified; registered worker consumer queued) |
| R04 | Replenishment & combined actions | `engines/replenishment.py`, `engines/allocation.py` | `test_phase2c_inventory_risk_and_replenishment.py`, `test_inv_s5_scenario_a_and_b_exact_arithmetic` | IMPLEMENTED_AND_VERIFIED |
| R05 | Commercial evidence consolidation | `agents/commercial/graph.py`, `infra/commercial_decision_store.py` | `test_commercial_agent_e2e_persistence_api_approval_and_audit` | IMPLEMENTED_AND_VERIFIED |
| R06 | Commercial event publication | `contracts/events.py`, `infra/commercial_decision_store.py` | `test_commercial_agent_e2e_persistence_api_approval_and_audit` | PARTIALLY_IMPLEMENTED (publication verified; registered consumer queued) |
| R07 | Commercial financial correctness | `engines/commercial_decision.py` | `test_r07_hand_calculated_commercial_fixtures_and_policy_branches` | IMPLEMENTED_AND_VERIFIED |
| R08 | Multi-agent approval integrity | `infra/inventory_recommendation_store.py`, `infra/commercial_decision_store.py` | `test_2e0c_http_concurrent_donor_approvals_enforce_server_side_capacity` | IMPLEMENTED_AND_VERIFIED |
| R09 | Recommendation lifecycle & audit | `db/migrations/014`–`016`, `infra/*_store.py` | `test_commercial_agent_e2e_persistence_api_approval_and_audit` | IMPLEMENTED_AND_VERIFIED |
| R10 | Forecast weekday-balanced benchmark | `scripts/backtest_forecasts.py` | `python -m scripts.backtest_forecasts --seed 42 --days 730` | IMPLEMENTED_AND_VERIFIED |
| R11 | Complete 10-route Commercial API | `api/main.py` | `test_commercial_agent_e2e_persistence_api_approval_and_audit` | IMPLEMENTED_AND_VERIFIED |
| R12 | End-to-end 3-agent acceptance runner | `scripts/run_multi_agent_acceptance.py` | `python -m scripts.run_multi_agent_acceptance --as-of 2026-11-29` | IMPLEMENTED_AND_VERIFIED |
| R13 | Migration & concurrency safety | `014`–`016`, `pg_advisory_xact_lock` | `db.migrate` idempotency + 2-thread HTTP test | IMPLEMENTED_AND_VERIFIED |
| R14 | Regression & hosted CI | `.github/workflows/ci.yml` | Full pytest suite + hosted GitHub Actions | IMPLEMENTED_AND_VERIFIED |
