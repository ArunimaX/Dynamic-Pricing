# Executive Demonstration Narrative (TCS × HITK UC4)

## 60-Second Introduction
"UC4 is a four-agent retail commercial decision-intelligence network built on one strict rule: **agents propose, deterministic policy checks, and humans decide.** Three specialist agents — Competitive Intelligence, Inventory Allocation, and Commodity Intelligence — analyze market prices, stock feasibility, and input costs using pure Decimal-arithmetic engines and communicate only through typed, auditable PostgreSQL outbox events. A fourth Commercial Decision Agent consolidates their evidence against a common projected-cost baseline and routes actionable proposals to category managers and directors. No price change, stock transfer, or procurement order ever executes automatically."

## 5-Minute Walkthrough
1. **Competitive Price Pressure (Demo 1):** Normalized unit-price comparisons prevent false triggers from pack-size mismatches.
2. **Inventory-Constrained Opportunity (Demo 2):** Shows why a profitable price match fails when a donor warehouse lacks spare stock after reservations and safety stock, and proves physical inventory conservation across stores.
3. **Commodity Cost Opportunity (Demo 3):** Demonstrates exact BOM cost decomposition, FX and unit conversion, supplier pass-through (`50%`), and the critical break-even rule: always compare retail markdowns against the **projected-cost HOLD baseline**, never double-counting procurement savings.
4. **Four-Agent Collaboration (Demo 4):** Shows the Commodity Agent proposing a renegotiation opportunity (`£1.4100`), which flows cleanly into the Commercial Decision Agent via typed contracts.
5. **Safety & Human Oversight (Demo 5):** Demonstrates fail-closed auth (`403`), director-only escalation (`403`), stale-evidence rejection (`409`), mandatory risk acknowledgement (`422`), duplicate-click prevention (`409`), and hash-chained audit verification.

## Honest Limitations & Roadmap
- All market feeds, BOM exposures, pass-through ratios, and halo margins are explicitly labelled synthetic MVP assumptions.
- Production deployment requires real retailer ERP/POS/commodity feeds, OIDC authentication, and stakeholder-calibrated commercial policy parameters.
- Promotion Optimisation and Customer Intent remain future Phase 4+ workstreams.
