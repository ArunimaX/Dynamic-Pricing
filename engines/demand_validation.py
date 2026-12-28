"""Pure validation & deterministic canonical fingerprinting for demand datasets (Phase 2C-1)."""
from collections import Counter
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
import hashlib
import json
import math
from typing import Any, Literal

import numpy as np
import pandas as pd

from contracts.demand import (
    DemandDatasetManifest,
    DemandDatasetValidationReport,
    DemandFeatureSpec,
    DemandObservation,
    ObservationQuality,
    TemporalSplitDefinition,
)
from engines.demand_features import FEATURE_ENGINE_VERSION
from engines.demand_observations import OBSERVATION_CLASSIFIER_VERSION

TRANSFORMATION_VERSION = "demand-pipeline@1.1.0"


def _canon(v: Any) -> Any:
    if isinstance(v, Decimal):
        if not v.is_finite():
            raise ValueError(f"non-finite Decimal cannot be fingerprinted: {v}")
        return format(v.normalize(), "f")
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, (bool, np.bool_)):
        return bool(v)
    if isinstance(v, (float, np.floating)):
        fv = float(v)
        if math.isnan(fv):
            return None
        if math.isinf(fv):
            raise ValueError(f"non-finite float cannot be fingerprinted: {fv}")
        rv = round(fv, 8)
        return 0.0 if rv == 0.0 else rv
    if isinstance(v, np.integer):
        return int(v)
    if isinstance(v, dict):
        return {str(k): _canon(val) for k, val in sorted(v.items(), key=lambda kv: str(kv[0]))}
    if isinstance(v, (list, tuple)):
        return [_canon(x) for x in v]
    if v is pd.NA:
        return None
    return v


