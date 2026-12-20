# MVP v1 walkthrough for the team

> **What v1 is:** one agent (Competitive price gaps), end to end. Mock data goes into PostgreSQL. A LangGraph agent finds persistent price gaps and simulates HOLD, MATCH and BEAT. Recommendations are stored with ESTIMATE impacts. The API serves them to a React cockpit, where a human approves or rejects with a reason. Every step is written to a hash-chained audit log.
>
> **First, everyone:** follow [SETUP.md](SETUP.md), run `.\scripts\run_v1.ps1 -Fresh`, open the cockpit, and approve one item. Then read [ARCHITECTURE-v1.md](ARCHITECTURE-v1.md).
>
> Each of the three pages below is for one person. It covers what is yours, where it lives, what is a placeholder, and your first task for v2.

---

## Page 1 — Promothesh (Data: mock world, database, SQL)

### What you own from v2 onward
`mockworld/`, `db/migrations/`, `tests/data/`, and later the as-of views and the scenario scripts.

### How v1 data works (read these files in order)
1. **`mockworld/config.py`** holds every number that shapes the world: the 20 SKUs (`OIL-001..010`, `SNK-001..010`), the 3 stores, and the 2 competitors (`DISC` discounter, `MAIN` mainstream). It also holds the true elasticities, the **shocks** (for example, DISC cuts OIL-001 by 8% on day 44) and the short promos.
2. **`mockworld/generate.py`**: `generate(seed=42)` returns one pandas DataFrame per table. It is fully deterministic: the same seed always gives byte-identical data, and a test checks this. The steps are:
   - Our prices are stable "price points" (x.x9).
   - Competitors reprice weekly around a ratio of our price, plus noise, plus the shocks and promos.
   - Sales follow Poisson demand. The rate is `base × (our_price / their_price)^elasticity`, capped by the stock on hand.
   - Stock follows an (s,S) replenishment policy: reorder below 4 days of cover, up to 12 days, with a 2-day lead time.
3. **`mockworld/load.py`** truncates the fact tables, then bulk-loads them with PostgreSQL `COPY`. It does this in **one transaction**, so a failed load leaves the old data intact.
4. **`db/migrations/001_*.sql`** holds the master data (`core.*`) and the facts (`facts.*`). Every fact row carries `source` and `world_version` (MVP-5: we can always prove data is mocked).
5. **`db/migrate.py`** applies new `.sql` files in name order and records each one in `public.schema_migrations`.

### Rules that keep us honest
- **Agents never import `mockworld`.** They read only the database. `tests/architecture/test_imports.py` fails the build if anyone breaks this.
- The *truth* (shocks, true elasticity) lives only in `mockworld/config.py`. Agents have to *discover* it from the data. That is the point of the demo.
- Change the data only by changing the generator plus a migration. Never edit rows by hand.

### Try this now (30 minutes)
```powershell
docker exec -it uc4-postgres psql -U uc4 -d uc4
\dt facts.*
SELECT price_date, competitor_id, price FROM facts.competitor_price
 WHERE sku='OIL-001' AND price_date >= '2026-11-10' ORDER BY 1,2;   -- see the DISC cut appear
```
Then change one shock in `config.py`, run `python -m mockworld.load`, rerun the agent and watch the recommendation change. Finally, run `pytest tests/data`.

### Your first v2 task
**D2.1 Full mock world:** 4 categories, about 120 SKUs, 30 stores, 2 warehouses, 3 competitors. The prompt is in TEAM-PLAYBOOK.md §7 (ask Arunima, it is not in git). Start from `config.py`: most of the work is new config, plus new tables in a `003_*.sql` migration.

---

## Page 2 — Indrani (Frontend + QA: the cockpit)

### What you own from v2 onward
`ui/cockpit/`, plus UI tests and the demo click-path.

### How the v1 UI works
| File | What it does |
|---|---|
| `src/api.ts` | **The only file that talks to the backend.** It holds the TypeScript types for every response and the `api.*` functions. If the API changes, only this file changes. |
| `src/useApi.ts` | A hook that gives every screen `loading` / `error` / `data` / `reload`. |
| `src/App.tsx` | Top bar (live indicator), "How it works" strip, tiny hash router: `#/review`, `#/decided`, `#/rec/<id>`, `#/history`. |
| `src/pages/Review.tsx` | Split screen: list of items on the left (with progress bar, ↑/↓ keys), the selected item on the right. Refreshes every 10 s. After a decision it moves to the next item. |
| `src/pages/RecPanel.tsx` | One item in plain words: the suggestion, "what's happening" (prices + daily gap bars), expected profit per option (animated bars + dashed range), the summary, fold-out details, and the **decision bar** (reason required, one-click reason chips). |
| `src/pages/History.tsx` | The audit log as a readable timeline, plus the "Record intact" check. |
| `src/format.ts` | **All the plain-English wording**: option names ("Keep our price"), rule sentences, money/pack formatting. |
| `src/components.tsx` | `EstimateTag`, `StatusTag`, `CountUp` (animated numbers), skeleton loaders, error box, toasts. |
| `src/theme.css` | Black and white only. Solid black = chosen/done, outline = waiting, **dashed = estimate**. Animations respect "reduce motion". |
| `vite.config.ts` | Proxies `/api` to `http://localhost:8000`, so the browser never needs the DB (MVP-1). |

