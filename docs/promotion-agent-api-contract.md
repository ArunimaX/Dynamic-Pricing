# Promotion Optimization Agent — Frontend API Contract (Phase 5-R4)

**Handoff for:** Indrani (`ui/cockpit/` — **no frontend edits made in Phase 5-R4**)  
**Backend owner:** Promothesh (`Promothesh/mvp1`)  
**Migrations:** `021_promotion_optimization.sql`, `022_promotion_full_immutability.sql`  
**Execution status:** Always `DISABLED_NO_PROMOTION_EXECUTED`  
**Impact classification:** Always `ESTIMATE` (historical rows are `HISTORICAL_OBSERVED`)

## Endpoints

| Method | Path | Auth | Notes |
|---|---|---|---|
| `GET` | `/api/promotion/summary` | Public read | Status counts & pending escalation count (optional `world_version`, `scenario_id`, `category`) |
| `GET` | `/api/promotion/runs?limit=50&offset=0` | Public read | Paginated agent run history |
| `GET` | `/api/promotion/historical?sku=&limit=50&offset=0` | Public read | `HISTORICAL_OBSERVED` episodes |
| `GET` | `/api/promotion/recommendations?status=&category=&sku=&world_version=&scenario_id=&limit=50&offset=0` | Public read | Paginated queue (`total`, `limit`, `offset`, `items`) |
| `GET` | `/api/promotion/recommendations/{rec_id}` | Public read | Full detail incl. `content_checksum`, `break_even_units` |
| `GET` | `/api/promotion/recommendations/{rec_id}/alternatives` | Public read | Candidate alternatives evaluated (`is_selected`, `portfolio_rank`) |
| `GET` | `/api/promotion/recommendations/{rec_id}/evidence` | Public read | Fingerprint, checksum, policy digest, cutoff |
| `GET` | `/api/promotion/recommendations/{rec_id}/sensitivity` | Public read | `DOWNSIDE_-15PCT`, `BASE`, `UPSIDE_+15PCT` for selected candidate (preserves funding & all costs) |
| `GET` | `/api/promotion/draft-plans?category=&world_version=&scenario_id=&currency=` | Public read | Actionable `PENDING` items (`PROPOSE_PROMOTION`, `ESCALATE_REVIEW`) and matching `total_reserved_budget` |
| `POST` | `/api/promotion/recommendations/{rec_id}/approve` | `pricing_manager`/`category_director` (`category_director` if `requires_escalation`) | Requires `acknowledged_estimate=true`, `acknowledged_risks=true`, matching `shown_checksum` |
| `POST` | `/api/promotion/recommendations/{rec_id}/reject` | `pricing_manager`/`category_director` | Releases provisional budget reservation |

## Commercial Decision Integration (FR-4.06)
- `CommercialActionType.PROMOTE` is evaluated against the common `HOLD_CURRENT_PRICE` baseline whenever `promotion_ref_id` is passed into `load_commercial_evidence` (including via `promotion.recommendation.created.v1` / `promotion.recommendation.decided.v1` consumer events).
- `evidence_snapshot` carries `promotion_ref_id` and `promotion_source` (frozen economics, checksum, fingerprint, action, fixed cost, verified funding). Existing 4-agent records without `promotion_ref_id` retain byte-identical snapshots and fingerprints.
- Commercial approval revalidates the linked promotion's status, checksum, fingerprint, action, delta, and fixed cost (HTTP `409` with `STALE_PROMOTION_REF` and `requires_regeneration=true` if changed or invalidated).

## Phase 5-R4 Selected-Candidate & Planning Safeguards
- Provisional budget reservations use the **selected eligible alternative's** `budget_exposure` (not index 0).
- Single-row persistence rejects multi-line selections (`MULTIPLE_LINES_REQUIRE_PORTFOLIO_PERSISTENCE`) and mismatched candidate scopes (`CANDIDATE_SCOPE_MISMATCH`).
- Approval revalidates policy digest, campaign dates, overlapping store/window cooldowns (non-overlapping later windows with gap ≥ 14 days do **not** stale earlier rows), active price-match stacking conflicts, reservation status/expiry/currency/exact amount, and shared category budget ceiling.
- Multi-candidate grid planning is reachable via `promotion.campaign_plan.requested.v1` (`generate_grid`, `grid_demand_by_discount`) and CLI (`--generate-grid`, `--grid-demand-json`).

## Money, Units & Errors
- All monetary values are serialized as exact decimal strings (GBP).
- Windows are half-open `[window_start, window_end)` in `Europe/London`.
- Errors: `403` default deny / missing director role, `404` unknown ID, `409` stale checksum / terminal status / competing overlap / policy drift / price-match conflict / reservation mismatch or expiry / category budget exceeded (includes `reason_codes`), `422` missing mandatory acknowledgements or route/body conflict.
- Existing 50 operational routes remain unchanged and backward compatible.
