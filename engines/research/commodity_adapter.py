"""Offline World Bank Pink Sheet commodity research adapter (Phase 4-R).

Point-in-time & revision-safe rules:
- Resolves each monthly observation AS KNOWN at each rolling origin using `available_at`
  (explicit timestamp when provided, or `period_month + release_lag_days` on synthetic fixtures).
- Never counts multiple revisions of the same month as separate months!
- Separates target scoring vintage (latest revision) from training vintage (latest revision <= origin).
- Rejects/quarantines unresolved revision ties with conflicting values, incompatible currencies/units,
  negative/non-finite lags, and missing required FX.
- Makes ZERO supplier-cost, pass-through, or margin claims absent exposure/contract evidence.
- Distinguishes LIVE_SOURCE from SCHEMA_FIXTURE_NOT_LIVE_SOURCE explicitly.
"""
from datetime import UTC, datetime, timedelta
import hashlib
import json
import math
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

ADAPTER_VERSION = "wb-pinksheet-adapter@2.0.0"
REQUIRED_COLUMNS = (
    "series_id",
    "commodity_name",
    "period_month",
    "price_value",
    "unit",
    "currency",
    "release_lag_days",
    "source_revision",
    "fx_available",
)


def _ses_one_step(hist: list[float], alpha: float = 0.3) -> float:
    level = hist[0]
    for v in hist[1:]:
        level = alpha * v + (1.0 - alpha) * level
    return level


def _ma_one_step(hist: list[float], window: int = 3) -> float:
    w = hist[-min(window, len(hist)):]
    return sum(w) / len(w)


def _resolve_available_date(row: pd.Series) -> pd.Timestamp:
    """Resolve publication/availability timestamp for a vintage row."""
    if "available_at" in row.index and pd.notna(row["available_at"]):
        ts = pd.to_datetime(row["available_at"], utc=True, errors="raise")
        return ts
    pm = pd.to_datetime(row["period_month"], utc=True, errors="raise")
    lag = float(row["release_lag_days"])
    if not math.isfinite(lag) or lag < 0:
        raise ValueError(f"INVALID_RELEASE_LAG: {lag!r}")
    return pm + timedelta(days=lag)


def _resolve_vintage_as_of(grp: pd.DataFrame, origin_ts: pd.Timestamp) -> dict[str, float]:
    """Return {period_month_str: price_value} using ONLY revisions with available_at <= origin_ts.
    Raises ValueError on unresolved ties with conflicting values at identical (available_at, revision).
    """
    elig = grp[grp["_available_at"] <= origin_ts]
    if elig.empty:
        return {}
    out: dict[str, float] = {}
    for pm, sub in elig.groupby("_pm_key", sort=True):
        max_avail = sub["_available_at"].max()
        latest_t = sub[sub["_available_at"] == max_avail]
        if len(latest_t) > 1:
            # Break tie by lexicographically highest revision ID ONLY if distinct; reject conflicting identical revision!
            vals_by_rev = latest_t.groupby(latest_t["source_revision"].astype(str))["price_value"].nunique()
            if (vals_by_rev > 1).any():
                raise ValueError(f"UNRESOLVED_REVISION_TIE: period={pm} has conflicting values for same revision")
            max_rev = latest_t["source_revision"].astype(str).max()
            chosen = latest_t[latest_t["source_revision"].astype(str) == max_rev]
            if chosen["price_value"].nunique() > 1:
                raise ValueError(f"UNRESOLVED_REVISION_TIE: period={pm}")
            out[str(pm)] = float(chosen["price_value"].iloc[0])
        else:
            out[str(pm)] = float(latest_t["price_value"].iloc[0])
    return out


def _resolve_target_vintage(grp: pd.DataFrame) -> dict[str, float]:
    """Latest available vintage for target scoring only (never fed into training features)."""
    far_future = pd.Timestamp("9999-12-31", tz="UTC")
    return _resolve_vintage_as_of(grp, far_future)


