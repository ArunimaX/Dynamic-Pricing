"""Pure vectorized, point-in-time-correct temporal feature engineering (Phase 2C-1).

Alignment convention (forecast origin T -> target date T + horizon_days):
- For next-day forecasting (horizon_days=1): origin T predicts T+1.
  - `lag_1`  = observed sales on T
  - `lag_7`  = observed sales on T-6
  - `lag_14` = observed sales on T-13
  - `lag_28` = observed sales on T-27
  - `rolling_mean_7` / `rolling_sum_7` = window [T-6 .. T] inclusive (7 days ending at T)
- For horizon H: ALL historical features strictly use observations <= T (never target dates).
- Calendar features (`target_*`) describe target date T+H (known in advance).
- Zero hidden simulator parameters or synthetic latent demand ever enter this module.
"""
from collections.abc import Sequence
from datetime import date, timedelta
import json
from pathlib import Path
from typing import Literal

import numpy as np
import pandas as pd

from contracts.demand import (
    DemandFeatureSpec,
    DemandObservation,
    ObservationQuality,
    TemporalSplitDefinition,
)

FEATURE_ENGINE_VERSION = "demand-features@1.1.0"
DEFAULT_SPEC_PATH = Path(__file__).resolve().parents[1] / "policy" / "demand_features.v1.json"

IDENTIFIER_COLUMNS: frozenset[str] = frozenset({
    "world_version", "scenario_id", "sku", "store_id", "origin_date",
})
TARGET_METADATA_COLUMNS: frozenset[str] = frozenset({
    "horizon_days", "target_date",
})
PROVENANCE_COLUMNS: frozenset[str] = frozenset({
    "has_min_history",
})
FORBIDDEN_TRUTH_COLUMNS: frozenset[str] = frozenset({
    "latent_demand_units", "observed_sales_units", "lost_demand_units",
    "true_censored", "true_elasticity", "target_sales", "target_demand",
})

# Affirmative, fail-closed predictor registry (default spec: lags=[1,2,3,7,14,21,28], windows=[3,7,14,28]).
# Any column NOT explicitly listed in APPROVED_FEATURE_GROUPS is quarantined and excluded from model inputs.
_DEFAULT_LAGS: tuple[int, ...] = (1, 2, 3, 7, 14, 21, 28)
_DEFAULT_WINDOWS: tuple[int, ...] = (3, 7, 14, 28)

APPROVED_FEATURE_GROUPS: dict[str, frozenset[str]] = {
    "demand_history": frozenset(
        [f"lag_{k}" for k in _DEFAULT_LAGS]
        + [
            f"rolling_{stat}_{w}"
            for w in _DEFAULT_WINDOWS
            for stat in ("mean", "median", "std", "min", "max", "sum")
        ]
        + ["wow_change", "recent_vs_prior_7d_ratio", "nonzero_freq_28d", "days_since_last_sale"]
    ),
    "data_quality": frozenset(
        f"{metric}_{w}"
        for w in _DEFAULT_WINDOWS
        for metric in (
            "valid_obs_count", "missing_obs_count", "zero_sales_count",
            "pot_censored_count", "availability_ratio",
        )
    ),
    "historical_prices": frozenset({
        "shelf_price_lag_1", "shelf_price_lag_7", "price_change_7d", "price_pct_change_7d",
    }),
    "competitor_info": frozenset({
        "comp_unit_price_lag_1", "comp_gap_pct_lag_1",
    }),
    "inventory_availability": frozenset({
        "closing_stock_lag_1", "zero_stock_freq_28d", "days_since_last_stockout", "censoring_freq_28d",
    }),
    "calendar": frozenset({
        "target_dow", "target_is_weekend", "target_day_of_month",
        "target_month", "target_iso_week", "target_quarter",
    }),
}

APPROVED_MODEL_FEATURES: frozenset[str] = frozenset().union(*APPROVED_FEATURE_GROUPS.values())


def get_feature_group(col: str) -> str | None:
    """Return the governance group for an explicitly registered feature, or None."""
    for group_name, cols in APPROVED_FEATURE_GROUPS.items():
        if col in cols:
            return group_name
    return None


