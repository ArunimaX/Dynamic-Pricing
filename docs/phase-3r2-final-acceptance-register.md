# Phase 3-R2 Final Acceptance Register

| Gate ID | Requirement | Primary Source | Evidence Artifact | Final Status |
|---|---|---|---|---|
| G-01 | Connected 4-agent lineage (`Competitive -> Inventory -> Commodity -> Commercial -> Approval`) | `agents/commercial/data.py`, `agents/commercial/graph.py`, `agents/commercial/consumer.py` | `acceptance-evidence/four_agent_lineage.json` | PASS_EXECUTED |
| G-02 | Bug fix: `data_snapshot_id` prefix match (`w1-...@date#digest`) unlocked real Competitive->Commercial linkage | `agents/commercial/data.py` | `acceptance-evidence/four_agent_lineage.json` (`all_three_specialists_linked: true`) | PASS_EXECUTED |
| G-03 | Metamorphic tests MT01–MT18 | `engines/commodity_*.py`, `engines/commercial_decision.py`, `engines/allocation.py` | `acceptance-evidence/metamorphic_test_results.json` (`18/18 PASS`) | PASS_EXECUTED |
| G-04 | All 25 Commodity Scenarios COM-S0–COM-S24 | `engines/commodity_*.py`, `agents/commodity/graph.py` | `acceptance-evidence/commodity_scenarios.json` (`25/25 PASS`) | PASS_EXECUTED |
| G-05 | Independent test-only Financial Oracle (Fixtures A, B, C/7B) | `engines/commercial_decision.py`, `engines/commodity_opportunities.py` | `acceptance-evidence/commercial_financial_oracle_results.json` (`5/5 MATCH`) | PASS_EXECUTED |
| G-06 | Complete FastAPI Route Inventory (50 routes, all static GET 200, default deny 403) | `api/main.py` | `acceptance-evidence/api_acceptance_matrix.json`, `sanitized_api_examples.json` | PASS_EXECUTED |
| G-07 | Executive Demo 3 identical runs + 1 changed-input run | `scripts/run_executive_demo.py` | `acceptance-evidence/executive_demo_comparison.json` | PASS_EXECUTED |
| G-08 | Competitive regression baseline (`8 HOLD, 2 MATCH, 0 BEAT`) | `engines/competitive.py`, `scripts/sensitivity.py` | `acceptance-evidence/competitive_sensitivity.json` | PASS_EXECUTED |
| G-09 | Full uninterrupted pytest + `engines/` branch coverage | All backend tests | `acceptance-evidence/pytest_and_coverage.txt` | PASS_EXECUTED |
| G-10 | PostgreSQL migrations `001`–`017`, append-only quotes, audit chain | `db/migrations/017_commodity_intelligence.sql` | `acceptance-evidence/database_recovery_manifest.json` | PASS_EXECUTED |
| G-11 | Local laptop performance benchmarks | `engines/commodity_*.py`, `agents/commercial/graph.py` | `acceptance-evidence/performance_summary.json` | PASS_EXECUTED |
| G-12 | Frontend compatibility (`ui/cockpit` untouched) | `ui/cockpit/` | `tsc --noEmit && vite build` (`210ms`) | PASS_EXECUTED |
| G-13 | Multi-seed fair 28-day Ridge holdout & stakeholder calibration | `scripts/backtest_forecasts.py`, `policy/*.json` | Diagnostic 101/180 run executed; full 5-seed calibration & real feeds pending | BLOCKED_EXTERNAL_VALIDATION |
