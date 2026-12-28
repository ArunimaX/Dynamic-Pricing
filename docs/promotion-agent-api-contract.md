# Promotion Optimization Agent — API Contract (Phase 5-FINAL)

**Backend owner:** Promothesh (`Promothesh/mvp1`)
**Migrations:** `021_promotion_optimization.sql`, `022_promotion_full_immutability.sql`, `023_promotion_portfolios.sql`
**Execution status:** Always `DISABLED_NO_PROMOTION_EXECUTED`
**Impact classification:** Always `ESTIMATE` (historical rows are `HISTORICAL_OBSERVED`)

## Authentication & Scoping (P14)
- **All** `/api/promotion/*` GET and POST routes require the server-side principal dependency (`AUTH_MODE=deny` fails closed with HTTP `403`).
- `GET /api/health` remains intentionally public.
- Restricted-category principals only see counts, totals, lists, draft plans, portfolios, and details for their `allowed_categories`. Out-of-scope detail lookups return HTTP `404`.
- Escalated approvals require `category_director`. Demo principals (`simulated:true`) are for isolated demo/test use only.

## Endpoints

| Method | Path | Auth | Notes |
|---|---|---|---|
| `GET` | `/api/promotion/summary` | Authenticated principal (category-scoped) | Status counts & pending escalation count |
| `GET` | `/api/promotion/runs?limit=50&offset=0` | Authenticated principal (category-scoped) | Paginated agent run history |
| `GET` | `/api/promotion/historical?sku=&limit=50&offset=0` | Authenticated principal (category-scoped via `core.product`) | `HISTORICAL_OBSERVED` episodes |
| `GET` | `/api/promotion/recommendations` | Authenticated principal (category-scoped) | Filters: `status`, `category`, `sku`, `world_version`, `scenario_id`, `limit`, `offset` |
| `GET` | `/api/promotion/recommendations/{rec_id}` | Authenticated principal (`404` out-of-scope) | Full detail incl. `content_checksum`, `cycle_id`, `break_even_units` |
| `GET` | `/api/promotion/recommendations/{rec_id}/alternatives` | Authenticated principal (`404` out-of-scope) | Evaluated alternatives with `is_selected` & `portfolio_rank` |
| `GET` | `/api/promotion/recommendations/{rec_id}/evidence` | Authenticated principal (`404` out-of-scope) | Fingerprint, checksum, policy digest, cutoff |
| `GET` | `/api/promotion/recommendations/{rec_id}/sensitivity` | Authenticated principal (`404` out-of-scope) | `DOWNSIDE_-15PCT`, `BASE`, `UPSIDE_+15PCT` preserving verified funding & all costs |
| `GET` | `/api/promotion/draft-plans` | Authenticated principal (category-scoped) | Actionable `PENDING` proposals and matching `total_reserved_budget` |
| `GET` | `/api/promotion/portfolios` | Authenticated principal (category-scoped) | Paginated parent portfolio plans (`023_promotion_portfolios.sql`) |
| `GET` | `/api/promotion/portfolios/{plan_id}` | Authenticated principal (`404` out-of-scope) | Parent plan + all evaluated & selected `portfolio_line` records |
| `POST` | `/api/promotion/recommendations/{rec_id}/approve` | `pricing_manager`/`category_director` (`category_director` if escalated) | Requires `acknowledged_estimate=true`, `acknowledged_risks=true`, matching `shown_checksum` |
| `POST` | `/api/promotion/recommendations/{rec_id}/reject` | `pricing_manager`/`category_director` | Releases provisional budget reservation |

## Commercial Decision Orchestration (FR-4.06)
- `CommercialActionType.PROMOTE` is evaluated against the common `HOLD_CURRENT_PRICE` baseline when `promotion_ref_id` is linked.
- `RETAIN_BASELINE` promotions are shown diagnostically with `admissible=false` and cannot become actionable `PROMOTE` actions.
- Four-specialist provenance appends `agent: "promotion"` (`source_table: "promotion.recommendation"`) when promotion evidence is linked; legacy 3-specialist snapshots remain unchanged.
- Commercial approval revalidates promotion status, checksum, fingerprint, action, delta, and fixed cost (HTTP `409 STALE_PROMOTION_REF`, `requires_regeneration: true`).

## CLI Planning
```bash
python -m agents.promotion --world-version <wv> --campaign-ref <ref> --category <cat> --sku <sku> \
  --business-date 2026-11-29 --window-start 2026-12-01 --window-end 2026-12-08 \
  --promo-price 9.00 --baseline-units 100 --demand-units 150 --stock-units 200 \
  --use-db --dry-run

python -m scripts.plan_promotions --world-version <wv> --scenario-id baseline \
  --category <cat> --cycle-id <cycle> --business-date 2026-11-29 \
  --candidates-json candidates.json --dry-run
```
