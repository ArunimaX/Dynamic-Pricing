# ADR: Phase 2D — Inventory Allocation Agent (TCS FR-4.03) & Phase 2C Remediation

- **Status:** Implemented locally on `Promothesh/mvp1` (not committed/pushed yet)
- **Date:** 2026-12-24
- **Interim Owner:** `Promothesh Chatterjee`

## 1. Phase 2D-0 Remediation of Phase 2C Defects
1. **Physical Inventory vs Net Position (`engines/inventory_risk.py` `inv-risk@2.0.0`):** `expected_ending_inventory`, `overstock_prob`, `expected_excess_units`, `days_of_supply`, `shortage_prob_horizon_end` (final-day lost demand > 0), and `projected_carrying_cost` (average physical exposure) now use **nonnegative physical inventory**, while `closing_raw_atp` preserves unconstrained net position.
2. **Evidence Fingerprint Completeness (`inv-risk-fp@2.0.0`):** Includes full `pf_path`, `res_count`, `res_hash`, `inbound_schedule`, `unavail`, `over_dos`, `elev_dos`, `carrying_cost`, `n_samples`, `seed`, `policy_version`, `calculation_version`.
3. **Replay Integrity (`infra/forecast_store.py`):** Expanded semantic payload comparison across all 13 `forecast_run` columns on replay.
4. **Service-Level Z-Scores (`engines/replenishment.py` `replenishment-engine@1.1.0`):** Replaced string lookup / silent `1.645` fallback with exact `statistics.NormalDist().inv_cdf()`. Equivalent Decimals (`0.90` vs `0.9`) match exactly; invalid service levels raise `ValueError`.
5. **Unified Uncertainty Path Generator (`engines/forecasting/uncertainty.py`):** Extracted `generate_residual_demand_paths()` moving-block residual bootstrap shared by both cumulative demand uncertainty and inventory risk.
6. **Weekday-Balanced Benchmark (`scripts/backtest_forecasts.py`):** Step `13` (coprime to `7`) covers all 7 weekdays uniformly.

## 2. Phase 2D Inventory Allocation Agent Architecture
- **Contracts:** `contracts/inventory_recommendations.py` (`DonorLocationState`, `RecipientDemandState`, `AllocationPlan`, `InventoryImpactEstimate`, `InventoryRecommendation`, `InventoryDecisionRequest`).
- **Policy:** `policy/inventory_allocation.v1.json` (all parameters labeled `ASSUMPTION`).
- **Pure Optimization Engine:** `engines/allocation.py` (`optimize_allocation()`, `evaluate_transfer_impact()`) — simultaneous integer case-pack allocation across donors and recipients with exact exhaustive enumeration (`is_optimal=True`) for bounded networks and explicit greedy fallback (`is_optimal=False`) for larger networks.
- **LangGraph Agent:** `agents/inventory/graph.py` (`optimize_allocation` → `evaluate_and_build`), grounded template explanations, zero imports of other agents or `mockworld`.
- **Persistence, Audit & Events:** Forward-only migration `014_inventory_allocation_agent.sql` (`inventory.agent_run`, `inventory.recommendation`, `inventory.approval`), `infra/inventory_recommendation_store.py`, atomic `audit.append()` + outbox events (`inventory.recommendation.created.v1`, `inventory.recommendation.decided.v1`, `inventory.allocation_feasibility_assessed.v1`).
- **Execution Safety:** `execution_status` is hard-constrained to **`DISABLED_NO_STOCK_MOVED`** in both contracts and PostgreSQL CHECK constraints.

## 3. Known Limitations
- Synthetic MVP data only; transfer costs (`£0.12–£0.32/unit`) are provisional assumptions pending stakeholder validation.
- No live supplier integration, automatic purchase orders, stock transfers, or Commercial Decision Agent (Phase 2E).