def evaluate_commodity_series(
    df: pd.DataFrame,
    *,
    min_history: int = 12,
    require_fx: bool = False,
) -> dict[str, Any]:
    """Point-in-time rolling-origin 1-step-ahead evaluation respecting release lag and revisions."""
    results: dict[str, Any] = {}
    for sid, raw_grp in df.groupby("series_id", sort=True):
        g = raw_grp.copy()
        units = sorted(g["unit"].astype(str).str.strip().unique().tolist())
        currencies = sorted(g["currency"].astype(str).str.upper().str.strip().unique().tolist())
        if len(units) != 1:
            results[str(sid)] = {"status": "QUARANTINED_INCOMPATIBLE_UNITS", "units": units}
            continue
        if len(currencies) != 1:
            results[str(sid)] = {"status": "QUARANTINED_INCOMPATIBLE_CURRENCIES", "currencies": currencies}
            continue
        if require_fx and not bool(g["fx_available"].all()):
            results[str(sid)] = {"status": "QUARANTINED_MISSING_REQUIRED_FX", "currency": currencies[0]}
            continue

        # Validate release lags
        lags = pd.to_numeric(g["release_lag_days"], errors="coerce")
        if lags.isna().any() or (lags < 0).any() or not np.all(np.isfinite(lags.to_numpy(dtype=np.float64))):
            results[str(sid)] = {"status": "QUARANTINED_INVALID_RELEASE_LAG"}
            continue

        g["_pm_ts"] = pd.to_datetime(g["period_month"], utc=True, errors="raise")
        g["_pm_key"] = g["_pm_ts"].dt.strftime("%Y-%m-01")
        g["_available_at"] = g.apply(_resolve_available_date, axis=1)

        try:
            target_vintage = _resolve_target_vintage(g)
        except ValueError as exc:
            results[str(sid)] = {"status": "QUARANTINED_REVISION_TIE", "detail": str(exc)}
            continue

        distinct_months = sorted(target_vintage.keys())
        n_distinct_months = len(distinct_months)
        if n_distinct_months < min_history + 3:
            results[str(sid)] = {
                "unit": units[0],
                "currency": currencies[0],
                "n_points": n_distinct_months,
                "n_raw_rows": int(len(g)),
                "status": "INSUFFICIENT_HISTORY",
            }
            continue

        acts: list[float] = []
        preds: dict[str, list[float]] = {"last_observed": [], "ma_3": [], "ses_03": []}
        skipped_unavailable = 0

        for i in range(min_history, n_distinct_months):
            target_month = distinct_months[i]
            origin_ts = pd.to_datetime(target_month, utc=True)
            # Only observations whose release/available_at <= origin_ts can enter training!
            known = _resolve_vintage_as_of(g, origin_ts)
            known_months = sorted(m for m in known.keys() if m < target_month)
            if len(known_months) < min_history:
                skipped_unavailable += 1
                continue
            hist = [known[m] for m in known_months]
            acts.append(target_vintage[target_month])
            preds["last_observed"].append(hist[-1])
            preds["ma_3"].append(_ma_one_step(hist, 3))
            preds["ses_03"].append(_ses_one_step(hist, 0.3))

        if not acts:
            results[str(sid)] = {
                "unit": units[0],
                "currency": currencies[0],
                "n_points": n_distinct_months,
                "n_raw_rows": int(len(g)),
                "skipped_due_to_release_lag": skipped_unavailable,
                "status": "INSUFFICIENT_AVAILABLE_HISTORY_AT_ORIGINS",
            }
            continue

        a = np.asarray(acts, dtype=np.float64)
        denom = float(np.sum(np.abs(a)))
        metrics = {}
        for mid, plist in preds.items():
            p = np.asarray(plist, dtype=np.float64)
            err = p - a
            metrics[mid] = {
                "n_eval": int(a.size),
                "mae": round(float(np.mean(np.abs(err))), 6),
                "rmse": round(float(np.sqrt(np.mean(err ** 2))), 6),
                "wape": round(float(np.sum(np.abs(err)) / denom), 6) if denom > 0 else None,
                "signed_bias": round(float(np.sum(err) / float(np.sum(a))), 6) if float(np.sum(a)) != 0 else None,
            }
        results[str(sid)] = {
            "unit": units[0],
            "currency": currencies[0],
            "commodity_name": str(g["commodity_name"].iloc[0]),
            "n_points": n_distinct_months,
            "n_raw_rows": int(len(g)),
            "skipped_due_to_release_lag": skipped_unavailable,
            "release_lag_days_min": int(lags.min()),
            "release_lag_days_max": int(lags.max()),
            "fx_available_rate": float(g["fx_available"].mean()),
            "source_revisions": sorted(g["source_revision"].astype(str).unique().tolist()),
            "metrics": metrics,
            "commercial_cost_claim": "NONE_ABSENT_EXPOSURE_AND_CONTRACT_EVIDENCE",
        }
    return results