def fingerprint_obj(obj: Any) -> str:
    payload = json.dumps(_canon(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def fingerprint_observations(observations: Sequence[DemandObservation]) -> str:
    ordered = sorted(
        observations,
        key=lambda o: (o.world_version, o.scenario_id, o.sku, o.store_id, o.business_date),
    )
    rows = [
        {
            "wv": o.world_version,
            "sc": o.scenario_id,
            "sku": o.sku,
            "st": o.store_id,
            "d": o.business_date.isoformat(),
            "sales": o.observed_sales_units,
            "stock": o.closing_stock_units,
            "price": str(o.shelf_price) if o.shelf_price is not None else None,
            "comp": str(o.competitor_min_unit_price) if o.competitor_min_unit_price is not None else None,
            "q": o.quality.value,
        }
        for o in ordered
    ]
    return fingerprint_obj(rows)


def fingerprint_frame(df: pd.DataFrame) -> str:
    """Fast deterministic SHA-256 fingerprint over sorted columns & canonicalized values.

    Rejects duplicate composite keys and non-finite floats (±inf). Normalizes -0.0 to 0.0.
    """
    if df.empty:
        return fingerprint_obj([])
    sort_cols = [c for c in ("world_version", "scenario_id", "sku", "store_id", "origin_date") if c in df.columns]
    cols = sorted(df.columns)
    ordered = df.sort_values(sort_cols, kind="mergesort")[cols] if sort_cols else df[cols]
    if sort_cols and ordered.duplicated(subset=sort_cols).any():
        raise ValueError(f"duplicate keys found in feature frame for columns {sort_cols}")

    h = hashlib.sha256()
    h.update(json.dumps(cols, separators=(",", ":"), ensure_ascii=True).encode("utf-8"))
    h.update(b"\n")
    for col in cols:
        series = ordered[col]
        h.update(col.encode("utf-8"))
        h.update(b":")
        if pd.api.types.is_bool_dtype(series.dtype):
            arr = series.to_numpy(dtype=np.uint8, na_value=255)
            h.update(b"B:")
            h.update(arr.tobytes())
        elif pd.api.types.is_float_dtype(series.dtype):
            arr = series.to_numpy(dtype=np.float64, na_value=np.nan)
            if np.isinf(arr).any():
                raise ValueError(f"non-finite float cannot be fingerprinted in column '{col}'")
            rounded = np.round(arr, 8)
            rounded = np.where(rounded == 0.0, 0.0, rounded)
            # Canonical NaN bit pattern (quiet NaN via fixed placeholder mask)
            nan_mask = np.isnan(rounded)
            h.update(b"F:")
            h.update(nan_mask.tobytes())
            h.update(np.where(nan_mask, 0.0, rounded).tobytes())
        elif pd.api.types.is_integer_dtype(series.dtype):
            arr = series.to_numpy(dtype=np.int64)
            h.update(b"I:")
            h.update(arr.tobytes())
        else:
            tokens = [
                "\x00" if (v is None or v is pd.NA or (isinstance(v, float) and math.isnan(v)))
                else (v.isoformat() if isinstance(v, date) else str(v))
                for v in series.tolist()
            ]
            h.update(b"S:")
            h.update("\x1f".join(tokens).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def validate_observations(
    observations: Sequence[DemandObservation],
    *,
    extra_errors: Sequence[str] = (),
) -> DemandDatasetValidationReport:
    errors = list(extra_errors)
    warnings: list[str] = []
    seen_keys: set[tuple[str, str, str, str, date]] = set()
    dup_count = 0
    for o in observations:
        k = (o.world_version, o.scenario_id, o.sku, o.store_id, o.business_date)
        if k in seen_keys:
            dup_count += 1
        else:
            seen_keys.add(k)
    if dup_count > 0:
        errors.append(f"DUPLICATE_OBSERVATION_KEY_COUNT:{dup_count}")

    counts = Counter(o.quality.value for o in observations)
    series = {(o.world_version, o.scenario_id, o.sku, o.store_id) for o in observations}

    inconsistent = counts.get(ObservationQuality.INCONSISTENT_EVIDENCE.value, 0)
    if inconsistent > 0:
        errors.append(f"INCONSISTENT_EVIDENCE_COUNT:{inconsistent}")

    pot_cens = counts.get(ObservationQuality.POTENTIALLY_CENSORED.value, 0)
    if pot_cens > 0:
        warnings.append(f"POTENTIALLY_CENSORED_COUNT:{pot_cens}")

    missing = counts.get(ObservationQuality.MISSING_SALES.value, 0) + counts.get(ObservationQuality.MISSING_STOCK.value, 0)
    if missing > 0:
        warnings.append(f"MISSING_OBSERVATIONS_COUNT:{missing}")

    eligible = (
        counts.get(ObservationQuality.OBSERVED_AVAILABLE.value, 0)
        + counts.get(ObservationQuality.ZERO_SALES_AVAILABLE.value, 0)
    )
    return DemandDatasetValidationReport(
        total_observations=len(observations),
        series_count=len(series),
        eligible_count=eligible,
        potentially_censored_count=pot_cens,
        missing_count=missing,
        error_count=len(errors),
        warning_count=len(warnings),
        errors=tuple(errors),
        warnings=tuple(warnings),
        quality_counts=dict(sorted(counts.items())),
        is_valid=len(errors) == 0,
    )


def build_manifest(
    *,
    dataset_id: str,
    source_world_version: str,
    dataset_type: Literal["REFERENCE", "EVALUATION"],
    spec: DemandFeatureSpec,
    observations: Sequence[DemandObservation],
    feature_frame: pd.DataFrame,
    report: DemandDatasetValidationReport,
    as_of_date: date,
    splits: Sequence[TemporalSplitDefinition] = (),
    seed: int | None = None,
) -> DemandDatasetManifest:
    dates = [o.business_date for o in observations]
    products = {o.sku for o in observations}
    stores = {o.store_id for o in observations}
    return DemandDatasetManifest(
        dataset_id=dataset_id,
        source_world_version=source_world_version,
        dataset_type=dataset_type,
        feature_spec_version=spec.version,
        observation_version=OBSERVATION_CLASSIFIER_VERSION,
        transformation_version=TRANSFORMATION_VERSION,
        seed=seed,
        source_fingerprint=fingerprint_observations(observations),
        feature_config_fingerprint=fingerprint_obj(spec.model_dump(mode="json")),
        output_fingerprint=fingerprint_frame(feature_frame),
        as_of_date=as_of_date,
        date_start=min(dates) if dates else None,
        date_end=max(dates) if dates else None,
        products_count=len(products),
        stores_count=len(stores),
        series_count=report.series_count,
        input_row_count=len(observations),
        output_row_count=len(feature_frame),
        feature_count=len(feature_frame.columns),
        quality_counts=report.quality_counts,
        exclusion_reasons={
            "missing": report.missing_count,
            "potentially_censored": report.potentially_censored_count,
        },
        splits=tuple(splits),
        metadata={"feature_engine_version": FEATURE_ENGINE_VERSION},
    )
