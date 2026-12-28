"""Comprehensive unit tests for Phase 2C-2, 2C-3, 2C-4 & 2C-7 (Cases A-E, K, L & leakage)."""
from datetime import date, timedelta
from decimal import Decimal
import math

import numpy as np
import pandas as pd
import pytest

from contracts.demand import DemandObservation, ObservationQuality
from contracts.forecasting import CalibrationScope
from engines.demand_features import build_feature_frame
from engines.forecasting.baselines import (
    forecast_historical_mean,
    forecast_holt,
    forecast_holt_winters_additive,
    forecast_moving_average,
    forecast_naive,
    forecast_seasonal_naive,
    forecast_ses,
    forecast_weighted_moving_average,
    select_ses_alpha,
    ses_update,
)
from engines.forecasting.intermittent import forecast_croston, forecast_sba, forecast_tsb
from engines.forecasting.metrics import compute_metrics, detect_monitoring_alerts, pinball_loss, select_champion_model
from engines.forecasting.regression import RidgeModelArtifact, fit_ridge, predict_ridge
from engines.forecasting.uncertainty import (
    enforce_quantile_monotonicity,
    estimate_step_quantiles,
    simulate_cumulative_demand_paths,
)


def test_case_a_constant_series():
    h = np.array([10, 10, 10, 10, 10, 10, 10], dtype=float)
    assert np.allclose(forecast_naive(h, 5).forecasts, 10.0)
    assert np.allclose(forecast_historical_mean(h, 5).forecasts, 10.0)
    assert np.allclose(forecast_moving_average(h, 5, window=7).forecasts, 10.0)
    assert np.allclose(forecast_seasonal_naive(h, 5, season_length=7).forecasts, 10.0)
    assert np.allclose(forecast_weighted_moving_average(h, 5).forecasts, 10.0)


def test_case_b_moving_average_3_days():
    h = np.array([10, 20, 30], dtype=float)
    out = forecast_moving_average(h, 3, window=3)
    assert out.eligible is True
    assert np.allclose(out.forecasts, 20.0)
    assert forecast_moving_average(h, 3, window=7).eligible is False


def test_case_c_weekly_seasonal_naive_horizons():
    pattern = np.array([10, 20, 30, 40, 50, 60, 70], dtype=float)
    hist = np.tile(pattern, 3)
    out28 = forecast_seasonal_naive(hist, 28, season_length=7)
    assert out28.eligible is True
    assert np.allclose(out28.forecasts[:1], [10.0])
    assert np.allclose(out28.forecasts[:7], pattern)
    assert np.allclose(out28.forecasts[:14], np.tile(pattern, 2))
    assert np.allclose(out28.forecasts[:28], np.tile(pattern, 4))

    # Missing seasonal slot backfilled from earlier week
    gapped = hist.copy()
    gapped[-7] = np.nan
    out_gap = forecast_seasonal_naive(gapped, 7, season_length=7)
    assert out_gap.eligible is True
    assert out_gap.forecasts[0] == 10.0
    assert "MISSING_SEASONAL_SLOT_BACKFILLED" in out_gap.reason_codes


def test_case_d_exponential_smoothing_and_holt():
    assert ses_update(10.0, 20.0, 0.5) == pytest.approx(15.0)
    out = forecast_ses(np.array([10.0, 20.0]), 3, alpha=0.5, initial_level=10.0)
    assert np.allclose(out.forecasts, 15.0)
    with pytest.raises(ValueError):
        ses_update(10.0, 20.0, 0.0)
    alpha = select_ses_alpha(np.array([10, 12, 11, 13, 12, 14, 13], dtype=float))
    assert 0.0 < alpha <= 1.0

    # Holt linear trend
    lin = np.array([10.0, 12.0, 14.0, 16.0, 18.0, 20.0])
    h_out = forecast_holt(lin, 3, alpha=0.8, beta=0.5, damping_phi=1.0)
    assert h_out.eligible is True and h_out.forecasts[0] > 20.0

    # Additive Holt-Winters requires >= 2 seasons
    assert forecast_holt_winters_additive(np.ones(10), 7).eligible is False
    hw = forecast_holt_winters_additive(np.tile(np.array([10, 20, 30, 40, 50, 60, 70], dtype=float), 4), 7)
    assert hw.eligible is True and hw.forecasts.shape == (7,) and np.all(hw.forecasts >= 0.0)


