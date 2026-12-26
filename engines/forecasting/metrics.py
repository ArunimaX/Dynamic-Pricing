"""Pure forecasting error metrics & deterministic model selection (Phase 2C-7)."""
import math
from typing import Any

import numpy as np

from contracts.forecasting import ForecastMetricSummary

METRICS_VERSION = "forecast-metrics@1.0.0"


def pinball_loss(actual: np.ndarray, q_pred: np.ndarray, q: float) -> float | None:
    if not (0.0 < q < 1.0):
        raise ValueError("quantile level q must satisfy 0 < q < 1")
    a = np.asarray(actual, dtype=np.float64)
    p = np.asarray(q_pred, dtype=np.float64)
    mask = np.isfinite(a) & np.isfinite(p)
    if not np.any(mask):
        return None
    diff = a[mask] - p[mask]
    loss = np.maximum(q * diff, (q - 1.0) * diff)
    return float(np.mean(loss))


def compute_metrics(
    *,
    model_id: str,
    horizon_days: int,
    actual: np.ndarray,
    forecast: np.ndarray,
    train_seasonal_naive_mae: float | None = None,
    p10: np.ndarray | None = None,
    p50: np.ndarray | None = None,
    p90: np.ndarray | None = None,
    total_expected: int | None = None,
) -> ForecastMetricSummary:
    """Compute exact error, bias, scaling, and probabilistic metrics.

    Returns explicitly undefined (None) metrics with reason codes when denominators are zero.
    Never uses MAPE for zero-demand series. Positive bias = overforecasting.
    """
    a = np.asarray(actual, dtype=np.float64)
    f = np.asarray(forecast, dtype=np.float64)
    if a.shape != f.shape:
        raise ValueError("actual and forecast shapes must match")
    mask = np.isfinite(a) & np.isfinite(f)
    n_obs = int(np.sum(mask))
    denom_total = total_expected if total_expected is not None else a.size
    avail = float(n_obs / denom_total) if denom_total > 0 else 0.0

    reasons: list[str] = []
    if n_obs == 0:
        return ForecastMetricSummary(
            model_id=model_id,
            horizon_days=horizon_days,
            n_obs=0,
            availability_rate=avail,
            undefined_reasons=("NO_VALID_OBSERVATIONS",),
        )

    av = a[mask]
    fv = f[mask]
    err = fv - av          # positive = overforecast
    abs_err = np.abs(err)

    mae = float(np.mean(abs_err))
    rmse = float(math.sqrt(float(np.mean(err ** 2))))
    medae = float(np.median(abs_err))
    signed_sum = float(np.sum(err))

    abs_actual_sum = float(np.sum(np.abs(av)))
    if abs_actual_sum > 0.0:
        wape: float | None = float(np.sum(abs_err) / abs_actual_sum)
    else:
        wape = None
        reasons.append("WAPE_ZERO_DENOMINATOR")

    actual_sum = float(np.sum(av))
    if actual_sum != 0.0:
        bias: float | None = float(signed_sum / actual_sum)
    else:
        bias = None
        reasons.append("BIAS_ZERO_DENOMINATOR")

    if train_seasonal_naive_mae is not None and math.isfinite(train_seasonal_naive_mae) and train_seasonal_naive_mae > 0.0:
        mase: float | None = float(mae / train_seasonal_naive_mae)
    else:
        mase = None
        reasons.append("MASE_UNDEFINED_DENOMINATOR")

    pb50 = pinball_loss(av, np.asarray(p50, dtype=np.float64)[mask], 0.50) if p50 is not None else None
    pb90 = pinball_loss(av, np.asarray(p90, dtype=np.float64)[mask], 0.90) if p90 is not None else None

    cov: float | None = None
    width: float | None = None
    if p10 is not None and p90 is not None:
        lo = np.asarray(p10, dtype=np.float64)[mask]
        hi = np.asarray(p90, dtype=np.float64)[mask]
        qmask = np.isfinite(lo) & np.isfinite(hi)
        if np.any(qmask):
            cov = float(np.mean((av[qmask] >= lo[qmask]) & (av[qmask] <= hi[qmask])))
            width = float(np.mean(hi[qmask] - lo[qmask]))

    return ForecastMetricSummary(
        model_id=model_id,
        horizon_days=horizon_days,
        n_obs=n_obs,
        mae=mae,
        rmse=rmse,
        wape=wape,
        mase=mase,
        bias=bias,
        signed_error_sum=signed_sum,
        medae=medae,
        pinball_p50=pb50,
        pinball_p90=pb90,
        coverage_p10_p90=cov,
        avg_width_p10_p90=width,
        availability_rate=avail,
        undefined_reasons=tuple(reasons),
    )


