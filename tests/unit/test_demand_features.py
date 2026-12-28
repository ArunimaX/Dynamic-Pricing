"""Unit tests for temporal feature alignment, adversarial leakage prevention, and splits."""
from datetime import date, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from contracts.demand import DemandObservation, ObservationQuality
from engines.demand_features import (
    APPROVED_FEATURE_GROUPS,
    APPROVED_MODEL_FEATURES,
    FORBIDDEN_TRUTH_COLUMNS,
    IDENTIFIER_COLUMNS,
    PROVENANCE_COLUMNS,
    TARGET_METADATA_COLUMNS,
    build_feature_frame,
    classify_feature_columns,
    evaluate_training_readiness,
    generate_temporal_splits,
    get_feature_group,
    get_model_eligible_features,
    summarize_temporal_splits,
)


def _linear_obs(sku: str = "OIL-001", store_id: str = "ST-N01", n: int = 35, wv: str = "W1") -> list[DemandObservation]:
    start = date(2026, 1, 1)
    return [
        DemandObservation(
            sku=sku,
            store_id=store_id,
            business_date=start + timedelta(days=i),
            observed_sales_units=i + 1,
            closing_stock_units=100,
            shelf_price=Decimal("2.00"),
            competitor_min_unit_price=Decimal("1.80"),
            quality=ObservationQuality.OBSERVED_AVAILABLE,
            world_version=wv,
        )
        for i in range(n)
    ]


def test_exact_manual_alignment_for_days_1_to_35():
    obs = _linear_obs(n=35)
    df = build_feature_frame(obs, horizon_days=1)
    row = df.iloc[-1]
    assert row["origin_date"] == date(2026, 2, 4)
    assert row["target_date"] == date(2026, 2, 5)
    assert row["lag_1"] == 35.0
    assert row["lag_7"] == 29.0
    assert row["lag_14"] == 22.0
    assert row["lag_28"] == 8.0
    assert row["rolling_mean_7"] == pytest.approx(32.0)
    assert row["rolling_sum_7"] == pytest.approx(224.0)
    assert bool(row["has_min_history"]) is True


def test_adversarial_future_leakage_impossible():
    base_obs = _linear_obs(n=40)
    cutoff = date(2026, 2, 4)  # day 35
    f1 = build_feature_frame(base_obs, horizon_days=1, origin_cutoff=cutoff)

    mutated = [
        o.model_copy(update={
            "observed_sales_units": 999999,
            "closing_stock_units": 0,
            "shelf_price": Decimal("99.99"),
            "competitor_min_unit_price": Decimal("0.01"),
            "quality": ObservationQuality.POTENTIALLY_CENSORED,
        }) if o.business_date > cutoff else o
        for o in base_obs
    ]
    f2 = build_feature_frame(mutated, horizon_days=1, origin_cutoff=cutoff)
    pd.testing.assert_frame_equal(f1, f2)


def test_cross_series_isolation():
    obs_a = _linear_obs(sku="OIL-001", store_id="ST-N01", n=10)
    obs_b = [
        o.model_copy(update={"sku": "SNK-004", "observed_sales_units": 500})
        for o in _linear_obs(sku="SNK-004", store_id="ST-N01", n=10)
    ]
    df = build_feature_frame(obs_a + obs_b, horizon_days=1)
    a_last = df[df["sku"] == "OIL-001"].iloc[-1]
    b_last = df[df["sku"] == "SNK-004"].iloc[-1]
    assert a_last["lag_1"] == 10.0
    assert b_last["lag_1"] == 500.0
    assert a_last["rolling_mean_7"] == pytest.approx(7.0)
    assert b_last["rolling_mean_7"] == pytest.approx(500.0)


def test_temporal_splits_expanding_sliding_and_insufficient():
    exp = generate_temporal_splits(
        date_start=date(2026, 1, 1), date_end=date(2026, 2, 25),
        mode="expanding", horizon_days=7, min_train_days=28, holdout_days=7,
    )
    assert all(s.status == "OK" for s in exp)
    assert all(s.train_start == date(2026, 1, 1) for s in exp)
    assert all(s.val_end <= date(2026, 2, 18) for s in exp)  # holdout protected

    sld = generate_temporal_splits(
        date_start=date(2026, 1, 1), date_end=date(2026, 2, 25),
        mode="sliding", horizon_days=7, min_train_days=28, sliding_train_days=14,
    )
    assert sld[-1].train_start > date(2026, 1, 1)

    ins = generate_temporal_splits(
        date_start=date(2026, 1, 1), date_end=date(2026, 1, 20),
        horizon_days=14, min_train_days=28,
    )
    assert len(ins) == 1 and ins[0].status == "INSUFFICIENT_HISTORY"


