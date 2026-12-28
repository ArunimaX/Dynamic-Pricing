# Phase 2D Inventory Allocation Agent — Frontend Handoff (for Indrani)

All endpoints respect `AUTH_MODE=deny` (returns HTTP `403`). Use `X-Demo-User: demo.pricing.manager` only when `AUTH_MODE=demo`.

## Endpoints
| Method | Path | Filters / Body | Notes |
|---|---|---|---|
| `GET` | `/api/inventory/agent-runs` | `limit` (1–200), `offset` | Bounded paginated agent run history |
| `GET` | `/api/inventory/summary` | — | Counts by status/action type + `active_committed_units` |
| `GET` | `/api/inventory/recommendations` | `status`, `sku`, `limit` (1–500), `offset` | Returns `items`, `data_classification: "ESTIMATE"` |
| `GET` | `/api/inventory/recommendations/{rec_id}` | — | Single recommendation (`404` if missing) |
| `POST` | `/api/inventory/recommendations/{rec_id}/approve` | `reason`, `shown_checksum`, `acknowledge_unvalidated_assumptions` | Role-gated; `409` stale/dup, `422` missing risk ack; returns `DISABLED_NO_STOCK_MOVED` |
| `POST` | `/api/inventory/recommendations/{rec_id}/reject` | `reason`, `shown_checksum` | Role-gated; `409` stale/dup; returns `DISABLED_NO_STOCK_MOVED` |

## UI Display Requirements
- Always display **`ESTIMATE`** and **`DISABLED_NO_STOCK_MOVED`** badges on proposals and decision confirmations.
- Require explicit risk-acknowledgement checkbox before enabling **Approve** when `financial_status === "INSUFFICIENT_FINANCIAL_EVIDENCE"`.
- Show `estimated_net_margin_low/high: null` as **"Insufficient financial evidence"**, never `£0.00`.
- Preserve `content_checksum` from the detail response and send it as `shown_checksum` on decision POSTs to detect concurrent edits (`HTTP 409`).
