# ADR: Phase 2E — Commercial Decision Agent (TCS FR-4.06) & Inventory Remediation

- **Status:** Implemented locally on `Promothesh/mvp1` (not committed/pushed yet)
- **Date:** 2026-12-24
- **Interim Owner:** `Promothesh Chatterjee`

## 1. Phase 2E-0 Inventory Agent Remediation
1. **2E-0A Shared Destination Capacity (`engines/allocation.py`):** Enforces `sum_i(x_ij) <= available_destination_capacity_j` across ALL incoming edges in both `EXACT_ENUMERATION` and `GREEDY_FEASIBLE_HEURISTIC`, and rejects duplicate donor/recipient IDs.
2. **2E-0B Unknown Transfer Costs (`engines/allocation.py`):** Unknown costs (`None`) are strictly ordered after known costs (including known `£0.00`) — never silently treated as zero-cost free transfers.
3. **2E-0C HTTP Approval Donor Capacity (`infra/inventory_recommendation_store.py`):** Inside the advisory-locked approval transaction, resolves authoritative `facts.stock_snapshot.on_hand` server-side when not explicitly overridden. Verified by real 2-thread HTTP `POST /api/inventory/recommendations/{id}/approve` test (`1 × HTTP 200`, `1 × HTTP 409`, `committed <= 50`).
4. **2E-0D Multi-Line Commercial Accounting (`agents/inventory/graph.py`):** Line-level cost and avoided-loss attribution (no double-counting full plan cost per line).

## 2. Phase 2E Commercial Decision Agent Architecture
- **Contracts:** `contracts/commercial_decisions.py` (`CommercialAlternative`, `CommercialRecommendation`, `CommercialDecisionRequest`).
- **Policy:** `policy/commercial_decision.v1.json` (provisional `ASSUMPTION` parameters: PA-01 halo `£0.30`, PA-02 elasticity `1.8`, min gross margin `10%`, escalation `£25.00`).
- **Pure Financial Engine:** `engines/commercial_decision.py` — exact `Decimal` formulas (`R_s`, `C_s`, `Delta_C`, `Delta_Net`), zero double-counting, revenue-growth-with-margin-destruction guard, assumption-sensitive KVI flag.
- **LangGraph Orchestration:** `agents/commercial/graph.py` (`evaluate_scenarios` → `select_and_build`), CLI `python -m agents.commercial --as-of 2026-11-29 --dry-run`.
- **Persistence & Events:** Forward-only migration `016_commercial_decision_agent.sql` (`commercial.agent_run`, `commercial.recommendation`, `commercial.approval`), `infra/commercial_decision_store.py`, atomic `audit.append()` + outbox events (`commercial.recommendation.created.v1`, `commercial.recommendation.decided.v1`, `commercial.escalation_required.v1`).
- **Execution Safety:** `execution_status` is hard-constrained to **`DISABLED_NO_COMMERCIAL_ACTION_EXECUTED`**.

## 3. Known Limitations
- Future Commodity, Promotion, and Customer Intent agents are NOT implemented (no synthetic stand-ins inside Commercial Agent).
- Synthetic MVP data only; provisional assumptions require Jayati/Arunima/TCS stakeholder validation.