def build_schema_fixture_dataframe() -> pd.DataFrame:
    """Explicit synthetic schema fixture (NOT live World Bank prices)."""
    rows = []
    for m_idx in range(24):
        yr = 2024 + (m_idx // 12)
        mo = (m_idx % 12) + 1
        pm = f"{yr:04d}-{mo:02d}-01"
        avail = (pd.Timestamp(pm, tz="UTC") + timedelta(days=5)).isoformat()
        rows.append({
            "series_id": "FIXTURE_COCOA_USD_KG",
            "commodity_name": "Cocoa (schema fixture, not live data)",
            "period_month": pm,
            "available_at": avail,
            "price_value": round(4.00 + 0.08 * m_idx + 0.15 * np.sin(m_idx / 2.0), 4),
            "unit": "USD/kg",
            "currency": "USD",
            "release_lag_days": 5,
            "source_revision": "fixture-rev-1",
            "fx_available": False,
        })
        rows.append({
            "series_id": "FIXTURE_PALM_OIL_USD_MT",
            "commodity_name": "Palm Oil (schema fixture, not live data)",
            "period_month": pm,
            "available_at": avail,
            "price_value": round(900.0 + 6.0 * m_idx + 18.0 * np.cos(m_idx / 3.0), 2),
            "unit": "USD/mt",
            "currency": "USD",
            "release_lag_days": 5,
            "source_revision": "fixture-rev-1",
            "fx_available": False,
        })
    return pd.DataFrame(rows)


def run_commodity_research(
    *,
    catalog: ResearchCatalog,
    input_df: pd.DataFrame,
    source_kind: str,
    source_uri: str,
    file_path: Path | None = None,
    license_ref: str = "World Bank Open Data / CC BY 4.0 (verify current terms prior to operational use)",
    license_status: LicenseReviewStatus = LicenseReviewStatus.PENDING_REVIEW,
    dataset_version: str = "pinksheet-v2",
) -> dict[str, Any]:
    if source_kind != "SCHEMA_FIXTURE_NOT_LIVE_SOURCE" and (
        "available_at" not in input_df or input_df["available_at"].isna().any()
    ):
        raise ValueError("MISSING_VERIFIED_AVAILABILITY")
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
        dataset_id="worldbank-pink-sheet",
        dataset_version=dataset_version,
        release_revision=str(input_df["source_revision"].iloc[0]) if "source_revision" in input_df.columns and len(input_df) else "unknown",
        file_sha256=fsha,
        byte_size=fsize,
        source_uri=source_uri,
        source_timezone="UTC",
        source_time_start=str(input_df["period_month"].min()) if "period_month" in input_df.columns and len(input_df) else None,
        source_time_end=str(input_df["period_month"].max()) if "period_month" in input_df.columns and len(input_df) else None,
        first_known_at=None,
        first_known_at_status=(
            FirstKnownAtStatus.INFERRED_PUBLICATION_LAG
            if source_kind == "SCHEMA_FIXTURE_NOT_LIVE_SOURCE"
            else FirstKnownAtStatus.UNKNOWN_NOT_PUBLISHED
        ),
        acquired_at=datetime.now(UTC),
        license_reference=license_ref,
        license_review_status=license_status,
        attribution="World Bank Commodity Price Data (Pink Sheet) — attribution preserved",
        entity_id_columns=("series_id", "period_month", "source_revision"),
        grain="commodity-month-revision",
        unit="MIXED_PER_SERIES_RECORDED_IN_ROW",
        currency="USD",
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
        timestamp_columns=("period_month",),
        numeric_columns=("price_value", "release_lag_days"),
    )
    audit = catalog.register_dataset(
        manifest,
        quality_report=qr,
        rows_in=len(input_df),
        rows_out=len(input_df) if qr.passed else 0,
        note=f"source_kind={source_kind}",
    )
    eval_res = evaluate_commodity_series(input_df) if qr.passed else {}
    return {
        "source_kind": source_kind,
        "manifest_sha256": qr.manifest_sha256,
        "ingestion_status": audit.status.value,
        "quality_passed": qr.passed,
        "row_count": qr.row_count,
        "series_evaluations": eval_res,
        "warnings": [
            "NO_SUPPLIER_CONTRACT_PASS_THROUGH_MODELED",
            "NO_FX_CONVERSION_APPLIED_WHERE_FX_UNAVAILABLE",
            "RESEARCH_ONLY_NOT_OPERATIONAL",
        ] + (["SCHEMA_FIXTURE_NOT_LIVE_SOURCE"] if source_kind == "SCHEMA_FIXTURE_NOT_LIVE_SOURCE" else []),
    }
