# Executive Demo Questions & Answers (TCS × HITK UC4)

1. **Why use a multi-agent architecture?** Separation of concerns: Competitive, Inventory, and Commodity specialists evaluate independent commercial domains with typed contracts and zero direct cross-imports; the Commercial Decision Agent consolidates them on a single comparable baseline.
2. **What is the difference between an agent and a calculation engine?** Calculation engines (`engines/*.py`) are pure, deterministic Decimal/NumPy functions with no side effects. Agents (`agents/*/`) orchestrate evidence loading, policy checks, state transitions, and persistence via LangGraph.
3. **What role does LangGraph play?** LangGraph models each agent as a typed, inspectable state machine (load/analyze → evaluate → policy → build recommendation).
4. **What role do LLMs play?** Optional narration only. Every calculation, policy check, eligibility decision, and approval works identically with zero LLM configured.
5. **Can an agent execute a price change, transfer, or purchase order?** No. All execution statuses are strictly locked to `DISABLED_NO_STOCK_MOVED`, `DISABLED_NO_COMMERCIAL_ACTION_EXECUTED`, and `DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED`.
6. **How do agents communicate?** Through PostgreSQL transactional outbox events (`events.outbox`) with typed Pydantic envelopes (`contracts/events.py`) and durable consumer receipts (`events.consumer_receipt`).
7. **How are duplicate events handled?** Business-scoped idempotency keys reject conflicting replays (`409` / conflict error) and make exact replays harmless (`EXACT_REPLAY`).
8. **What happens if a worker crashes mid-delivery?** Expired leases are recovered and retried with bounded attempts before moving permanent errors to `DEAD_LETTER`.
9. **How is monetary precision guaranteed?** All prices, unit costs, FX conversions, and contributions use `Decimal` / PostgreSQL `NUMERIC` (never binary floats).
10. **How are pack-size differences handled?** Competitive comparisons normalize unit prices (`price / pack_size`) using exact unrounded ratios before applying policy thresholds.
11. **Why didn't a cheaper competitor automatically trigger a markdown?** Margin floors, persistence streaks, stock availability, transfer costs, and strict-positive net contribution checks must all pass.
12. **What is the zero-gain intervention fix (R3-01 / Gate 2.4)?** Interventions with `£0.00` incremental net gain (e.g. zero demand or identical price/qty) are marked `NEUTRAL_OR_NOOP_INTERVENTION` and deterministically select `HOLD_CURRENT_PRICE` without spurious escalation.
13. **How is network inventory conserved?** `compute_network_fulfillment()` tracks physical stock per location, deducts transfers from donors, credits recipients only on timely arrival, and holds late arrivals as `in_transit`.
14. **Can a missing transfer lane be treated as free?** No. Operational paths pass explicit directed `allowed_edges` from `inventory.transfer_lane`; missing lanes prohibit allocation.
15. **How are concurrent donor approvals prevented from oversubscribing stock?** `decide_recommendation()` acquires a PostgreSQL transaction-scoped advisory lock (`pg_advisory_xact_lock`) per donor and checks active `inventory.planning_commitment` rows against ledger/snapshot stock minus active reservations.
16. **What happens if a donor has no stock evidence?** Fail closed (`InventoryRecConflict` → HTTP `409`).
17. **How does the Commodity Agent convert USD/tonne to GBP/kg?** Exact `Decimal` multiplication by the as-of `FxQuote` (`rate > 0`, `available_at <= knowledge_cutoff`) and division by `1000`. Missing FX raises `MISSING_FX_EVIDENCE`.
18. **Can mass be converted to volume without density?** No. Missing `density_kg_per_l` raises `MISSING_DENSITY_ASSUMPTION`.
19. **How are commodity savings kept from being double-counted?** Both `HOLD` and candidate markdown alternatives use the **projected-cost** basis (`£1.40` in Section 7B). Markdown break-even is `ceil(60 / 0.55) = 110` units (`-£5` at 100, `+£0.50` at 110, `+£6` at 120).
20. **How are supplier contracts and lag modelled?** Protected fractions (`hedged_fraction + fixed_price_fraction <= 1`) reduce market exposure; `earliest_applicable_date = as_of + max(procurement_lag_days, inventory_coverage_days)`.
21. **How are stockouts handled in demand forecasting?** Observed sales are distinguished from censored/latent demand in the Phase 2C panel (`engines/demand_observations.py`).
22. **How are ML forecasts compared fairly against statistical baselines?** Direct multi-step `h=1..28` Ridge A/B/C models are evaluated on the exact same frozen origin and `n_eval=1,680` holdout keys as `sba`, `ses`, and `seasonal_naive`.
23. **How is future data leakage prevented?** Strict `origin_cutoff` / `available_at <= knowledge_cutoff` filtering on training labels, features, FX quotes, and market observations.
24. **What if forecast history is too short?** Commodity forecasting falls back honestly to `last_observed` with `fallback_used=True` and explicit warnings.
25. **How is evidence freshness checked at approval time?** `decide_recommendation()` validates `shown_checksum`, expiry, role, risk acknowledgement, AND re-validates referenced upstream specialist lifecycles (`FOR SHARE`).
26. **Who can approve escalated recommendations?** Only `category_director` (`pricing_manager` receives HTTP `403`).
27. **How is the audit log protected against tampering?** Append-only, SHA-256 hash-chained `audit.log` verified by `audit.verify_chain()`.
28. **Is the demo authentication production-ready?** No. Default is `AUTH_MODE=deny` (`403`). Demo headers (`X-UC4-Demo-Principal`) are explicitly marked `simulated:true`.
29. **What data is still synthetic?** Product catalogue, sales/stock history (`w1-44d77103e6`), commodity quotes, FX quotes, BOM exposures, pass-through ratios, and KVI halo margins.
30. **What is next on the roadmap?** Indrani's frontend integration of `/api/commodity/*`, real retailer ERP/POS/commodity feed connectors, OIDC auth, stakeholder calibration, and Phase 4 (Promotion Optimisation & Customer Intent).
