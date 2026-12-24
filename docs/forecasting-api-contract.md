# Phase 2C Forecasting & Inventory Intelligence — Frontend Handoff (for Indrani)

All endpoints are **read-only**, **bounded-paginated**, **deterministically ordered**, and require authentication under `AUTH_MODE=deny` (use `X-Demo-User: manager` only when `AUTH_MODE=demo`). Every response carries `"data_classification": "ESTIMATE"`.

## Endpoints

| Method | Path | Query Filters | Pagination |
|---|---|---|---|
| `GET` | `/api/forecast-runs` | `world_version` | `limit` (1–200, default 50), `offset` (>=0) |
| `GET` | `/api/forecast-runs/{run_id}` | — | Single object (`404` if missing) |
| `GET` | `/api/forecasts` | `sku`, `store_id`, `world_version`, `origin_date` (`YYYY-MM-DD`) | `limit` (1–500, default 100), `offset` (>=0) |
| `GET` | `/api/forecasts/{forecast_id}` | — | Single object (`404` if missing) |
| `GET` | `/api/forecast-models` | — | `limit` (1–200, default 50) |
| `GET` | `/api/forecast-performance` | — | `limit` (1–200, default 50) |
| `GET` | `/api/inventory-risks` | `sku`, `location_id`, `risk_classification` | `limit` (1–500, default 100), `offset` (>=0) |
| `GET` | `/api/inventory-risks/{risk_id}` | — | Single object (`404` if missing) |
| `GET` | `/api/replenishment-estimates` | `sku`, `location_id` | `limit` (1–500, default 100), `offset` (>=0) |
| `GET` | `/api/replenishment-estimates/{estimate_id}` | — | Single object (`404` if missing) |

## Example Response (`GET /api/forecasts?sku=OIL-001&store_id=ST-N01&limit=2`)
```json
{
  "items": [
    {
      "forecast_id": "uuid",
      "run_id": "uuid",
      "world_version": "w1-44d77103e6",
      "scenario_id": "baseline",
      "sku": "OIL-001",
      "store_id": "ST-N01",
      "origin_date": "2026-11-29",
      "horizon_step": 1,
      "target_date": "2026-11-30",
      "point_forecast": "10.0000",
      "p10": "8.0000",
      "p25": "9.0000",
      "p50": "10.0000",
      "p75": "11.0000",
      "p90": "12.0000",
      "p95": "13.0000",
      "calibration_scope": "SERIES",
      "calibration_samples": 30,
      "model_id": "sba",
      "algorithm_version": "forecast-intermittent@1.0.0",
      "status": "ESTIMATE",
      "estimation_flag": "ESTIMATE",
      "reason_codes": []
    }
  ],
  "limit": 2,
  "offset": 0,
  "data_classification": "ESTIMATE"
}
```

## UI Display Guidance
- Always label forecasts, risk probabilities, and replenishment quantities as **ESTIMATE** (never actuals).
- Render `p10..p90` as a shaded confidence band around `point_forecast` (do not assume `p50 === point_forecast`).
- Show an explicit **Insufficient Evidence** badge when `status` is `INSUFFICIENT_HISTORY`, `INSUFFICIENT_CALIBRATION_DATA`, or `INSUFFICIENT_FORECAST_HORIZON`.
- Display `projected_carrying_cost: null` or `financial_status: "INSUFFICIENT_FINANCIAL_EVIDENCE"` as **"Cost data unavailable"**, never `£0.00`.
- Disclose synthetic / demo identity when `simulated: true` is returned by `/api/me`.
- No public training or PO-execution endpoints exist.
