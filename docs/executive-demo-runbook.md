# Executive Demonstration Runbook (TCS × HITK UC4)

## 1. Zero-Database Dry-Run Demo (Recommended for Live Presentations)
Runs all 5 executive scenarios deterministically using pure domain engines and LangGraph agents:

```powershell
python -m scripts.run_executive_demo --scenario all --as-of 2026-11-29 --dry-run --output-dir "$env:TEMP\uc4_demo_out"
```

Individual scenarios: `--scenario demo1` through `--scenario demo5`.

## 2. Full PostgreSQL 16 Four-Agent Event-Driven Demo
Using an isolated disposable PostgreSQL 16 database (`DATABASE_URL` pointing to your test instance):

```powershell
python -m db.migrate
python -m mockworld.load
python -m scripts.run_four_agent_acceptance --as-of 2026-11-29
python -m scripts.sensitivity --as-of 2026-11-29 --out "$env:TEMP\uc4_sensitivity.json"
```

## 3. Verification Expectations
- **Demo 1 (Competitive):** `MATCH_COMPETITOR` (`£75.00` vs `£68.00` HOLD).
- **Demo 2 (Inventory):** Donor spare 30 → infeasible (short 5); donor spare 40 → feasible (`£4.80–£12.80`); network conservation fulfills `100` with timely transfer.
- **Demo 3 (Commodity):** Raw saving `£0.20`, effective saving `£0.10`, projected COGS `£1.40`, break-even `110` units, `-£5.00` at 100 units, `+£0.50` at 110 units.
- **Demo 4 (Four-Agent):** Commodity recommends `SUPPLIER_RENEGOTIATION_OPPORTUNITY` (`£1.4100`), Commercial consumes it and selects `HOLD_CURRENT_PRICE` (escalated, zero double-counting).
- **Demo 5 (Safety):** `AUTH_MODE=deny` default (`403`), manager escalation blocked (`403`), stale evidence blocked (`409`), missing risk ack blocked (`422`), duplicate approval blocked (`409`), zero autonomous execution.
