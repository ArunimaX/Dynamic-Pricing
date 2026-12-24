"""Pure probabilistic uncertainty calibration & cumulative path bootstrap (Phase 2C-4).

Uses genuinely out-of-sample rolling-origin residuals (actual - point_forecast).
Never fabricates arbitrary fixed-percentage bands. Preserves quantile monotonicity
and non-negativity, and generates coherent cumulative demand distributions via
seeded moving-block residual bootstrap.
"""
from decimal import Decimal, ROUND_HALF_UP

import numpy as np

from contracts.forecasting import CalibrationScope, QuantileEstimate

UNCERTAINTY_VERSION = "forecast-uncertainty@1.0.0"
_QUANTILE_LEVELS = (0.10, 0.25, 0.50, 0.75, 0.90, 0.95)


def _d(val: float) -> Decimal:
    return Decimal(str(round(max(0.0, float(val)), 4))).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def enforce_quantile_monotonicity(values: list[float] | tuple[float, ...]) -> tuple[list[float], bool]:
    """Clamp non-negative and sort cumulatively to guarantee p10<=p25<=p50<=p75<=p90<=p95."""
    clipped = [max(0.0, float(v)) for v in values]
    repaired = False
    out = [clipped[0]]
    for i in range(1, len(clipped)):
        if clipped[i] < out[-1]:
            out.append(out[-1])
            repaired = True
        else:
            out.append(clipped[i])
    return out, repaired


def estimate_step_quantiles(
    point_forecast: float,
    residuals: np.ndarray,
    *,
    min_residuals: int = 14,
    scope: CalibrationScope = CalibrationScope.SERIES,
    fallback_residuals: np.ndarray | None = None,
    fallback_scope: CalibrationScope = CalibrationScope.GLOBAL_FALLBACK,
) -> tuple[QuantileEstimate | None, str | None]:
    """Estimate P10..P95 from out-of-sample residuals (`actual - forecast`).

    Returns `(QuantileEstimate, None)` or `(None, 'INSUFFICIENT_CALIBRATION_DATA')`.
    """
    res = np.asarray(residuals, dtype=np.float64)
    res = res[np.isfinite(res)]
    active_scope = scope
    warnings: list[str] = []

    if res.size < min_residuals:
        if fallback_residuals is not None:
            fb = np.asarray(fallback_residuals, dtype=np.float64)
            fb = fb[np.isfinite(fb)]
            if fb.size >= min_residuals:
                res = fb
                active_scope = fallback_scope
                warnings.append(f"USED_{fallback_scope.value}_RESIDUALS")
            else:
                return None, "INSUFFICIENT_CALIBRATION_DATA"
        else:
            return None, "INSUFFICIENT_CALIBRATION_DATA"

    if res.size < 30:
        warnings.append("SMALL_CALIBRATION_SAMPLE")

    raw_q = [float(point_forecast) + float(np.quantile(res, q)) for q in _QUANTILE_LEVELS]
    mono, repaired = enforce_quantile_monotonicity(raw_q)
    if repaired:
        warnings.append("QUANTILE_MONOTONICITY_REPAIRED")

    return QuantileEstimate(
        p10=_d(mono[0]),
        p25=_d(mono[1]),
        p50=_d(mono[2]),
        p75=_d(mono[3]),
        p90=_d(mono[4]),
        p95=_d(mono[5]),
        calibration_scope=active_scope,
        calibration_samples=int(res.size),
        monotonicity_repaired=repaired,
        warnings=tuple(warnings),
    ), None


def generate_residual_demand_paths(
    point_forecasts: np.ndarray,
    residual_series: np.ndarray,
    *,
    n_samples: int = 500,
    block_length: int = 7,
    seed: int = 42,
    min_residuals: int = 14,
) -> tuple[np.ndarray | None, str | None]:
    """Shared moving-block residual bootstrap path generator (Phase 2D-0 unification).

    Preserves temporal/cross-horizon error dependence. Used consistently across
    lead-time demand, inventory risk, safety stock, and replenishment simulation.
    """
    pf = np.asarray(point_forecasts, dtype=np.float64)
    if pf.size == 0 or not np.all(np.isfinite(pf)):
        return None, "INVALID_FORECAST_PATH"
    res = np.asarray(residual_series, dtype=np.float64)
    res = res[np.isfinite(res)]
    if res.size < min_residuals:
        return None, "INSUFFICIENT_CALIBRATION_DATA"

    rng = np.random.default_rng(seed)
    horizon = pf.size
    eff_block = max(1, min(block_length, res.size))
    n_starts = max(1, res.size - eff_block + 1)
    n_blocks = int(np.ceil(horizon / eff_block))

    paths = np.empty((n_samples, horizon), dtype=np.float64)
    for s in range(n_samples):
        drawn: list[float] = []
        for _ in range(n_blocks):
            start = int(rng.integers(0, n_starts))
            drawn.extend(res[start : start + eff_block].tolist())
        err_vec = np.asarray(drawn[:horizon], dtype=np.float64)
        paths[s, :] = np.maximum(0.0, pf + err_vec)
    return paths, None


def simulate_cumulative_demand_paths(
    point_forecasts: np.ndarray,
    residual_series: np.ndarray,
    *,
    n_samples: int = 500,
    block_length: int = 7,
    seed: int = 42,
    min_residuals: int = 14,
    scope: CalibrationScope = CalibrationScope.SERIES,
) -> tuple[np.ndarray | None, QuantileEstimate | None, str | None]:
    """Generate coherent cumulative demand paths via moving-block residual bootstrap.

    Never computes cumulative P90 by summing daily P90s.
    Returns `(cumulative_totals, QuantileEstimate, error_code)`.
    """
    paths, err = generate_residual_demand_paths(
        point_forecasts, residual_series,
        n_samples=n_samples, block_length=block_length, seed=seed, min_residuals=min_residuals,
    )
    if err is not None or paths is None:
        return None, None, err
    res_count = int(np.sum(np.isfinite(np.asarray(residual_series, dtype=np.float64))))
    totals = np.sum(paths, axis=1)
    raw_q = [float(np.quantile(totals, q)) for q in _QUANTILE_LEVELS]
    mono, repaired = enforce_quantile_monotonicity(raw_q)
    warnings = ("SMALL_CALIBRATION_SAMPLE",) if res_count < 30 else ()
    qe = QuantileEstimate(
        p10=_d(mono[0]),
        p25=_d(mono[1]),
        p50=_d(mono[2]),
        p75=_d(mono[3]),
        p90=_d(mono[4]),
        p95=_d(mono[5]),
        calibration_scope=scope,
        calibration_samples=res_count,
        monotonicity_repaired=repaired,
        warnings=warnings,
    )
    return totals, qe, None
