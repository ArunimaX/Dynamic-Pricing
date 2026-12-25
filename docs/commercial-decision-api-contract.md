# Commercial Decision Agent API Contract (for UI / Cockpit)

Version: `commercial_decision@1.0.0` (Phase 3-R7)

> Note: `ui/cockpit` is intentionally untouched in Phase 3-R7. This document defines the
> additive action enum, structured `409` conflict shape, and `evidence_snapshot` fields
> so frontend integration can proceed safely against existing endpoints.

## Action Enum (`CommercialActionType`)

| Value | Display Label | Meaning |
|---|---|---|
| `HOLD_CURRENT_PRICE` | Hold price | Baseline; keep current price, no transfer |
| `HOLD_WITH_TRANSFER` | Hold price + transfer | **New in R7.** Keep current price, execute validated stock transfer (evaluated on HOLD demand) |
| `MATCH_COMPETITOR` | Match competitor | Move to candidate price, no transfer (omitted when price and demand equal HOLD) |
| `MATCH_WITH_TRANSFER` | Match + transfer | Move to candidate price + validated transfer (omitted when identical to `HOLD_WITH_TRANSFER`) |

All actions carry `execution_status = "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED"` and `estimation_flag = "ESTIMATE"`.

## Example 4-Option Oracle (`alternatives`)

Inputs: `cost=£6.00`, `current_price=£10.00`, `match_price=£9.00`, stock `A=100, B=0`, demand `A=50, B=50` for each price, timely `A -> B` transfer `50` at total cost `£5.00`.

```json
[
  {"action_type": "HOLD_CURRENT_PRICE", "price": "10.00", "expected_fulfilled_units": 50, "expected_product_contribution": "200.00", "net_incremental_impact_low": "0.00"},
  {"action_type": "HOLD_WITH_TRANSFER", "price": "10.00", "expected_fulfilled_units": 100, "expected_product_contribution": "400.00", "net_incremental_impact_low": "195.00"},
  {"action_type": "MATCH_COMPETITOR", "price": "9.00", "expected_fulfilled_units": 50, "expected_product_contribution": "150.00", "net_incremental_impact_low": "-50.00"},
  {"action_type": "MATCH_WITH_TRANSFER", "price": "9.00", "expected_fulfilled_units": 100, "expected_product_contribution": "300.00", "net_incremental_impact_low": "95.00"}
]
```

Winner: `HOLD_WITH_TRANSFER` (`+£195.00`, `escalation_required: true`).

## Structured HTTP 409 (`ApiErrorDetail`)

```json
{
  "detail": {
    "message": "authoritative evidence is stale (...); requires_regeneration=true",
    "reason_codes": ["STALE_FORECAST_RUN"],
    "requires_regeneration": true
  }
}
```

Possible `reason_codes`: `MISSING_EVIDENCE_SNAPSHOT`, `STALE_POLICY_DIGEST`, `STALE_FORECAST_RUN`, `STALE_OUR_PRICE`, `STALE_INVENTORY_STATE`, `STALE_TRANSFER_PLAN`, `STALE_TRANSFER_ETA`, `STALE_TRANSFER_LANE`, `STALE_COMPETITIVE_REF`, `STALE_INVENTORY_REF`, `STALE_COMMODITY_REF`, `CHECKSUM_MISMATCH`, `RECOMMENDATION_EXPIRED`.

## `evidence_snapshot` Additions

Exposed on `GET /api/commercial/recommendations/{rec_id}` and `/evidence`:
- `evidence_origin` (`"POSTGRESQL"` or `"DIRECT_CALL"`)
- `forecast_coverage_by_store` (`source`, `covered_days`, `missing_days`, `duplicate_target_dates`)
- `policy_file_sha256` & `policy_digest`
- `reconciliation` (`hold`, `hold_with_transfer`, `match`, `match_with_transfer`)
- `tracked_eta_revisions` (`{shipment_id: revision_id}`)