MODEL_COMPLEXITY_RANK: dict[str, int] = {
    "naive": 1,
    "historical_mean": 1,
    "seasonal_naive": 2,
    "last_week_mean": 2,
    "ma_3": 2,
    "ma_7": 2,
    "ma_14": 2,
    "ma_28": 2,
    "wma": 3,
    "ses": 4,
    "croston": 4,
    "sba": 4,
    "tsb": 4,
    "holt": 5,
    "holt_winters_add": 6,
    "ridge_direct": 7,
    "ridge_avail_only": 7,
    "ridge_A_demand_calendar": 7,
    "ridge_stockout_hist": 8,
    "ridge_B_demand_calendar_price": 8,
    "ridge_C_full_availability": 9,
}


def select_champion_model(
    candidates: list[ForecastMetricSummary],
    *,
    tie_rel_tol: float = 0.01,
    min_availability_rate: float = 0.90,
) -> tuple[str | None, str]:
    """Deterministically select champion model on pre-holdout WAPE (retains simpler baseline on ties).

    Never forces ML to win. Returns `(selected_model_id, rationale)`.
    """
    if not math.isfinite(tie_rel_tol) or tie_rel_tol < 0.0:
        raise ValueError("tie_rel_tol must be finite and >= 0")
    eligible = [
        c for c in candidates
        if c.n_obs > 0 and c.wape is not None and math.isfinite(c.wape) and c.wape >= 0.0
        and c.availability_rate >= min_availability_rate
    ]
    if not eligible:
        return None, "NO_ELIGIBLE_MODEL_WITH_VALID_WAPE_AND_AVAILABILITY"

    best_wape = min(c.wape for c in eligible if c.wape is not None)
    threshold = 0.0 if best_wape == 0.0 else best_wape * (1.0 + tie_rel_tol)
    within_tie = [c for c in eligible if c.wape is not None and c.wape <= threshold + 1e-12]

    # Prefer lowest complexity, then lowest WAPE, then lowest |bias|, then alphabetical ID
    chosen = sorted(
        within_tie,
        key=lambda c: (
            MODEL_COMPLEXITY_RANK.get(c.model_id, 50),
            c.wape if c.wape is not None else math.inf,
            abs(c.bias) if (c.bias is not None and math.isfinite(c.bias)) else math.inf,
            c.model_id,
        ),
    )[0]
    mae_str = f"{chosen.mae:.4f}" if (chosen.mae is not None and math.isfinite(chosen.mae)) else "N/A"
    bias_str = f"{chosen.bias:.6f}" if (chosen.bias is not None and math.isfinite(chosen.bias)) else "N/A"
    rationale = (
        f"Selected {chosen.model_id} (wape={chosen.wape:.5f}, mae={mae_str}, "
        f"bias={bias_str}) "
        f"within {tie_rel_tol*100:.1f}% relative WAPE of best ({best_wape:.5f}); simpler complexity favored."
    )
    return chosen.model_id, rationale


def detect_monitoring_alerts(
    *,
    baseline_mae: float,
    recent_mae: float,
    recent_bias: float | None = None,
    recent_missing_rate: float = 0.0,
    recent_coverage_p10_p90: float | None = None,
    mae_degradation_ratio: float = 1.25,
    abs_bias_limit: float = 0.20,
    missing_rate_limit: float = 0.10,
    min_coverage_limit: float = 0.65,
) -> dict[str, Any]:
    """Offline monitoring diagnostics using provisional synthetic thresholds (no auto-retraining!)."""
    alerts: list[str] = []
    if baseline_mae > 0 and recent_mae > baseline_mae * mae_degradation_ratio:
        alerts.append("FORECAST_ERROR_DEGRADATION")
    if recent_bias is not None and abs(recent_bias) > abs_bias_limit:
        alerts.append("FORECAST_BIAS_DRIFT")
    if recent_missing_rate > missing_rate_limit:
        alerts.append("INPUT_MISSINGNESS_SPIKE")
    if recent_coverage_p10_p90 is not None and recent_coverage_p10_p90 < min_coverage_limit:
        alerts.append("INTERVAL_CALIBRATION_DEGRADATION")
    return {
        "healthy": len(alerts) == 0,
        "alerts": alerts,
        "provisional_thresholds": True,
        "metrics": {
            "baseline_mae": baseline_mae,
            "recent_mae": recent_mae,
            "recent_bias": recent_bias,
            "recent_missing_rate": recent_missing_rate,
            "recent_coverage_p10_p90": recent_coverage_p10_p90,
        },
    }
