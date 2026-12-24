"""Pure intermittent demand forecasting methods (Croston, SBA, TSB) — Phase 2C-2.

Distinguishes observed zero demand from missing calendar days (np.nan).
"""
import math

import numpy as np

from engines.forecasting.baselines import RawForecastOutput, _finalize, _insufficient

INTERMITTENT_VERSION = "forecast-intermittent@1.0.0"


def _croston_state(history: np.ndarray, alpha: float) -> tuple[float, float, int] | None:
    if not (0.0 < alpha <= 1.0):
        raise ValueError("alpha must satisfy 0 < alpha <= 1")
    arr = np.asarray(history, dtype=np.float64)
    if np.any(np.isinf(arr)):
        raise ValueError("history contains infinite values")
    nz_indices = [i for i, v in enumerate(arr) if math.isfinite(v) and v > 0.0]
    if not nz_indices:
        return None
    z = float(arr[nz_indices[0]])
    # Estimate initial inter-arrival interval using first spacing if >=2 non-zeros, else 1.0
    p = float(nz_indices[1] - nz_indices[0]) if len(nz_indices) >= 2 else 1.0
    last_idx = nz_indices[0]
    for idx in nz_indices[1:]:
        interval = float(idx - last_idx)
        z = alpha * float(arr[idx]) + (1.0 - alpha) * z
        p = alpha * interval + (1.0 - alpha) * p
        last_idx = idx
    return z, max(1.0, p), len(nz_indices)


def forecast_croston(history: np.ndarray, horizon: int, *, alpha: float = 0.15) -> RawForecastOutput:
    """Classic Croston's method: separate exponential smoothing of demand size & interval."""
    if horizon < 1:
        raise ValueError("horizon must be >= 1")
    arr = np.asarray(history, dtype=np.float64)
    if not np.any(np.isfinite(arr)):
        return _insufficient("croston", horizon, "INSUFFICIENT_HISTORY")
    st = _croston_state(arr, alpha)
    if st is None:
        return _finalize("croston", np.zeros(horizon), reason_codes=("ALL_ZERO_HISTORY",), diagnostics={"z": 0.0, "p": None})
    z, p, n_nz = st
    rate = z / p
    return _finalize(
        "croston",
        np.full(horizon, rate, dtype=np.float64),
        diagnostics={"alpha": alpha, "size_z": z, "interval_p": p, "nonzero_count": n_nz, "rate": rate},
    )


def forecast_sba(history: np.ndarray, horizon: int, *, alpha: float = 0.15) -> RawForecastOutput:
    """Syntetos-Boylan Approximation: bias-adjusted Croston `(1 - alpha/2) * z / p`."""
    if horizon < 1:
        raise ValueError("horizon must be >= 1")
    arr = np.asarray(history, dtype=np.float64)
    if not np.any(np.isfinite(arr)):
        return _insufficient("sba", horizon, "INSUFFICIENT_HISTORY")
    st = _croston_state(arr, alpha)
    if st is None:
        return _finalize("sba", np.zeros(horizon), reason_codes=("ALL_ZERO_HISTORY",), diagnostics={"z": 0.0, "p": None})
    z, p, n_nz = st
    rate = (1.0 - alpha / 2.0) * (z / p)
    return _finalize(
        "sba",
        np.full(horizon, rate, dtype=np.float64),
        diagnostics={"alpha": alpha, "size_z": z, "interval_p": p, "nonzero_count": n_nz, "rate": rate},
    )


def forecast_tsb(
    history: np.ndarray,
    horizon: int,
    *,
    alpha_d: float = 0.15,
    alpha_p: float = 0.15,
) -> RawForecastOutput:
    """Teunter-Syntetos-Babai: updates demand probability every observed period (decays on zeros!)."""
    if horizon < 1:
        raise ValueError("horizon must be >= 1")
    if not (0.0 < alpha_d <= 1.0) or not (0.0 < alpha_p <= 1.0):
        raise ValueError("alpha_d and alpha_p must satisfy 0 < alpha <= 1")
    arr = np.asarray(history, dtype=np.float64)
    if np.any(np.isinf(arr)):
        raise ValueError("history contains infinite values")
    valid_mask = np.isfinite(arr)
    if not np.any(valid_mask):
        return _insufficient("tsb", horizon, "INSUFFICIENT_HISTORY")
    nz_vals = arr[valid_mask & (arr > 0.0)]
    if nz_vals.size == 0:
        return _finalize("tsb", np.zeros(horizon), reason_codes=("ALL_ZERO_HISTORY",), diagnostics={"z": 0.0, "p": 0.0})

    valid_obs = arr[valid_mask]
    z = float(nz_vals[0])
    p = float(np.mean(valid_obs > 0.0))
    for y in valid_obs:
        if y > 0.0:
            p = alpha_p * 1.0 + (1.0 - alpha_p) * p
            z = alpha_d * float(y) + (1.0 - alpha_d) * z
        else:
            p = (1.0 - alpha_p) * p  # decays during prolonged zero periods!
    rate = p * z
    return _finalize(
        "tsb",
        np.full(horizon, rate, dtype=np.float64),
        diagnostics={"alpha_d": alpha_d, "alpha_p": alpha_p, "size_z": z, "prob_p": p, "rate": rate},
    )