def classify_feature_columns(columns: Sequence[str]) -> dict[str, list[str]]:
    """Classify every feature-frame column into disjoint governance roles (fail-closed)."""
    result: dict[str, list[str]] = {
        "identifier": [],
        "target_metadata": [],
        "provenance": [],
        "forbidden_truth": [],
        "model_eligible": [],
        "unknown_quarantined": [],
    }
    for col in columns:
        if col in IDENTIFIER_COLUMNS:
            result["identifier"].append(col)
        elif col in TARGET_METADATA_COLUMNS:
            result["target_metadata"].append(col)
        elif col in PROVENANCE_COLUMNS:
            result["provenance"].append(col)
        elif col in FORBIDDEN_TRUTH_COLUMNS:
            result["forbidden_truth"].append(col)
        elif col in APPROVED_MODEL_FEATURES:
            result["model_eligible"].append(col)
        else:
            result["unknown_quarantined"].append(col)
    return result


def get_model_eligible_features(
    columns: Sequence[str],
    *,
    include_groups: Sequence[str] | None = None,
    strict: bool = False,
) -> tuple[str, ...]:
    """Return ordered allowlist of registered predictors safe for downstream forecasting.

    Fail-closed: unknown/unregistered columns are NEVER admitted.
    When `strict=True`, raises ValueError if any forbidden or unknown column is present.
    """
    classified = classify_feature_columns(columns)
    if strict and (classified["forbidden_truth"] or classified["unknown_quarantined"]):
        raise ValueError(
            f"unapproved columns detected: forbidden={classified['forbidden_truth']} "
            f"unknown={classified['unknown_quarantined']}"
        )
    allowed_set = (
        frozenset().union(*(APPROVED_FEATURE_GROUPS[g] for g in include_groups))
        if include_groups is not None
        else APPROVED_MODEL_FEATURES
    )
    return tuple(c for c in classified["model_eligible"] if c in allowed_set)


def load_feature_spec(path: Path | None = None) -> DemandFeatureSpec:
    data = json.loads((path or DEFAULT_SPEC_PATH).read_text(encoding="utf-8"))
    return DemandFeatureSpec.model_validate(data)


