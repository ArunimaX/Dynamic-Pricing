# Inventory Risk & Replenishment Methodology (Phase 2C-5 / 2C-6)

- **Lost-Sales Accounting (`engines/inventory_risk.py`):**
  - `BEFORE_DEMAND`: `avail = physical_bal + inbound`, `fulfilled = min(avail, demand)`, `lost = demand - fulfilled`, `physical_bal = avail - fulfilled`.
  - `AFTER_DEMAND`: `fulfilled = min(physical_bal, demand)`, `lost = demand - fulfilled`, `physical_bal = physical_bal - fulfilled + inbound`.
  - `closing_raw_atp` tracks the unconstrained cumulative net position (`net_pos`) separately so replenishment arriving after a stockout is **never** silently reduced by already-lost sales.
- **Inbound Eligibility:** `CONFIRMED`, `IN_TRANSIT`, and `PARTIALLY_RECEIVED` outstanding quantities are eligible; `DELAYED` shipments are excluded until reconfirmed.
- **Safety Stock (`engines/replenishment.py`):**
  - Distribution-based: `SS = max(0, Q_alpha(D_LT) - E[D_LT])`.
  - Analytical benchmark: `SS = z_alpha * sqrt(E[L] * var_daily + E[daily]^2 * var_L)`.
- **Order Rounding:** Ceiling to complete `case_pack_qty`, raised to `moq_qty` if below MOQ, capped at largest complete case pack `<= max_order_qty` with explicit `remaining_shortage_qty`.
- **Financial Status:** All money uses `Decimal`. Missing cost inputs return `None` and `INSUFFICIENT_FINANCIAL_EVIDENCE` (never fabricated `£0`).