def test_case_e_exact_forecast_error_metrics():
    actual = np.array([10.0, 20.0, 30.0])
    fc = np.array([12.0, 18.0, 33.0])
    m = compute_metrics(model_id="test", horizon_days=1, actual=actual, forecast=fc, train_seasonal_naive_mae=2.0)
    assert m.n_obs == 3
    assert m.mae == pytest.approx(7.0 / 3.0)
    assert m.rmse == pytest.approx(math.sqrt(17.0 / 3.0))
    assert m.wape == pytest.approx(7.0 / 60.0)
    assert m.signed_error_sum == pytest.approx(3.0)
    assert m.bias == pytest.approx(3.0 / 60.0)
    assert m.mase == pytest.approx((7.0 / 3.0) / 2.0)
    assert pinball_loss(actual, fc, 0.5) == pytest.approx(0.5 * (7.0 / 3.0))

    # Zero denominator returns None explicitly, never 0.0!
    mz = compute_metrics(model_id="z", horizon_days=1, actual=np.zeros(3), forecast=np.ones(3))
    assert mz.wape is None and mz.bias is None and mz.mase is None
    assert "WAPE_ZERO_DENOMINATOR" in mz.undefined_reasons


def test_case_k_intermittent_croston_sba_tsb():
    # Demand of 10 every 4 days -> size z=10, interval p=4 -> Croston=2.5, SBA=(1-0.15/2)*2.5
    seq = np.array([10, 0, 0, 0, 10, 0, 0, 0, 10], dtype=float)
    cr = forecast_croston(seq, 4, alpha=0.15)
    sba = forecast_sba(seq, 4, alpha=0.15)
    assert cr.forecasts[0] == pytest.approx(2.5)
    assert sba.forecasts[0] == pytest.approx((1.0 - 0.15 / 2.0) * 2.5)

    # TSB probability decays during prolonged zero periods
    short_zero = np.array([10, 0, 0], dtype=float)
    long_zero = np.array([10, 0, 0, 0, 0, 0, 0, 0, 0], dtype=float)
    assert forecast_tsb(long_zero, 1, alpha_d=0.15, alpha_p=0.15).forecasts[0] < forecast_tsb(short_zero, 1, alpha_d=0.15, alpha_p=0.15).forecasts[0]
    assert "ALL_ZERO_HISTORY" in forecast_croston(np.zeros(5), 2).reason_codes
    assert forecast_tsb(np.array([np.nan, np.nan]), 2).eligible is False


def test_case_l_quantiles_and_cumulative_uncertainty():
    mono, repaired = enforce_quantile_monotonicity([5.0, 4.0, 6.0, 6.0, 10.0, 9.0])
    assert repaired is True and mono == [5.0, 5.0, 6.0, 6.0, 10.0, 10.0]

    # Insufficient residuals -> explicit INSUFFICIENT_CALIBRATION_DATA
    q_none, err = estimate_step_quantiles(10.0, np.array([1.0, -1.0]), min_residuals=14)
    assert q_none is None and err == "INSUFFICIENT_CALIBRATION_DATA"

    # Sufficient residuals -> valid monotonic quantiles
    res = np.linspace(-5.0, 5.0, 35)
    q_ok, err2 = estimate_step_quantiles(20.0, res, min_residuals=14)
    assert err2 is None and q_ok is not None and q_ok.calibration_scope == CalibrationScope.SERIES
    assert q_ok.p10 <= q_ok.p25 <= q_ok.p50 <= q_ok.p75 <= q_ok.p90 <= q_ok.p95

    # Correlated cumulative residual paths
    pf = np.full(7, 10.0)
    totals, cum_q, cum_err = simulate_cumulative_demand_paths(pf, res, n_samples=300, block_length=7, seed=42)
    assert cum_err is None and totals is not None and cum_q is not None and totals.shape == (300,)
    # Reproducible with same seed
    totals2, _, _ = simulate_cumulative_demand_paths(pf, res, n_samples=300, block_length=7, seed=42)
    assert np.array_equal(totals, totals2)


def test_ridge_ml_strict_features_serialization_and_no_leakage():
    d0 = date(2026, 1, 1)
    obs = [
        DemandObservation(
            sku="OIL-001", store_id="ST-N01", business_date=d0 + timedelta(days=i),
            observed_sales_units=10 + (i % 7), closing_stock_units=100,
            shelf_price=Decimal("2.00"), competitor_min_unit_price=Decimal("1.90"),
            quality=ObservationQuality.OBSERVED_AVAILABLE, world_version="W1",
        )
        for i in range(60)
    ]
    feat = build_feature_frame(obs, horizon_days=1)
    y = np.array([10 + ((i + 1) % 7) for i in range(60)], dtype=float)
    model = fit_ridge(feat.iloc[:45], y[:45], profile_name="A_demand_calendar", alpha=1.0, strict_columns=True)
    preds, raw = predict_ridge(model, feat.iloc[45:])
    assert preds.shape == (15,) and np.all(preds >= 0.0) and np.all(np.isfinite(raw))

    # Safe dict round-trip serialization (no pickle)
    restored = RidgeModelArtifact.from_dict(model.to_dict())
    preds2, _ = predict_ridge(restored, feat.iloc[45:])
    assert np.allclose(preds, preds2)

    # Injecting unknown column fails closed when strict_columns=True
    bad_df = feat.iloc[:45].copy()
    bad_df["hidden_latent_demand"] = 999.0
    with pytest.raises(ValueError, match="unapproved columns"):
        fit_ridge(bad_df, y[:45], profile_name="A_demand_calendar", strict_columns=True)


