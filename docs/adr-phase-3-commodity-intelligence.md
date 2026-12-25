# ADR: Phase 3 — Commodity Intelligence Agent & Four-Agent Commercial Network

- **Status:** Local Implementation Ready for Source Review
- **Date:** 2026-12-24
- **Owner:** Promothesh Chatterjee (Interim Engineering & Commercial Review Owner)
- **Requirement:** TCS FR-4.01 (Commodity Intelligence Agent)

## Context
Phase 2E-F established the event-driven three-agent network (Competitive, Inventory Allocation, Commercial Decision). Phase 3 extends the platform with a fourth specialist agent — Commodity Intelligence — without introducing Kafka, Redis, microservices, external paid APIs, or autonomous execution.

## Decisions
1. **Pure Deterministic Engines:** Market quote validation/normalization/signals (`engines/commodity_market.py`), BOM cost decomposition & pass-through (`engines/commodity_cost.py`), statistical price forecasting (`engines/commodity_forecasting.py`), and margin/break-even/sensitivity analysis (`engines/commodity_opportunities.py`) use exact `Decimal` arithmetic.
2. **Additive Schema `017_commodity_intelligence.sql`:** Introduces the `commodity` schema (`instrument`, `fx_quote`, `market_quote` append-only trigger, `supplier_contract`, `product_exposure`, `forecast_run`, `forecast_point`, `cost_estimate`, `agent_run`, `recommendation`, `approval`). Never modifies applied migrations `001`–`016`.
3. **Event-Driven Loose Coupling:** Reuses Phase 2B transactional outbox and consumer receipts. Commodity agent reacts to `commodity.quote.observed.v1` and `commodity.quote.corrected.v1`. Commercial Decision agent additionally subscribes to `commodity.cost_estimated.v1` and `commodity.recommendation.created.v1`. No agent imports another agent or `mockworld`.
4. **Projected-Cost HOLD Baseline:** Retail markdown evaluations always compare against the comparable projected-cost `HOLD` baseline (`ceil(projected_hold_total_contrib / candidate_unit_contrib)`), never double-counting commodity savings.
5. **Phase 3-0 Network Hardening:** Removed raw competitor price fallback in `agents/commercial/data.py`, switched `agents/inventory/data.py` to directed `(origin, destination)` lanes, added `compute_network_fulfillment()` inventory conservation, and replaced arbitrary `LIMIT 1` world selection in event consumers with unique-match enforcement.
6. **Human Oversight & Safety:** Default `AUTH_MODE=deny`, director-only authority on escalated approvals (`403` for `pricing_manager`), mandatory risk acknowledgement (`422`), and `execution_status = DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED`.

## Consequences
- All commodity feeds and exposures in this MVP are explicitly labelled `SYNTHETIC_FEED` / `ASSUMPTION` / `ESTIMATE`.
- Real market data feeds, calibrated pass-through contracts, and external stakeholder approvals remain required before production use.
