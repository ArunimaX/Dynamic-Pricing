# Phase 3-R Requirements Traceability Matrix

| TCS Req | Description | Key Files | Automated / Operational Evidence | Status |
|---|---|---|---|---|
| FR-4.01 | Commodity Intelligence Agent (market quotes, unit/FX norm, BOM cost, pass-through, forecasts, opportunities) | `contracts/commodity*.py`, `engines/commodity_*.py`, `agents/commodity/`, `infra/commodity*.py`, `db/migrations/017_commodity_intelligence.sql` | `test_phase3_commodity.py`, `test_phase3r_hardening_and_scenarios.py`, `test_phase3_commodity_db.py`, `run_four_agent_acceptance.py` | VERIFIED (Synthetic MVP) |
| FR-4.03 | Inventory Allocation Agent (directed lanes, donor commitments, fail-closed capacity) | `engines/allocation.py`, `agents/inventory/`, `infra/inventory_recommendation_store.py` | `test_phase2d_inventory_agent*.py`, `test_2e0c_http_concurrent_donor_approvals_enforce_server_side_capacity` | VERIFIED (Synthetic MVP) |
| FR-4.04 | Competitive Intelligence Agent (exact source ratios, pack normalization, policy floor) | `engines/competitive.py`, `agents/competitive/`, `api/repo.py` | `engines/competitive.py` 100% branch coverage; `scripts.sensitivity` = 8 HOLD, 2 MATCH, 0 BEAT | VERIFIED (Synthetic MVP) |
| FR-4.06 | Commercial Decision Agent (4-agent consolidation, projected-cost HOLD baseline, halo counterfactual) | `engines/commercial_decision.py`, `agents/commercial/`, `infra/commercial_decision_store.py` | `test_phase2e_commercial_*.py`, `test_phase3r_hardening_and_scenarios.py`, `run_executive_demo.py` | VERIFIED (Synthetic MVP) |
| FR-4.07 | Human Oversight (default deny, RBAC, director escalation, checksum freshness, hash-chained audit, zero auto-execution) | `infra/auth.py`, `api/main.py`, `infra/audit.py` | HTTP `403`/`409`/`422`/`200` tests + `audit.verify_chain()` | VERIFIED (Synthetic MVP) |
| FR-4.02 / 4.05 | Promotion Optimisation & Customer Intent | — | — | OUT_OF_SCOPE (Future Phase 4+) |
