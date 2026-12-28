"""Offline Open Food Facts Open Prices competitive research adapter (Phase 4-R).

Rules:
- Canonical observation key: (product_code, location_id, observed_at_utc, pack_quantity_dec,
  pack_unit, price_dec, currency, is_promotion).
- Collapses exact identical repeats (even across different observation_ids or duplicated pandas indexes!).
- Rejects conflicting identities (same product+location+timestamp with conflicting price/promo/pack).
- Uses Decimal for prices & pack quantities before rounding.
- Enforces true boolean `is_promotion` values and timezone-aware timestamps.
- Reports raw rows, unique eligible observations, duplicates collapsed, exclusions, and rates separately.
- NEVER generates executable price actions, market share claims, or causal elasticity.
"""
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from contracts.research import (
    DatasetManifest,
    FirstKnownAtStatus,
    LicenseReviewStatus,
    OperatingMode,
    QuarantineReason,
)
from engines.research.catalog import ResearchCatalog, file_sha256, validate_dataframe

ADAPTER_VERSION = "off-open-prices-adapter@2.0.0"
REQUIRED_COLUMNS = (
    "observation_id",
    "product_code",
    "pack_quantity",
    "pack_unit",
    "price",
    "currency",
    "location_id",
    "observed_at",
    "is_promotion",
)


