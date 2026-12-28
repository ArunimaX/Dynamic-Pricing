# Phase 3-R / 3-R4 Business Assumptions Register

**Owner:** Promothesh Chatterjee (Interim Engineering & Commercial Review Owner)  
**Validation Note:** No stakeholder approval from TCS, Jayati, Arunima, or Indrani is claimed for provisional synthetic-MVP parameters.

| ID | Parameter | Current Value | Unit | Policy File | Status |
|---|---|---|---|---|---|
| CP-01 | Sustained commodity move threshold | `5.0` | percent | `policy/commodity_intelligence.v1.json` | PROVISIONAL_SYNTHETIC_MVP |
| CP-02 | Shock MAD z-score threshold | `3.0` | mad_sigma | `policy/commodity_intelligence.v1.json` | PROVISIONAL_SYNTHETIC_MVP |
| CP-03 | Stale quote max age | `7` | days | `policy/commodity_intelligence.v1.json` | PROVISIONAL_SYNTHETIC_MVP |
| CP-04 | Extreme price jump quarantine | `40.0` | percent | `policy/commodity_intelligence.v1.json` | PROVISIONAL_SYNTHETIC_MVP |
| CP-05 | Default min gross margin floor | `10.0` | percent | `policy/commodity_intelligence.v1.json` | PROVISIONAL_SYNTHETIC_MVP |
| CP-06 | High-value escalation threshold | `25.00` | GBP | `policy/commodity_intelligence.v1.json` | PROVISIONAL_SYNTHETIC_MVP |
| CP-07 | Material cost change threshold | `2.0` | percent | `policy/commodity_intelligence.v1.json` | PROVISIONAL_SYNTHETIC_MVP |
| CP-08 | Min commodity forecast history | `28` | observations | `policy/commodity_intelligence.v1.json` | PROVISIONAL_SYNTHETIC_MVP |
| PA-01 | KVI halo margin per extra unit | `0.30` | GBP/unit | `policy/commercial_assumptions.v1.json` | PROVISIONAL_SYNTHETIC_MVP (sensitive: SNK-004, SNK-006) |
| PA-02 | Transfer cost interval | `0.12–0.32` | GBP/unit | `policy/inventory_allocation.v1.json` | PROVISIONAL_SYNTHETIC_MVP |
| PA-03 | Min incremental commercial benefit | `0.00` | GBP (strictly `>`) | `engines/commercial_decision.py` | PROVISIONAL_SYNTHETIC_MVP |
| PA-04 | Competitive gap threshold | `6.0` | percent (unrounded ratio) | `policy/competitive.json` | PROVISIONAL_SYNTHETIC_MVP |