def test_calendar_gap_never_compresses_lags():
    # Day 1 = 10, Day 2 MISSING, Day 3 = 30
    obs = [
        DemandObservation(
            sku="OIL-001", store_id="ST-N01", business_date=date(2026, 1, 1),
            observed_sales_units=10, closing_stock_units=50, shelf_price=Decimal("2.00"),
            quality=ObservationQuality.OBSERVED_AVAILABLE, world_version="W1",
        ),
        DemandObservation(
            sku="OIL-001", store_id="ST-N01", business_date=date(2026, 1, 3),
            observed_sales_units=30, closing_stock_units=20, shelf_price=Decimal("2.00"),
            quality=ObservationQuality.OBSERVED_AVAILABLE, world_version="W1",
        ),
    ]
    df = build_feature_frame(obs, horizon_days=1)
    assert len(df) == 2
    day3 = df[df["origin_date"] == date(2026, 1, 3)].iloc[0]
    assert day3["lag_1"] == 30.0
    assert pd.isna(day3["lag_2"])  # Day 2 is missing -> MUST be NaN, NOT Day 1!
    assert day3["lag_3"] == 10.0  # Day 1 is 2 calendar days before Day 3
    assert day3["missing_obs_count_3"] == 1.0
    assert day3["valid_obs_count_3"] == 2.0


def test_full_with_cutoff_equals_physically_truncated_across_horizons():
    obs = _linear_obs(n=45)
    for cutoff in (date(2026, 1, 20), date(2026, 2, 4)):
        truncated = [o for o in obs if o.business_date <= cutoff]
        for h in (1, 7, 14):
            f_cut = build_feature_frame(obs, horizon_days=h, origin_cutoff=cutoff)
            f_trunc = build_feature_frame(truncated, horizon_days=h)
            pd.testing.assert_frame_equal(f_cut, f_trunc)


def test_column_classification_and_model_eligible_allowlist():
    df = build_feature_frame(_linear_obs(n=35), horizon_days=1)
    roles = classify_feature_columns(list(df.columns))
    assert set(roles["identifier"]) == IDENTIFIER_COLUMNS
    assert set(roles["target_metadata"]) == TARGET_METADATA_COLUMNS
    assert set(roles["provenance"]) == PROVENANCE_COLUMNS
    assert roles["forbidden_truth"] == []
    eligible = set(get_model_eligible_features(list(df.columns)))
    assert eligible.isdisjoint(IDENTIFIER_COLUMNS)
    assert eligible.isdisjoint(TARGET_METADATA_COLUMNS)
    assert eligible.isdisjoint(PROVENANCE_COLUMNS)
    assert eligible.isdisjoint(FORBIDDEN_TRUTH_COLUMNS)
    assert len(eligible) == len(df.columns) - len(IDENTIFIER_COLUMNS) - len(TARGET_METADATA_COLUMNS) - len(PROVENANCE_COLUMNS)


def test_duplicate_origin_date_rejected_and_empty_series_safe():
    obs = _linear_obs(n=3)
    with pytest.raises(ValueError, match="duplicate origin_date"):
        build_feature_frame(obs + [obs[0]])
    assert build_feature_frame([]).empty
    assert build_feature_frame(obs, origin_cutoff=date(2025, 1, 1)).empty


def test_summarize_temporal_splits_reports_warmup_and_holdout():
    splits = generate_temporal_splits(
        date_start=date(2025, 1, 1), date_end=date(2026, 12, 31),
        mode="expanding", horizon_days=7, min_train_days=28, holdout_days=28,
    )
    summary = summarize_temporal_splits(
        splits, date_start=date(2025, 1, 1), date_end=date(2026, 12, 31),
        min_feature_history_days=28, holdout_days=28,
    )
    assert summary["ok_fold_count"] == 96
    assert summary["holdout_protected"] is True
    assert summary["earliest_feature_origin"] == "2025-01-28"
    assert summary["holdout_start"] == "2026-12-04"


