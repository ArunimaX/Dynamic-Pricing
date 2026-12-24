"""Pure stockout-aware demand observation classification & daily calendar assembly."""
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from contracts.demand import DemandEvidenceOrigin, DemandObservation, ObservationQuality

OBSERVATION_CLASSIFIER_VERSION = "demand-obs@1.0.0"


def classify_observation(
    *,
    observed_sales_units: int | None,
    closing_stock_units: int | None,
    known_intraday_stockout: bool = False,
    known_intraday_replenishment: bool = False,
    contradictory_evidence: bool = False,
) -> tuple[ObservationQuality, tuple[str, ...]]:
    """Classify a single SKU-store-day without fabricating unknown or lost demand.

    Rules:
    - Contradictory/negative values -> INCONSISTENT_EVIDENCE
    - Missing sales or missing stock -> MISSING_SALES / MISSING_STOCK
    - Positive sales & zero closing stock -> POTENTIALLY_CENSORED (never CONFIRMED without proof!)
    - Zero sales & zero closing stock -> ZERO_STOCK
    - Zero sales & positive stock -> ZERO_SALES_AVAILABLE (or POTENTIALLY_CENSORED if intraday stockout)
    - Positive sales & positive stock -> OBSERVED_AVAILABLE (plus reason code if replenished intraday)
    """
    codes: list[str] = []
    if contradictory_evidence:
        return ObservationQuality.INCONSISTENT_EVIDENCE, ("CONTRADICTORY_EVIDENCE",)
    if observed_sales_units is not None and observed_sales_units < 0:
        return ObservationQuality.INCONSISTENT_EVIDENCE, ("NEGATIVE_SALES",)
    if closing_stock_units is not None and closing_stock_units < 0:
        return ObservationQuality.INCONSISTENT_EVIDENCE, ("NEGATIVE_STOCK",)
    if observed_sales_units is None:
        return ObservationQuality.MISSING_SALES, ("SALES_ROW_MISSING",)
    if closing_stock_units is None:
        return ObservationQuality.MISSING_STOCK, ("STOCK_ROW_MISSING",)

    if known_intraday_replenishment:
        codes.append("INTRADAY_REPLENISHMENT_PRESENT")

    if closing_stock_units == 0:
        if observed_sales_units > 0:
            codes.append("POSITIVE_SALES_ZERO_CLOSING_STOCK")
            return ObservationQuality.POTENTIALLY_CENSORED, tuple(codes)
        codes.append("ZERO_SALES_ZERO_CLOSING_STOCK")
        return ObservationQuality.ZERO_STOCK, tuple(codes)

    if known_intraday_stockout:
        codes.append("INTRADAY_STOCKOUT_FLAG")
        return ObservationQuality.POTENTIALLY_CENSORED, tuple(codes)

    if observed_sales_units == 0:
        codes.append("ZERO_SALES_POSITIVE_STOCK")
        return ObservationQuality.ZERO_SALES_AVAILABLE, tuple(codes)

    codes.append("AVAILABLE_AT_CLOSE")
    return ObservationQuality.OBSERVED_AVAILABLE, tuple(codes)


def build_daily_panel(
    rows: Sequence[dict[str, Any]],
    *,
    world_version: str,
    scenario_id: str = "baseline",
    evidence_origin: DemandEvidenceOrigin = DemandEvidenceOrigin.SYNTHETIC_OBSERVATION,
    date_start: date | None = None,
    date_end: date | None = None,
) -> tuple[list[DemandObservation], list[str]]:
    """Expand raw SKU-store-day dicts onto a complete deterministic daily calendar.

    Missing calendar days become explicit MISSING_SALES / MISSING_STOCK observations
    (never coerced to zero). Duplicate keys are flagged as validation errors.
    """
    errors: list[str] = []
    if not rows:
        return [], errors

    by_key: dict[tuple[str, str, date], dict[str, Any]] = {}
    series_keys: set[tuple[str, str]] = set()
    all_dates: list[date] = []

    for r in rows:
        sku = str(r["sku"])
        store_id = str(r["store_id"])
        bd = r["business_date"]
        key = (sku, store_id, bd)
        if key in by_key:
            errors.append(f"DUPLICATE_KEY:{world_version}:{scenario_id}:{sku}:{store_id}:{bd.isoformat()}")
            continue
        by_key[key] = r
        series_keys.add((sku, store_id))
        all_dates.append(bd)

    d_start = date_start or min(all_dates)
    d_end = date_end or max(all_dates)
    num_days = (d_end - d_start).days + 1
    calendar = [d_start + timedelta(days=i) for i in range(max(0, num_days))]

    observations: list[DemandObservation] = []
    for sku, store_id in sorted(series_keys):
        for d in calendar:
            raw = by_key.get((sku, store_id, d))
            if raw is None:
                obs_sales = None
                closing = None
                shelf_p = None
                comp_p = None
                is_promo = None
                opening = None
                receipts = None
                ref = ""
                q, codes = ObservationQuality.MISSING_SALES, ("MISSING_CALENDAR_DAY",)
            else:
                obs_sales = int(raw["units_sold"]) if raw.get("units_sold") is not None else None
                closing = int(raw["closing_stock"]) if raw.get("closing_stock") is not None else None
                opening = int(raw["opening_stock"]) if raw.get("opening_stock") is not None else None
                receipts = int(raw["known_receipt_units"]) if raw.get("known_receipt_units") is not None else None
                sp_raw = raw.get("shelf_price")
                shelf_p = Decimal(str(sp_raw)) if sp_raw is not None else None
                cp_raw = raw.get("competitor_min_unit_price")
                comp_p = Decimal(str(cp_raw)) if cp_raw is not None else None
                is_promo = bool(raw["is_promo"]) if raw.get("is_promo") is not None else None
                ref = str(raw.get("source_ref", ""))
                q, codes = classify_observation(
                    observed_sales_units=obs_sales,
                    closing_stock_units=closing,
                    known_intraday_stockout=bool(raw.get("known_intraday_stockout", False)),
                    known_intraday_replenishment=bool(raw.get("known_intraday_replenishment", False)),
                    contradictory_evidence=bool(raw.get("contradictory_evidence", False)),
                )
            observations.append(DemandObservation(
                sku=sku,
                store_id=store_id,
                business_date=d,
                observed_sales_units=obs_sales,
                closing_stock_units=closing,
                opening_stock_units=opening,
                known_receipt_units=receipts,
                shelf_price=shelf_p,
                competitor_min_unit_price=comp_p,
                is_promo=is_promo,
                quality=q,
                reason_codes=codes,
                world_version=world_version,
                scenario_id=scenario_id,
                evidence_origin=evidence_origin,
                knowledge_available_date=d,
                source_ref=ref,
            ))
    return observations, errors
