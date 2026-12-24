# Phase 2E Commercial Decision Agent — Frontend Handoff (for Indrani)

All endpoints respect `AUTH_MODE=deny` (returns HTTP `403`). Use `X-Demo-User: demo.pricing.manager` only when `AUTH_MODE=demo`.

| Method | Path | Filters / Body | Notes |
|---|---|---|---|
| `GET` | `/api/commercial/summary` | — | Counts by status/action + `pending_escalations` |
| `GET` | `/api/commercial/agent-runs` | `limit` (1–200), `offset` | Bounded paginated agent run history |
| `GET` | `/api/commercial/recommendations` | `status`, `sku`, `category`, `limit`, `offset` | Returns `items`, `data_classification: "ESTIMATE"` |
| `GET` | `/api/commercial/recommendations/{rec_id}` | — | Single recommendation (`404` if missing) |
| `GET` | `/api/commercial/recommendations/{rec_id}/alternatives` | — | Evaluated alternatives for recommendation |
| `GET` | `/api/commercial/recommendations/{rec_id}/evidence` | — | Specialist refs, fingerprints & assumptions |
| `GET` | `/api/commercial/recommendations/{rec_id}/sensitivity` | — | Assumption-sensitivity flag & net bounds |
| `GET` | `/api/commercial/escalations` | `limit`, `offset` | Escalated commercial recommendations |
| `POST` | `/api/commercial/recommendations/{rec_id}/approve` | `reason`, `shown_checksum`, `acknowledge_unvalidated_assumptions` | Role-gated; `409` stale/dup, `422` missing risk ack; returns `DISABLED_NO_COMMERCIAL_ACTION_EXECUTED` |
| `POST` | `/api/commercial/recommendations/{rec_id}/reject` | `reason`, `shown_checksum` | Role-gated; `409` stale/dup; returns `DISABLED_NO_COMMERCIAL_ACTION_EXECUTED` |

## UI Display Notes
- Always label recommendations **`ESTIMATE`** and **`DISABLED_NO_COMMERCIAL_ACTION_EXECUTED`**.
- Require risk acknowledgement checkbox when `assumption_sensitive === true` or `financial_status === "INSUFFICIENT_FINANCIAL_EVIDENCE"`.
- Show `net_contribution_low/high: null` as **"Insufficient financial evidence"**, never `£0.00`.