### Rules the UI must keep
- **MVP-1:** no hard-coded data and no direct DB access. Everything comes from `/api/*`.
- **MVP-6:** an impact number never appears without its kind. ESTIMATE is always dashed, with the "Estimate" tag.
- Approve and Reject stay **disabled until the reason has at least 3 characters**. The UI also sends `shown_checksum`. If the recommendation changed after you opened it, the API returns **409** and the UI shows that message.
- Every page needs a loading, an empty and an error state. To see the error state, stop the API and reload.

### Try this now (30 minutes)
```powershell
cd ui\cockpit; npm.cmd run dev
```
1. Approve one item with a reason, then open **History** and find your entry.
2. Try to approve it again. It shows as decided, and the API refuses a second decision (409).
3. Open http://localhost:8000/docs. This is the live API contract your types mirror.
4. QA pass: write down anything confusing on the item screen. That list is your v2 backlog.

### Your first v2 task
**F2.1 Overview + filters** and **F2.2 ImpactValue component** (TEAM-PLAYBOOK.md §7 (ask Arunima, it is not in git)). Tip: lift the profit bar in `RecPanel.tsx` (bar + dashed range + `EstimateTag`) into one `ImpactValue` component and add the first component test (Vitest).

---

## Page 3 — Jayati (Business Analyst: rules, numbers, acceptance)

### What you own from v2 onward
`policy/*.json` values, `docs/business-rules.md`, the worked examples, and the acceptance tests and demo script.

### What the Competitive agent decides, in business words
1. **Is there a real gap?** We compare **unit prices** (price per litre or per kg), so a 1.8 l bottle is compared fairly with our 1 l. A gap counts if the competitor is cheaper by **≥ 6%** on **at least 3 days in a row**. A one-day promo is ignored.
2. **What could we do?** HOLD (keep the price), MATCH (go to their unit price, rounded down to a .x9 price point), or BEAT (2% below that).
3. **What happens to sales and margin?** We simulate 1,000 possible customer reactions (elasticity) over the next **28 days** and report P10 / P50 / P90 as **ESTIMATES**.
4. **Is it allowed?** Each option has to pass two guardrails: **margin ≥ 15%** after the change (MARGIN_FLOOR), and a price change of **≤ 12%** (MAX_PRICE_STEP).
5. **Which option do we recommend?** The allowed option with the best middle (P50) gross margin. On a tie, the higher price wins. If nothing is allowed, HOLD.
6. **Who decides?** A human, always, with a reason. The agent only proposes.

### Numbers that are placeholders: please validate or replace them
All of these live in `policy/competitive.json`, so you can change them without touching code.

| Setting | v1 value | Why it needs you |
|---|---|---|
| `gap_threshold_pct` | 6% | Is 6% the level a category manager would act on? Should it differ for KVIs? |
| `persistence_min_days` | 3 | Long enough to ignore promos? |
| `margin_floor_pct` | 15% | Real floors differ by category |
| `max_price_step_pct` | 12% | Typical max single move? |
| `elasticity_prior` | oils −1.4 ± 0.3, snacks −2.2 ± 0.5 | Find published ranges for these categories |
| `kvi_elasticity_multiplier` | 1.8 | **Assumption:** shoppers are about twice as price-sensitive on known-value items |
| `kvi_halo_margin_per_extra_unit_gbp` | £0.30 | **Assumption:** each extra KVI unit sold brings £0.30 margin from the rest of the basket. Without this, the model almost never recommends a cut |

### Known weakness to discuss
The HOLD estimate assumes sales stay at the last 14 days' level. In reality, holding against a persistent undercut can keep eroding volume. This makes HOLD look slightly better than it should. Write down how a real retailer would think about it.

### Try this now (30 minutes)
Open any recommendation in the cockpit and check it by hand. Is the unit-price gap correct? Do the guardrail ticks match the rules above? Does the narrative say only what the numbers say? Note any mismatch as an issue.

### Your first v2 task
**J2.1** Finalise `docs/business-rules.md`, with worked examples for 3 SKUs that Arunima can turn into tests. Then **J2.2**, the acceptance test on Day 4 (TEAM-PLAYBOOK.md §7 (ask Arunima, it is not in git)).
