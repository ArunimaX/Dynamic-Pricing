# Phase 3 Acceptance & Traceability Matrix

| Req ID | Description | Implementation | Test / Command | Status |
|---|---|---|---|---|
| 3-0A | Remove raw competitor price fallback; validate explicit competitive refs | `agents/commercial/data.py` | Full PG16 regression suite | VERIFIED_MVP_SYNTHETIC |
| 3-0C | Directed `(origin, destination)` transfer lane lookup (no free missing lanes) | `agents/inventory/data.py` | Full PG16 regression suite | VERIFIED_MVP_SYNTHETIC |
| 3-0D | Network inventory conservation (no naive national pooling) | `engines/commercial_decision.py` (`compute_network_fulfillment`) | `test_phase_3_0d_network_inventory_conservation` | VERIFIED_MVP_SYNTHETIC |
| 3-0E | Unique `world_version` resolution in consumers (no arbitrary `LIMIT 1`) | `agents/inventory/consumer.py`, `agents/commercial/consumer.py` | Full PG16 regression suite | VERIFIED_MVP_SYNTHETIC |
| 3A | Commodity master, quote validation/quarantine, unit & FX normalization | `contracts/commodity.py`, `engines/commodity_market.py` | `test_unit_and_fx_normalization_exact_decimal`, `test_quote_validation_quarantine_and_stale` | VERIFIED_MVP_SYNTHETIC |
| 3B | Cost decomposition, yield, contract protection, pass-through | `engines/commodity_cost.py` | `test_section_7b_mandatory_hand_calculated_commercial_fixture` | VERIFIED_MVP_SYNTHETIC |
| 3C | Market signals & commodity price forecasting with fallback | `engines/commodity_market.py`, `engines/commodity_forecasting.py` | `test_pass_through_sensitivity_reversal_and_langgraph_agent` | VERIFIED_MVP_SYNTHETIC |
| 3D | Opportunity classification, Section 7B fixture & 0%/50%/100% sensitivity | `engines/commodity_opportunities.py` | `test_section_7b_mandatory_hand_calculated_commercial_fixture`, `test_pass_through_sensitivity_reversal_and_langgraph_agent` | VERIFIED_MVP_SYNTHETIC |
| 3E | Commodity LangGraph Agent, DB loader, CLI | `agents/commodity/` | `test_pass_through_sensitivity_reversal_and_langgraph_agent`, `run_four_agent_acceptance` | VERIFIED_MVP_SYNTHETIC |
| 3F | Migration `017`, append-only quote trigger, outbox events & consumers | `db/migrations/017_commodity_intelligence.sql`, `infra/commodity_store.py`, `agents/commodity/consumer.py` | `test_phase3_commodity_e2e_persistence_events_api_and_approvals` | VERIFIED_MVP_SYNTHETIC |
| 3G | Fourth-agent Commercial consumer subscription | `agents/commercial/consumer.py` | `scripts.run_four_agent_acceptance` (`worker_passes: 2->4->0`) | VERIFIED_MVP_SYNTHETIC |
| 3H | 16 FastAPI endpoints, RBAC, `AUTH_MODE=deny`, Indrani API contract | `api/main.py`, `docs/commodity-agent-api-contract.md` | `test_phase3_commodity_e2e_persistence_events_api_and_approvals` | VERIFIED_MVP_SYNTHETIC |
| 3I | Synthetic commodity fixtures separate from `w1-44d77103e6` | `mockworld/commodity_scenarios.py` | Unit & integration tests | VERIFIED_MVP_SYNTHETIC |
| 3J | Four-agent acceptance runner with SHA-256 immutability checks | `scripts/run_four_agent_acceptance.py` | Executed cleanly against PG16 (`127.0.0.1:5476`) | VERIFIED_MVP_SYNTHETIC |
