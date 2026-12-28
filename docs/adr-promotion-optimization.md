# ADR: Promotion Optimization Agent & Five-Agent Integration (Phase 5)

**Status:** Implemented locally on `Promothesh/mvp1` (pending independent review)  
**TCS Functional Scope:** FR-4.02 (Promotion Optimization), FR-4.06 (Commercial Orchestration), FR-4.07 (Human Review)

## Architecture Decisions
1. **Isolated Specialist Schema (`promotion`):** Forward migration `021_promotion_optimization.sql` creates `campaign`, `funding_term`, `historical_performance`, `agent_run`, `recommendation`, `decision`, and `budget_reservation` with append-only triggers and `TRUNCATE` guards matching migration `020`. Migrations `001`–`020` remain immutable.
2. **Pure Deterministic Economics (`engines/promotion.py`):** All money uses `Decimal`. Each alternative is evaluated against a single no-promotion baseline over identical half-open `[start_date, end_date)` windows in `Europe/London`. Unverified supplier funding is ignored; verified funding is capped by `cap_amount`. Stacking with competitive price-matching is forbidden by default (`PR-05_allow_stacking_with_price_match = false`).
3. **Portfolio Solver:** Exact bitmask enumeration for `len(eligible) <= 12` (proven optimal under shared budget and 14-day SKU cooldown), deterministic greedy feasible fallback above `12` with explicit `is_optimal_proven = false`.
4. **Event-Driven Coordination:** `promotion_optimization_agent.v1` subscribes strictly to `promotion.campaign_plan.requested.v1` via `scripts/event_worker.py` (`build_default_consumer_handlers` / `register_all_subscriptions`). It publishes `promotion.recommendation.created.v1`, `promotion.recommendation.decided.v1`, and `promotion.escalation_required.v1` through the transactional outbox. `commercial_decision_agent.v1` subscribes to `promotion.recommendation.created.v1` and `promotion.recommendation.decided.v1` without importing any other agent.
5. **Safety & Human Approval:** Execution is permanently `DISABLED_NO_PROMOTION_EXECUTED`. Impacts are always labelled `ESTIMATE` (historical records `HISTORICAL_OBSERVED`). Human approval requires `pricing_manager` (or `category_director` when `requires_escalation=true`), mandatory acknowledgements, matching `shown_checksum`, and deterministic `FOR UPDATE` + `lock_skus` serialization.

## FR Traceability
| Requirement | Implementation | Verification |
|---|---|---|
| FR-4.02 (Promo optimization) | `engines/promotion.py`, `agents/promotion/`, `policy/promotion_optimization.v1.json` | `test_phase5_promotion_engine.py` (8/8) |
| FR-4.06 (Orchestration) | `contracts/events.py`, `scripts/event_worker.py`, `agents/commercial/consumer.py` | `test_phase5_promotion_integration.py` (5 scenarios) |
| FR-4.07 (Human review) | `infra/promotion_store.py`, `api/promotion_routes.py` | `403`/`404`/`409`/`422`/`200` + concurrent `[200, 409]` |
| Real-data research | `scripts/freshretail_promo_research.py` (`train.parquet` only) | `freshretail-promo-profile.json` + `freshretail-promo-model-eval.json` |