def _to_dec(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        d = Decimal(str(val))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() else None


def evaluate_competitive_observations(
    df: pd.DataFrame,
    *,
    as_of: datetime,
    stale_after_days: int = 14,
    target_currency: str = "GBP",
    target_pack_unit: str = "g",
    reference_catalog: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compare observations strictly like-for-like, deduplicating canonical identical repeats."""
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")

    work = df.reset_index(drop=True)  # Safe even with duplicated pandas index labels!
    rejections: dict[str, int] = {}
    comparable_rows: list[dict[str, Any]] = []
    seen_canonical: set[tuple[Any, ...]] = set()
    identity_payloads: dict[tuple[str, str, str], set[tuple[Any, ...]]] = {}
    duplicates_collapsed = 0
    raw_rows = len(work)

    parsed_ts = pd.to_datetime(work["observed_at"], errors="coerce", utc=True, format="mixed")
    for idx in range(raw_rows):
        row = work.iloc[idx]
        ts = parsed_ts.iloc[idx]
        if pd.isna(ts):
            rejections["INVALID_TIMESTAMP"] = rejections.get("INVALID_TIMESTAMP", 0) + 1
            continue
        ts_utc = ts.to_pydatetime().astimezone(UTC)
        if ts_utc > as_of.astimezone(UTC):
            rejections["FUTURE_OBSERVATION_EXCLUDED"] = rejections.get("FUTURE_OBSERVATION_EXCLUDED", 0) + 1
            continue
        age_days = (as_of.astimezone(UTC) - ts_utc).total_seconds() / 86400.0
        if age_days > stale_after_days:
            rejections["STALE_OBSERVATION"] = rejections.get("STALE_OBSERVATION", 0) + 1
            continue
        cur = str(row["currency"]).upper().strip()
        if cur != target_currency:
            rejections["CURRENCY_MISMATCH"] = rejections.get("CURRENCY_MISMATCH", 0) + 1
            continue
        unit = str(row["pack_unit"]).lower().strip()
        if unit != target_pack_unit:
            rejections["PACK_UNIT_MISMATCH"] = rejections.get("PACK_UNIT_MISMATCH", 0) + 1
            continue
        promo_raw = row["is_promotion"]
        if not isinstance(promo_raw, (bool, np.bool_)):
            rejections["NON_BOOLEAN_PROMOTION_FLAG"] = rejections.get("NON_BOOLEAN_PROMOTION_FLAG", 0) + 1
            continue
        promo = bool(promo_raw)
        pack_dec = _to_dec(row["pack_quantity"])
        price_dec = _to_dec(row["price"])
        if pack_dec is None or pack_dec <= 0 or price_dec is None or price_dec <= 0:
            rejections["INVALID_PRICE_OR_PACK"] = rejections.get("INVALID_PRICE_OR_PACK", 0) + 1
            continue
        code = str(row["product_code"]).strip()
        loc = str(row["location_id"]).strip()
        if reference_catalog is not None:
            ref = reference_catalog.get(code)
            if ref is None:
                rejections["UNMATCHED_PRODUCT_CODE"] = rejections.get("UNMATCHED_PRODUCT_CODE", 0) + 1
                continue
            ref_unit = ref.get("pack_unit")
            if ref_unit is not None and str(ref_unit).lower().strip() != unit:
                rejections["REFERENCE_UNIT_MISMATCH"] = rejections.get("REFERENCE_UNIT_MISMATCH", 0) + 1
                continue

        canon_key = (code, loc, ts_utc.isoformat(), pack_dec.normalize(), unit, price_dec.normalize(), cur, promo)
        if canon_key in seen_canonical:
            duplicates_collapsed += 1
            continue
        # Detect conflicting observations at the exact same (product, location, timestamp)
        base_id = (code, loc, ts_utc.isoformat())
        payload = (pack_dec.normalize(), unit, price_dec.normalize(), cur, promo)
        seen_canonical.add(canon_key)
        identity_payloads.setdefault(base_id, set()).add(payload)

        unit_price_100 = ((price_dec / pack_dec) * Decimal("100")).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        comparable_rows.append({
            "_key": base_id,
            "observation_id": str(row["observation_id"]),
            "product_code": code,
            "location_id": loc,
            "unit_price_per_100": str(unit_price_100),
            "price": str(price_dec.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
            "pack_quantity": str(pack_dec),
            "pack_unit": unit,
            "currency": cur,
            "is_promotion": promo,
            "age_days": round(age_days, 2),
        })

    # Without an authoritative revision, neither conflicting price is eligible.
    eligible = [r for r in comparable_rows if len(identity_payloads[r["_key"]]) == 1]
    if len(eligible) != len(comparable_rows):
        rejections["CONFLICTING_DUPLICATE_IDENTITY"] = len(comparable_rows) - len(eligible)
    comparable_rows = eligible

    by_product: dict[str, Any] = {}
    sparse_threshold_sensitivity: dict[str, int] = {}
    if comparable_rows:
        comp_df = pd.DataFrame(comparable_rows)
        comp_df["_up"] = comp_df["unit_price_per_100"].map(float)
        for code, grp in comp_df.groupby("product_code", sort=True):
            by_product[str(code)] = {
                "obs_count": int(len(grp)),
                "distinct_locations": int(grp["location_id"].nunique()),
                "median_unit_price_per_100": round(float(grp["_up"].median()), 4),
                "min_unit_price_per_100": round(float(grp["_up"].min()), 4),
                "max_unit_price_per_100": round(float(grp["_up"].max()), 4),
                "promo_share": round(float(grp["is_promotion"].mean()), 4),
            }
        for min_obs in (1, 2, 3, 5):
            sparse_threshold_sensitivity[f"min_obs_{min_obs}"] = sum(
                1 for v in by_product.values() if v["obs_count"] >= min_obs
            )
    else:
        for min_obs in (1, 2, 3, 5):
            sparse_threshold_sensitivity[f"min_obs_{min_obs}"] = 0

    matched = len(comparable_rows)
    return {
        "raw_rows": raw_rows,
        "total_observations": raw_rows,
        "duplicates_flagged": duplicates_collapsed,
        "duplicates_collapsed": duplicates_collapsed,
        "comparable_observations": matched,
        "unique_eligible_observations": matched,
        "match_coverage_rate": round(matched / raw_rows, 4) if raw_rows > 0 else None,
        "rejection_reasons": rejections,
        "by_product_summary": by_product,
        "sparse_coverage_sensitivity_products_retained": sparse_threshold_sensitivity,
        "executable_price_actions_generated": 0,
        "market_share_inferred": False,
        "causal_elasticity_inferred": False,
    }


def build_schema_fixture_dataframe() -> pd.DataFrame:
    """Explicit synthetic schema fixture (NOT live Open Food Facts prices)."""
    base = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    rows = [
        {"observation_id": "FIX-1", "product_code": "5000159461122", "pack_quantity": 100.0, "pack_unit": "g", "price": 1.25, "currency": "GBP", "location_id": "OFF-LOC-1", "observed_at": (base - timedelta(days=2)).isoformat(), "is_promotion": False},
        {"observation_id": "FIX-2", "product_code": "5000159461122", "pack_quantity": 100.0, "pack_unit": "g", "price": 1.15, "currency": "GBP", "location_id": "OFF-LOC-2", "observed_at": (base - timedelta(days=4)).isoformat(), "is_promotion": True},
        {"observation_id": "FIX-3", "product_code": "5000159461122", "pack_quantity": 100.0, "pack_unit": "g", "price": 1.30, "currency": "GBP", "location_id": "OFF-LOC-3", "observed_at": (base - timedelta(days=25)).isoformat(), "is_promotion": False},
        {"observation_id": "FIX-4", "product_code": "5000159461122", "pack_quantity": 100.0, "pack_unit": "g", "price": 1.50, "currency": "EUR", "location_id": "OFF-LOC-4", "observed_at": (base - timedelta(days=1)).isoformat(), "is_promotion": False},
        {"observation_id": "FIX-5", "product_code": "5000159461122", "pack_quantity": 1.0, "pack_unit": "l", "price": 2.00, "currency": "GBP", "location_id": "OFF-LOC-5", "observed_at": (base - timedelta(days=1)).isoformat(), "is_promotion": False},
        {"observation_id": "FIX-6", "product_code": "9999999999999", "pack_quantity": 250.0, "pack_unit": "g", "price": 3.40, "currency": "GBP", "location_id": "OFF-LOC-1", "observed_at": (base - timedelta(days=3)).isoformat(), "is_promotion": False},
    ]
    return pd.DataFrame(rows)


def run_competitive_research(
    *,
    catalog: ResearchCatalog,
    input_df: pd.DataFrame,
    source_kind: str,
    source_uri: str,
    as_of: datetime,
    file_path: Path | None = None,
    license_ref: str = "ODbL 1.0 (Open Food Facts Open Prices — verify current terms prior to operational use)",
    license_status: LicenseReviewStatus = LicenseReviewStatus.PENDING_REVIEW,
    dataset_version: str = "off-prices-v2",
    reference_catalog: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if file_path is not None and file_path.exists():
        fsha, fsize = file_sha256(file_path)
    else:
        raw = json.dumps(input_df.to_dict(orient="records"), sort_keys=True, default=str).encode("utf-8")
        fsha = hashlib.sha256(raw).hexdigest()
        fsize = len(raw)

    quarantine_flags = (
        (QuarantineReason.SCHEMA_FIXTURE_ONLY,)
        if source_kind == "SCHEMA_FIXTURE_NOT_LIVE_SOURCE"
        else ()
    )
    manifest = DatasetManifest(
        dataset_id="openfoodfacts-open-prices",
        dataset_version=dataset_version,
        release_revision=dataset_version,
        file_sha256=fsha,
        byte_size=fsize,
        source_uri=source_uri,
        source_timezone="UTC",
        source_time_start=str(input_df["observed_at"].min()) if "observed_at" in input_df.columns and len(input_df) else None,
        source_time_end=str(input_df["observed_at"].max()) if "observed_at" in input_df.columns and len(input_df) else None,
        first_known_at=None,
        first_known_at_status=FirstKnownAtStatus.UNKNOWN_NOT_PUBLISHED,
        acquired_at=datetime.now(UTC),
        license_reference=license_ref,
        license_review_status=license_status,
        attribution="Open Food Facts Open Prices contributors — ODbL attribution preserved",
        entity_id_columns=("observation_id",),
        grain="price-observation",
        unit="CURRENCY_PER_PACK_RECORDED_IN_ROW",
        currency="MIXED_PER_ROW",
        is_physical_unit=False,
        transformation_version=ADAPTER_VERSION,
        operating_mode=OperatingMode.REAL_DATA_RESEARCH,
        source_kind=source_kind,  # type: ignore[arg-type]
        quarantine_reasons=quarantine_flags,
    )
    qr = validate_dataframe(
        input_df,
        manifest=manifest,
        required_columns=REQUIRED_COLUMNS,
        timestamp_columns=("observed_at",),
        numeric_columns=("pack_quantity", "price"),
    )
    audit = catalog.register_dataset(
        manifest,
        quality_report=qr,
        rows_in=len(input_df),
        rows_out=len(input_df) if qr.passed else 0,
        note=f"source_kind={source_kind}",
    )
    eval_res = (
        evaluate_competitive_observations(input_df, as_of=as_of, reference_catalog=reference_catalog)
        if qr.passed
        else {}
    )
    return {
        "source_kind": source_kind,
        "manifest_sha256": qr.manifest_sha256,
        "ingestion_status": audit.status.value,
        "quality_passed": qr.passed,
        "evaluation": eval_res,
        "warnings": [
            "NO_EXECUTABLE_PRICE_ACTIONS_GENERATED",
            "NO_MARKET_SHARE_OR_ELASTICITY_INFERRED",
            "RESEARCH_ONLY_NOT_OPERATIONAL",
        ] + (["SCHEMA_FIXTURE_NOT_LIVE_SOURCE"] if source_kind == "SCHEMA_FIXTURE_NOT_LIVE_SOURCE" else []),
    }