def build_feature_frame(
    observations: Sequence[DemandObservation],
    *,
    spec: DemandFeatureSpec | None = None,
    horizon_days: int = 1,
    origin_cutoff: date | None = None,
) -> pd.DataFrame:
    """Build deterministic point-in-time feature rows grouped strictly by (world, scenario, sku, store).

    If `origin_cutoff` is provided, only observations with `business_date <= origin_cutoff`
    are visible — guaranteeing zero future-data leakage even if later rows are present in input.
    """
    if horizon_days < 1:
        raise ValueError("horizon_days must be >= 1")
    fs = spec or load_feature_spec()
    if not observations:
        return pd.DataFrame()

    # Enforce strict point-in-time cutoff BEFORE constructing the frame
    visible = [
        o for o in observations
        if origin_cutoff is None or o.business_date <= origin_cutoff
    ]
    if not visible:
        return pd.DataFrame()

    records = [
        {
            "world_version": o.world_version,
            "scenario_id": o.scenario_id,
            "sku": o.sku,
            "store_id": o.store_id,
            "origin_date": o.business_date,
            "observed_sales": float(o.observed_sales_units) if o.observed_sales_units is not None else np.nan,
            "closing_stock": float(o.closing_stock_units) if o.closing_stock_units is not None else np.nan,
            "shelf_price": float(o.shelf_price) if o.shelf_price is not None else np.nan,
            "comp_unit_price": float(o.competitor_min_unit_price) if o.competitor_min_unit_price is not None else np.nan,
            "is_zero_stock": 1.0 if o.closing_stock_units == 0 else (0.0 if o.closing_stock_units is not None else np.nan),
            "is_pot_censored": 1.0 if o.quality in (ObservationQuality.POTENTIALLY_CENSORED, ObservationQuality.CONFIRMED_CENSORED) else 0.0,
            "is_zero_sales": 1.0 if o.observed_sales_units == 0 else (0.0 if o.observed_sales_units is not None else np.nan),
            "is_nonzero_sales": 1.0 if (o.observed_sales_units is not None and o.observed_sales_units > 0) else (0.0 if o.observed_sales_units is not None else np.nan),
            "is_available": 1.0 if o.quality in (ObservationQuality.OBSERVED_AVAILABLE, ObservationQuality.ZERO_SALES_AVAILABLE) else 0.0,
        }
        for o in visible
    ]
    df = pd.DataFrame(records).sort_values(
        ["world_version", "scenario_id", "sku", "store_id", "origin_date"],
        kind="mergesort",
    ).reset_index(drop=True)

    group_cols = ["world_version", "scenario_id", "sku", "store_id"]
    out_parts: list[pd.DataFrame] = []

    for key, g in df.groupby(group_cols, sort=True, observed=True):
        g = g.sort_values("origin_date", kind="mergesort").reset_index(drop=True)
        if g["origin_date"].duplicated().any():
            raise ValueError(f"duplicate origin_date detected for series {key}")
        observed_dates = set(g["origin_date"])
        # Reindex onto contiguous calendar so lags/rollings NEVER compress across missing days
        d_min = g["origin_date"].min()
        d_max = g["origin_date"].max()
        full_cal = [d_min + timedelta(days=i) for i in range((d_max - d_min).days + 1)]
        if len(full_cal) != len(g):
            cal_df = pd.DataFrame({"origin_date": full_cal})
            g = cal_df.merge(g, on="origin_date", how="left")
            g["world_version"] = key[0]
            g["scenario_id"] = key[1]
            g["sku"] = key[2]
            g["store_id"] = key[3]
            g["is_pot_censored"] = g["is_pot_censored"].fillna(0.0)
            g["is_available"] = g["is_available"].fillna(0.0)
        feat = pd.DataFrame({
            "world_version": key[0],
            "scenario_id": key[1],
            "sku": key[2],
            "store_id": key[3],
            "origin_date": g["origin_date"],
            "horizon_days": horizon_days,
            "target_date": g["origin_date"].map(lambda d: d + timedelta(days=horizon_days)),
        })

        s = g["observed_sales"]
        # Lags: lag_1 refers to origin T (shift(0)), lag_k refers to T-(k-1) (shift(k-1))
        for lag in fs.lags:
            feat[f"lag_{lag}"] = s.shift(lag - 1)

        # Rolling demand & quality features ending at origin T inclusive
        for w in fs.rolling_windows:
            roll = s.rolling(w, min_periods=1)
            feat[f"rolling_mean_{w}"] = roll.mean()
            feat[f"rolling_median_{w}"] = roll.median()
            feat[f"rolling_std_{w}"] = roll.std(ddof=fs.std_ddof)
            feat[f"rolling_min_{w}"] = roll.min()
            feat[f"rolling_max_{w}"] = roll.max()
            feat[f"rolling_sum_{w}"] = roll.sum()
            feat[f"valid_obs_count_{w}"] = s.notna().rolling(w, min_periods=1).sum()
            feat[f"missing_obs_count_{w}"] = s.isna().rolling(w, min_periods=1).sum()
            feat[f"zero_sales_count_{w}"] = g["is_zero_sales"].rolling(w, min_periods=1).sum()
            feat[f"pot_censored_count_{w}"] = g["is_pot_censored"].rolling(w, min_periods=1).sum()
            feat[f"availability_ratio_{w}"] = g["is_available"].rolling(w, min_periods=1).mean()

        # Trend & intermittency
        r7 = feat.get("rolling_sum_7", s.rolling(7, min_periods=1).sum())
        prev_r7 = r7.shift(7)
        feat["wow_change"] = r7 - prev_r7
        feat["recent_vs_prior_7d_ratio"] = np.where(prev_r7 > 0, r7 / prev_r7, np.nan)
        feat["nonzero_freq_28d"] = g["is_nonzero_sales"].rolling(28, min_periods=1).mean()

        # Days since last non-zero sale & last observed stockout
        n = len(g)
        days_since_sale = np.full(n, np.nan)
        days_since_so = np.full(n, np.nan)
        last_sale_idx: int | None = None
        last_so_idx: int | None = None
        sales_vals = s.to_numpy()
        zero_stock_vals = g["is_zero_stock"].to_numpy()
        for i in range(n):
            if np.isfinite(sales_vals[i]) and sales_vals[i] > 0:
                last_sale_idx = i
            if last_sale_idx is not None:
                days_since_sale[i] = float(i - last_sale_idx)
            if np.isfinite(zero_stock_vals[i]) and zero_stock_vals[i] == 1.0:
                last_so_idx = i
            if last_so_idx is not None:
                days_since_so[i] = float(i - last_so_idx)
        feat["days_since_last_sale"] = days_since_sale
        feat["days_since_last_stockout"] = days_since_so

        # Price & competitor unit-price gap (strictly <= origin T)
        feat["shelf_price_lag_1"] = g["shelf_price"]
        feat["shelf_price_lag_7"] = g["shelf_price"].shift(6)
        feat["price_change_7d"] = feat["shelf_price_lag_1"] - feat["shelf_price_lag_7"]
        feat["price_pct_change_7d"] = np.where(
            feat["shelf_price_lag_7"] > 0,
            (feat["shelf_price_lag_1"] - feat["shelf_price_lag_7"]) / feat["shelf_price_lag_7"] * 100.0,
            np.nan,
        )
        feat["comp_unit_price_lag_1"] = g["comp_unit_price"]
        feat["comp_gap_pct_lag_1"] = np.where(
            g["comp_unit_price"] > 0,
            (g["shelf_price"] - g["comp_unit_price"]) / g["comp_unit_price"] * 100.0,
            np.nan,
        )

        # Inventory availability features
        feat["closing_stock_lag_1"] = g["closing_stock"]
        feat["zero_stock_freq_28d"] = g["is_zero_stock"].rolling(28, min_periods=1).mean()
        feat["censoring_freq_28d"] = g["is_pot_censored"].rolling(28, min_periods=1).mean()

        # Calendar features for target_date (known in advance!)
        td = feat["target_date"]
        feat["target_dow"] = td.map(lambda d: d.weekday())
        feat["target_is_weekend"] = td.map(lambda d: 1 if d.weekday() >= 5 else 0)
        feat["target_day_of_month"] = td.map(lambda d: d.day)
        feat["target_month"] = td.map(lambda d: d.month)
        feat["target_iso_week"] = td.map(lambda d: d.isocalendar()[1])
        feat["target_quarter"] = td.map(lambda d: (d.month - 1) // 3 + 1)

        # Warm-up flag
        feat["has_min_history"] = np.arange(1, n + 1) >= fs.min_history_days
        if len(full_cal) != len(observed_dates):
            feat = feat[feat["origin_date"].isin(observed_dates)].reset_index(drop=True)
        out_parts.append(feat)

    return pd.concat(out_parts, ignore_index=True)


def generate_temporal_splits(
    *,
    date_start: date,
    date_end: date,
    mode: Literal["expanding", "sliding"] = "expanding",
    horizon_days: int = 7,
    min_train_days: int = 28,
    step_days: int | None = None,
    holdout_days: int = 0,
    sliding_train_days: int | None = None,
) -> list[TemporalSplitDefinition]:
    """Generate leak-free temporal backtest splits (never random splits).

    Returns a single `INSUFFICIENT_HISTORY` definition when history cannot support
    even one train + horizon validation window.
    """
    if horizon_days < 1 or min_train_days < 1 or holdout_days < 0:
        raise ValueError("invalid split parameters")
    step = step_days or horizon_days
    effective_end = date_end - timedelta(days=holdout_days)
    total_days = (effective_end - date_start).days + 1
    if total_days < min_train_days + horizon_days:
        return [TemporalSplitDefinition(
            split_id=f"{mode}_h{horizon_days}_insufficient",
            mode=mode,
            horizon_days=horizon_days,
            train_start=date_start,
            train_end=effective_end if effective_end >= date_start else date_start,
            origin_date=effective_end if effective_end >= date_start else date_start,
            val_start=effective_end + timedelta(days=1),
            val_end=effective_end + timedelta(days=horizon_days),
            status="INSUFFICIENT_HISTORY",
        )]

    splits: list[TemporalSplitDefinition] = []
    origin = date_start + timedelta(days=min_train_days - 1)
    idx = 1
    while origin + timedelta(days=horizon_days) <= effective_end:
        if mode == "sliding":
            win = sliding_train_days or min_train_days
            tr_start = max(date_start, origin - timedelta(days=win - 1))
        else:
            tr_start = date_start
        splits.append(TemporalSplitDefinition(
            split_id=f"{mode}_h{horizon_days}_f{idx}",
            mode=mode,
            horizon_days=horizon_days,
            train_start=tr_start,
            train_end=origin,
            origin_date=origin,
            val_start=origin + timedelta(days=1),
            val_end=origin + timedelta(days=horizon_days),
            status="OK",
        ))
        idx += 1
        origin += timedelta(days=step)
    return splits


def summarize_temporal_splits(
    splits: Sequence[TemporalSplitDefinition],
    *,
    date_start: date,
    date_end: date,
    min_feature_history_days: int = 28,
    holdout_days: int = 0,
) -> dict[str, object]:
    """Summarize split readiness, warm-up boundary, and holdout protection."""
    ok_splits = [s for s in splits if s.status == "OK"]
    earliest_feature_origin = date_start + timedelta(days=min_feature_history_days - 1)
    holdout_start = (date_end - timedelta(days=holdout_days - 1)) if holdout_days > 0 else None
    return {
        "date_start": date_start.isoformat(),
        "date_end": date_end.isoformat(),
        "total_days": (date_end - date_start).days + 1,
        "min_feature_history_days": min_feature_history_days,
        "earliest_feature_origin": earliest_feature_origin.isoformat(),
        "ok_fold_count": len(ok_splits),
        "first_origin_date": ok_splits[0].origin_date.isoformat() if ok_splits else None,
        "last_val_end": ok_splits[-1].val_end.isoformat() if ok_splits else None,
        "holdout_days": holdout_days,
        "holdout_start": holdout_start.isoformat() if holdout_start else None,
        "holdout_protected": (
            all(s.val_end < holdout_start for s in ok_splits) if (holdout_start and ok_splits) else True
        ),
    }


def evaluate_training_readiness(
    splits: Sequence[TemporalSplitDefinition],
    *,
    date_start: date,
    date_end: date,
    horizon_days: int,
    min_feature_history_days: int = 28,
    holdout_days: int = 0,
    min_train_examples: int = 1,
    min_stat_history_days: int = 14,
    observed_dates: frozenset[date] | None = None,
) -> dict[str, object]:
    """Compute completed supervised training example counts and origin eligibility.

    At forecast origin T, a supervised example (origin=t, target=t+H) is complete iff:
    - t >= date_start + (min_feature_history_days - 1) days (full feature warm-up)
    - t + horizon_days <= T (label completely observed by cutoff T; zero future leakage)
    - If `observed_dates` is provided, both t and t + horizon_days must be present.
    """
    if horizon_days < 1 or min_feature_history_days < 1 or min_train_examples < 0 or holdout_days < 0:
        raise ValueError("invalid training readiness parameters")

    total_days = max(0, (date_end - date_start).days + 1)
    effective_end = date_end - timedelta(days=holdout_days)
    effective_days = max(0, (effective_end - date_start).days + 1)
    theoretical_max = max(0, effective_days - min_feature_history_days - horizon_days + 1)

    earliest_feat_origin = date_start + timedelta(days=min_feature_history_days - 1)
    holdout_start = (date_end - timedelta(days=holdout_days - 1)) if holdout_days > 0 else None

    ok_splits = [s for s in splits if s.status == "OK"]
    train_counts: list[int] = []
    eligible_naive = 0
    eligible_stat = 0
    eligible_supervised = 0
    rejected = 0
    rejection_reasons: dict[str, int] = {}

    for s in ok_splits:
        origin = s.origin_date
        history_days = (origin - date_start).days + 1
        if history_days >= 1:
            eligible_naive += 1
        if history_days >= min_stat_history_days:
            eligible_stat += 1

        max_train_origin = origin - timedelta(days=horizon_days)
        if max_train_origin < earliest_feat_origin:
            cnt = 0
        elif observed_dates is None:
            cnt = (max_train_origin - earliest_feat_origin).days + 1
        else:
            cnt = 0
            cur = earliest_feat_origin
            while cur <= max_train_origin:
                if cur in observed_dates and (cur + timedelta(days=horizon_days)) in observed_dates:
                    cnt += 1
                cur += timedelta(days=1)

        train_counts.append(cnt)
        reasons: list[str] = []
        if holdout_start is not None and s.val_end >= holdout_start:
            reasons.append("HOLDOUT_VIOLATION")
        if s.val_start <= origin:
            reasons.append("VALIDATION_NOT_AFTER_ORIGIN")
        if cnt < min_train_examples:
            reasons.append("INSUFFICIENT_SUPERVISED_EXAMPLES")

        if reasons:
            rejected += 1
            for r in reasons:
                rejection_reasons[r] = rejection_reasons.get(r, 0) + 1
        else:
            eligible_supervised += 1

    return {
        "date_start": date_start.isoformat(),
        "date_end": date_end.isoformat(),
        "total_days": total_days,
        "effective_days": effective_days,
        "horizon_days": horizon_days,
        "min_feature_history_days": min_feature_history_days,
        "min_train_examples": min_train_examples,
        "theoretical_max_train_examples": theoretical_max,
        "candidate_folds": len(ok_splits),
        "eligible_naive_origins": eligible_naive,
        "eligible_stat_origins": eligible_stat,
        "eligible_supervised_folds": eligible_supervised,
        "rejected_origins": rejected,
        "rejection_reasons": rejection_reasons,
        "train_examples_first_fold": train_counts[0] if train_counts else 0,
        "train_examples_last_fold": train_counts[-1] if train_counts else 0,
        "min_train_examples_seen": min(train_counts) if train_counts else 0,
        "max_train_examples_seen": max(train_counts) if train_counts else 0,
        "holdout_days": holdout_days,
        "holdout_start": holdout_start.isoformat() if holdout_start else None,
        "holdout_end": date_end.isoformat() if holdout_days > 0 else None,
        "holdout_protected": (
            all(s.val_end < holdout_start for s in ok_splits) if (holdout_start and ok_splits) else True
        ),
    }