def test_model_selection_prefers_simpler_on_tie_and_monitoring():
    s_naive = compute_metrics(model_id="seasonal_naive", horizon_days=7, actual=np.array([10, 20, 30]), forecast=np.array([10.41, 20.41, 30.41]))
    s_ridge = compute_metrics(model_id="ridge_A_demand_calendar", horizon_days=7, actual=np.array([10, 20, 30]), forecast=np.array([10.40, 20.40, 30.40]))
    chosen, rationale = select_champion_model([s_ridge, s_naive], tie_rel_tol=0.05)
    assert chosen == "seasonal_naive"  # simpler baseline retained within 5% relative WAPE!
    assert "simpler complexity favored" in rationale

    alert = detect_monitoring_alerts(
        baseline_mae=2.0, recent_mae=4.0, recent_bias=0.35, recent_missing_rate=0.2, recent_coverage_p10_p90=0.4,
    )
    assert alert["healthy"] is False
    assert set(alert["alerts"]) == {
        "FORECAST_ERROR_DEGRADATION", "FORECAST_BIAS_DRIFT",
        "INPUT_MISSINGNESS_SPIKE", "INTERVAL_CALIBRATION_DEGRADATION",
    }


def test_r03_selection_tolerance_boundaries_and_zero_wape():
    # Exact 100 vs 101 at 1% tolerance -> simpler baseline wins!
    m_simple = compute_metrics(model_id="naive", horizon_days=1, actual=np.array([100.0]), forecast=np.array([101.01]))
    m_complex = compute_metrics(model_id="ridge_A_demand_calendar", horizon_days=1, actual=np.array([100.0]), forecast=np.array([101.00]))
    # Relative WAPE diff = (0.0101 - 0.0100) / 0.0100 = 1.0% -> tie!
    chosen, _ = select_champion_model([m_complex, m_simple], tie_rel_tol=0.01)
    assert chosen == "naive"

    # Zero WAPE vs non-zero WAPE -> only exact zero wins!
    m_zero = compute_metrics(model_id="ridge_A_demand_calendar", horizon_days=1, actual=np.array([10.0]), forecast=np.array([10.0]))
    m_nonzero = compute_metrics(model_id="naive", horizon_days=1, actual=np.array([10.0]), forecast=np.array([10.01]))
    assert select_champion_model([m_nonzero, m_zero], tie_rel_tol=0.05)[0] == "ridge_A_demand_calendar"

    # Negative tolerance rejected
    with pytest.raises(ValueError, match="tie_rel_tol"):
        select_champion_model([m_zero], tie_rel_tol=-0.01)

    # No eligible model
    assert select_champion_model([], tie_rel_tol=0.01)[0] is None


def test_r02_and_r07_edge_cases():
    # Naive empty / missing last observation
    assert forecast_naive(np.array([]), 2).eligible is False
    out_stale = forecast_naive(np.array([10.0, np.nan]), 2)
    assert out_stale.eligible is True and "LAST_OBS_MISSING_USED_LATEST_VALID" in out_stale.reason_codes

    # Negative forecast clipped & flagged (Holt downward trend)
    down = np.array([20.0, 15.0, 10.0, 5.0, 1.0])
    hd = forecast_holt(down, 5, alpha=0.9, beta=0.9, damping_phi=1.0)
    assert hd.clipped is True and "NEGATIVE_FORECAST_CLIPPED" in hd.reason_codes and np.all(hd.forecasts >= 0.0)

    # Fallback residual calibration path
    q_fb, err_fb = estimate_step_quantiles(
        10.0, np.array([1.0]), min_residuals=14,
        fallback_residuals=np.linspace(-2.0, 2.0, 20),
        fallback_scope=CalibrationScope.GLOBAL_FALLBACK,
    )
    assert err_fb is None and q_fb is not None and q_fb.calibration_scope == CalibrationScope.GLOBAL_FALLBACK
    assert "USED_GLOBAL_FALLBACK_RESIDUALS" in q_fb.warnings

    # Cumulative uncertainty insufficient calibration
    _, _, cerr = simulate_cumulative_demand_paths(np.full(3, 10.0), np.array([1.0, 2.0]), min_residuals=14)
    assert cerr == "INSUFFICIENT_CALIBRATION_DATA"