def test_edge_series_all_zero_and_constant():
    d0 = date(2026, 1, 1)
    zeros = [
        DemandObservation(
            sku="Z-1", store_id="S1", business_date=d0 + timedelta(days=i),
            observed_sales_units=0, closing_stock_units=10,
            quality=ObservationQuality.ZERO_SALES_AVAILABLE, world_version="W1",
        )
        for i in range(10)
    ]
    df = build_feature_frame(zeros, horizon_days=1)
    assert len(df) == 10
    assert df.iloc[-1]["rolling_sum_7"] == 0.0
    assert pd.isna(df.iloc[-1]["days_since_last_sale"])
    assert pd.isna(df.iloc[-1]["recent_vs_prior_7d_ratio"])


def test_fail_closed_predictor_registry_quarantines_unknown_columns():
    df = build_feature_frame(_linear_obs(n=35), horizon_days=1)
    probe_cols = [
        "future_sales_units",
        "tomorrow_price",
        "future_closing_stock",
        "hidden_latent_demand",
        "simulated_true_demand",
        "actual_future_revenue",
        "target_leakage_probe",
        "unknown_numerical_column",
        "unknown_categorical_column",
    ]
    all_cols = list(df.columns) + probe_cols
    roles = classify_feature_columns(all_cols)
    assert roles["unknown_quarantined"] == probe_cols
    assert len(roles["model_eligible"]) == 71
    assert set(roles["model_eligible"]) == APPROVED_MODEL_FEATURES
    assert set(probe_cols).isdisjoint(get_model_eligible_features(all_cols))
    with pytest.raises(ValueError, match="unapproved columns detected"):
        get_model_eligible_features(all_cols, strict=True)

    # Group filtering works for latent-demand-safe profiles
    safe = get_model_eligible_features(list(df.columns), include_groups=("demand_history", "calendar"))
    assert all(get_feature_group(c) in ("demand_history", "calendar") for c in safe)
    assert "closing_stock_lag_1" not in safe
    assert "comp_unit_price_lag_1" not in safe


def test_evaluate_training_readiness_bounds_and_missing_dates():
    # D=56, W=28: theoretical max at dataset end is 56 - 28 - H + 1
    expected_upper = {1: 28, 7: 22, 14: 15, 28: 1}
    d_start, d_end = date(2026, 10, 5), date(2026, 11, 29)
    for h, exp_max in expected_upper.items():
        splits = generate_temporal_splits(
            date_start=d_start, date_end=d_end, mode="expanding", horizon_days=h, min_train_days=28,
        )
        r = evaluate_training_readiness(
            splits, date_start=d_start, date_end=d_end, horizon_days=h,
            min_feature_history_days=28, min_train_examples=1,
        )
        assert r["theoretical_max_train_examples"] == exp_max
        assert r["holdout_protected"] is True
        # First fold at origin=2026-11-01 (day 28) has 0 completed labels because earliest target is day 28+H > day 28!
        assert r["train_examples_first_fold"] == 0
        assert r["rejection_reasons"].get("INSUFFICIENT_SUPERVISED_EXAMPLES", 0) >= 1

    # Missing calendar date reduces completed training examples
    all_dates = {d_start + timedelta(days=i) for i in range(56)}
    missing_one = frozenset(all_dates - {date(2026, 11, 5)})
    sp_1d = generate_temporal_splits(
        date_start=d_start, date_end=d_end, mode="expanding", horizon_days=1, min_train_days=28,
    )
    r_full = evaluate_training_readiness(
        sp_1d, date_start=d_start, date_end=d_end, horizon_days=1,
        min_feature_history_days=28, observed_dates=frozenset(all_dates),
    )
    r_gap = evaluate_training_readiness(
        sp_1d, date_start=d_start, date_end=d_end, horizon_days=1,
        min_feature_history_days=28, observed_dates=missing_one,
    )
    assert r_gap["max_train_examples_seen"] < r_full["max_train_examples_seen"]

    # Horizon longer than available history -> 0 eligible folds
    sp_short = generate_temporal_splits(
        date_start=date(2026, 1, 1), date_end=date(2026, 1, 20), horizon_days=30, min_train_days=28,
    )
    r_short = evaluate_training_readiness(
        sp_short, date_start=date(2026, 1, 1), date_end=date(2026, 1, 20),
        horizon_days=30, min_feature_history_days=28,
    )
    assert r_short["candidate_folds"] == 0
    assert r_short["eligible_supervised_folds"] == 0
    assert r_short["theoretical_max_train_examples"] == 0
