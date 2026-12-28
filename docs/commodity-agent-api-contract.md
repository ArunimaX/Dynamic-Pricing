# Commodity Intelligence Agent API Contract (Indrani Frontend Handoff)

- **Base URL:** `/api/commodity`
- **Auth:** Default `AUTH_MODE=deny` (returns HTTP `403`). Demo/dev mode uses header `X-UC4-Demo-Principal` (`demo.pricing.manager`, `demo.category.director`, `demo.viewer`).
- **Execution Guarantee:** Approval records a human decision ONLY (`DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED`).
- **Classification:** All estimate endpoints return `"data_classification": "ESTIMATE"`. All monetary fields are serialized `Decimal` values in GBP.

## Read Endpoints
| Method & Path | Query Filters | Purpose |
|---|---|---|
| `GET /api/commodity/summary` | — | Executive KPI card counts (`by_status`, `by_action`, `pending_escalations`, `instrument_count`, `quarantined_quotes`) |
| `GET /api/commodity/instruments` | `limit`, `offset` | Supported commodities, canonical units, density assumptions |
| `GET /api/commodity/quotes` | `commodity_id`, `status`, `limit`, `offset` | Append-only market quotes with `VALID` / `QUARANTINED` / `STALE` status & `quarantine_reasons` |
| `GET /api/commodity/exposures` | `sku`, `commodity_id`, `limit`, `offset` | Versioned SKU-commodity BOM exposures (`ASSUMPTION`) |
| `GET /api/commodity/forecasts` | `commodity_id`, `limit`, `offset` | Forecast runs, backtest WAPE/MAE, `fallback_used` flag |
| `GET /api/commodity/cost-estimates` | `sku`, `commodity_id`, `limit`, `offset` | Projected unit cost changes & earliest applicable dates |
| `GET /api/commodity/agent-runs` | `limit`, `offset` | Agent execution history |
| `GET /api/commodity/recommendations` | `status`, `sku`, `commodity_id`, `evidence_quality`, `limit`, `offset` | Filtered recommendation queue |
| `GET /api/commodity/recommendations/{rec_id}` | — | Full recommendation detail incl. `content_checksum` |
| `GET /api/commodity/recommendations/{rec_id}/evidence` | — | Quote IDs, FX quote ID, exposure/contract/policy versions, fingerprints |
| `GET /api/commodity/recommendations/{rec_id}/sensitivity` | — | `assumption_sensitive`, `escalation_required`, `reason_codes`, `assumptions` |
| `GET /api/commodity/recommendations/{rec_id}/alternatives` | — | Alternative actions with break-even units & margin floor flags |
| `GET /api/commodity/escalations` | `limit`, `offset` | Recommendations requiring `category_director` approval |

## Decision Endpoints
| Method & Path | Body | Roles | Errors |
|---|---|---|---|
| `POST /api/commodity/recommendations/{rec_id}/approve` | `{ "reason": "...", "shown_checksum": "<64-hex>", "acknowledge_unvalidated_assumptions": true/false }` | `pricing_manager` (non-escalated), `category_director` (all) | `403` role/escalation, `404` missing, `409` stale/expired/duplicate/checksum, `422` missing ack or short reason |
| `POST /api/commodity/recommendations/{rec_id}/reject` | Same body | `pricing_manager`, `category_director` | `403`, `404`, `409`, `422` |

## UI Guidance
- Display `ESTIMATE` and `PROVISIONAL` badges prominently on cost/saving projections.
- Render `assumption_sensitive` recommendations with a yellow review badge and require explicit checkbox acknowledgement before enabling Approve.
- Disable Approve for non-director roles when `escalation_required === true` and surface the server's `403` message clearly.
- Recommended charts: price history with `MA-7/MA-14/MA-28` overlay, 0%/50%/100% pass-through sensitivity bar chart, and recommendation queue status summary cards.
