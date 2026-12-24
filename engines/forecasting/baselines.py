"""Pure statistical forecasting baselines (Phase 2C-2).

All functions take finite historical arrays (np.nan = missing calendar day, NEVER
silently coerced to zero), enforce non-negative operational forecasts, record
clipping/fallback diagnostics, and return deterministic float arrays of length `horizon`.
"""
from dataclasses import dataclass, field
import math
from typing import Any

import numpy as np

BASELINES_VERSION = "forecast-baselines@1.0.0"


@dataclass(frozen=True)
class RawForecastOutput:
    model_id: str
    model_version: str
    forecasts: np.ndarray          # shape (horizon,), non-negative finite floats
    raw_forecasts: np.ndarray      # pre-clipping values
    clipped: bool
    eligible: bool
    reason_codes: tuple[str, ...] = ()
    diagnostics: dict[str, Any] = field(default_factory=dict)


def _finalize(
    model_id: str,
    raw: np.ndarray,
    *,
    reason_codes: tuple[str, ...] = (),
    diagnostics: dict[str, Any] | None = None,
) -> RawForecastOutput:
    arr = np.asarray(raw, dtype=np.float64)
    if not np.all(np.isfinite(arr)):
        raise ValueError(f"{model_id}: produced non-finite forecast")
    clipped_arr = np.maximum(0.0, arr)
    was_clipped = bool(np.any(clipped_arr != arr))
    codes = list(reason_codes)
    if was_clipped:
        codes.append("NEGATIVE_FORECAST_CLIPPED")
    return RawForecastOutput(
        model_id=model_id,
        model_version=BASELINES_VERSION,
        forecasts=clipped_arr,
        raw_forecasts=arr,
        clipped=was_clipped,
        eligible=True,
        reason_codes=tuple(codes),
        diagnostics=diagnostics or {},
    )


def _insufficient(model_id: str, horizon: int, reason: str) -> RawForecastOutput:
    return RawForecastOutput(
        model_id=model_id,
        model_version=BASELINES_VERSION,
        forecasts=np.zeros(horizon, dtype=np.float64),
        raw_forecasts=np.zeros(horizon, dtype=np.float64),
        clipped=False,
        eligible=False,
        reason_codes=(reason,),
        diagnostics={},
    )


def _valid_values(history: np.ndarray) -> np.ndarray:
    arr = np.asarray(history, dtype=np.float64)
    if np.any(np.isinf(arr)):
        raise ValueError("history contains infinite values")
    return arr[np.isfinite(arr)]


def forecast_naive(history: np.ndarray, horizon: int) -> RawForecastOutput:
    """Last-value naive: repeats the latest legitimately observed value."""
    if horizon < 1:
        raise ValueError("horizon must be >= 1")
    arr = np.asarray(history, dtype=np.float64)
    if arr.size == 0 or not np.any(np.isfinite(arr)):
        return _insufficient("naive", horizon, "INSUFFICIENT_HISTORY")
    codes: list[str] = []
    if not np.isfinite(arr[-1]):
        codes.append("LAST_OBS_MISSING_USED_LATEST_VALID")
    last_idx = int(np.where(np.isfinite(arr))[0][-1])
    val = float(arr[last_idx])
    stale_days = int(arr.size - 1 - last_idx)
    if stale_days > 0 and "LAST_OBS_MISSING_USED_LATEST_VALID" not in codes:
        codes.append("STALE_LAST_OBS")
    return _finalize(
        "naive",
        np.full(horizon, val, dtype=np.float64),
        reason_codes=tuple(codes),
        diagnostics={"last_value": val, "stale_days": stale_days},
    )


def forecast_seasonal_naive(history: np.ndarray, horizon: int, season_length: int = 7) -> RawForecastOutput:
    """Seasonal naive: repeats the corresponding historical day-of-week value."""
    if horizon < 1 or season_length < 1:
        raise ValueError("horizon and season_length must be >= 1")
    arr = np.asarray(history, dtype=np.float64)
    if arr.size < season_length:
        return _insufficient("seasonal_naive", horizon, "INSUFFICIENT_HISTORY")
    tail = arr[-season_length:]
    if not np.all(np.isfinite(tail)):
        # Fill missing seasonal slots from earlier same-season occurrences strictly in history
        repaired = tail.copy()
        codes = ["MISSING_SEASONAL_SLOT_BACKFILLED"]
        for s in range(season_length):
            if not np.isfinite(repaired[s]):
                idx = arr.size - season_length + s - season_length
                found = False
                while idx >= 0:
                    if np.isfinite(arr[idx]):
                        repaired[s] = arr[idx]
                        found = True
                        break
                    idx -= season_length
                if not found:
                    return _insufficient("seasonal_naive", horizon, "INSUFFICIENT_SEASONAL_HISTORY")
        tail = repaired
    else:
        codes = []
    out = np.array([tail[h % season_length] for h in range(horizon)], dtype=np.float64)
    return _finalize(
        "seasonal_naive",
        out,
        reason_codes=tuple(codes),
        diagnostics={"season_length": season_length},
    )


def forecast_historical_mean(history: np.ndarray, horizon: int) -> RawForecastOutput:
    """Global mean over all valid historical observations."""
    if horizon < 1:
        raise ValueError("horizon must be >= 1")
    valid = _valid_values(history)
    if valid.size == 0:
        return _insufficient("historical_mean", horizon, "INSUFFICIENT_HISTORY")
    mean_val = float(np.mean(valid))
    return _finalize(
        "historical_mean",
        np.full(horizon, mean_val, dtype=np.float64),
        diagnostics={"n_valid": int(valid.size), "mean": mean_val},
    )


def forecast_moving_average(history: np.ndarray, horizon: int, window: int = 7) -> RawForecastOutput:
    """Fixed-origin moving average over the trailing `window` calendar days."""
    if horizon < 1 or window < 1:
        raise ValueError("horizon and window must be >= 1")
    arr = np.asarray(history, dtype=np.float64)
    if arr.size < window:
        return _insufficient(f"ma_{window}", horizon, "INSUFFICIENT_HISTORY")
    tail = arr[-window:]
    valid = tail[np.isfinite(tail)]
    if valid.size == 0:
        return _insufficient(f"ma_{window}", horizon, "INSUFFICIENT_HISTORY")
    codes = ("MISSING_DAYS_IN_WINDOW",) if valid.size < window else ()
    mean_val = float(np.mean(valid))
    return _finalize(
        f"ma_{window}",
        np.full(horizon, mean_val, dtype=np.float64),
        reason_codes=codes,
        diagnostics={"window": window, "n_valid_in_window": int(valid.size), "mean": mean_val},
    )


def forecast_weighted_moving_average(
    history: np.ndarray,
    horizon: int,
    weights: tuple[float, ...] = (0.1, 0.2, 0.3, 0.4),
) -> RawForecastOutput:
    """Weighted moving average ordered oldest -> newest over trailing len(weights) days."""
    if horizon < 1:
        raise ValueError("horizon must be >= 1")
    w = np.asarray(weights, dtype=np.float64)
    if w.size == 0 or not np.all(np.isfinite(w)) or np.any(w < 0) or float(np.sum(w)) <= 0:
        raise ValueError("weights must be finite, non-negative, and sum to > 0")
    w = w / np.sum(w)
    arr = np.asarray(history, dtype=np.float64)
    if arr.size < w.size:
        return _insufficient("wma", horizon, "INSUFFICIENT_HISTORY")
    tail = arr[-w.size:]
    mask = np.isfinite(tail)
    if not np.any(mask):
        return _insufficient("wma", horizon, "INSUFFICIENT_HISTORY")
    w_eff = w[mask]
    w_eff = w_eff / np.sum(w_eff)
    val = float(np.dot(tail[mask], w_eff))
    codes = ("MISSING_DAYS_IN_WINDOW",) if not np.all(mask) else ()
    return _finalize(
        "wma",
        np.full(horizon, val, dtype=np.float64),
        reason_codes=codes,
        diagnostics={"weights": [round(float(x), 6) for x in w]},
    )


def ses_update(level_prev: float, obs: float, alpha: float) -> float:
    if not (0.0 < alpha <= 1.0):
        raise ValueError("alpha must satisfy 0 < alpha <= 1")
    return alpha * obs + (1.0 - alpha) * level_prev


def forecast_ses(
    history: np.ndarray,
    horizon: int,
    *,
    alpha: float = 0.3,
    initial_level: float | None = None,
) -> RawForecastOutput:
    """Simple Exponential Smoothing (skips missing days without zero-filling)."""
    if horizon < 1:
        raise ValueError("horizon must be >= 1")
    if not (0.0 < alpha <= 1.0):
        raise ValueError("alpha must satisfy 0 < alpha <= 1")
    valid = _valid_values(history)
    if valid.size == 0:
        return _insufficient("ses", horizon, "INSUFFICIENT_HISTORY")
    level = float(valid[0] if initial_level is None else initial_level)
    start_idx = 1 if initial_level is None else 0
    for y in valid[start_idx:]:
        level = ses_update(level, float(y), alpha)
    return _finalize(
        "ses",
        np.full(horizon, level, dtype=np.float64),
        diagnostics={"alpha": alpha, "final_level": level, "n_valid": int(valid.size)},
    )


def forecast_holt(
    history: np.ndarray,
    horizon: int,
    *,
    alpha: float = 0.3,
    beta: float = 0.1,
    damping_phi: float = 0.9,
) -> RawForecastOutput:
    """Holt Linear Trend with optional damping (`damping_phi=1.0` for undamped)."""
    if horizon < 1:
        raise ValueError("horizon must be >= 1")
    if not (0.0 < alpha <= 1.0) or not (0.0 <= beta <= 1.0) or not (0.0 < damping_phi <= 1.0):
        raise ValueError("invalid Holt smoothing parameters")
    valid = _valid_values(history)
    if valid.size < 3:
        return _insufficient("holt", horizon, "INSUFFICIENT_HISTORY")
    level = float(valid[0])
    trend = float(valid[1] - valid[0])
    for y in valid[1:]:
        prev_level = level
        level = alpha * float(y) + (1.0 - alpha) * (prev_level + damping_phi * trend)
        trend = beta * (level - prev_level) + (1.0 - beta) * damping_phi * trend
    phi_sums = np.array([
        sum(damping_phi ** j for j in range(1, h + 1)) for h in range(1, horizon + 1)
    ], dtype=np.float64)
    raw = level + phi_sums * trend
    return _finalize(
        "holt",
        raw,
        diagnostics={"alpha": alpha, "beta": beta, "damping_phi": damping_phi, "level": level, "trend": trend},
    )


def forecast_holt_winters_additive(
    history: np.ndarray,
    horizon: int,
    *,
    season_length: int = 7,
    alpha: float = 0.3,
    beta: float = 0.05,
    gamma: float = 0.2,
    damping_phi: float = 0.95,
) -> RawForecastOutput:
    """Additive Holt-Winters weekly seasonality (requires >= 2 full seasons)."""
    if horizon < 1 or season_length < 2:
        raise ValueError("invalid horizon or season_length")
    arr = np.asarray(history, dtype=np.float64)
    if arr.size < 2 * season_length:
        return _insufficient("holt_winters_add", horizon, "INSUFFICIENT_SEASONAL_HISTORY")
    if not np.all(np.isfinite(arr[: 2 * season_length])):
        return _insufficient("holt_winters_add", horizon, "MISSING_INITIAL_SEASON_DATA")

    s1_mean = float(np.mean(arr[:season_length]))
    s2_mean = float(np.mean(arr[season_length : 2 * season_length]))
    level = s1_mean
    trend = (s2_mean - s1_mean) / season_length
    seasonals = [float(arr[i] - s1_mean) for i in range(season_length)]

    for t in range(season_length, arr.size):
        y = arr[t]
        s_idx = t % season_length
        if not math.isfinite(y):
            # Advance state without inventing a zero observation
            level = level + damping_phi * trend
            trend = damping_phi * trend
            continue
        prev_level = level
        prev_s = seasonals[s_idx]
        level = alpha * (float(y) - prev_s) + (1.0 - alpha) * (prev_level + damping_phi * trend)
        trend = beta * (level - prev_level) + (1.0 - beta) * damping_phi * trend
        seasonals[s_idx] = gamma * (float(y) - level) + (1.0 - gamma) * prev_s

    raw = np.zeros(horizon, dtype=np.float64)
    for h in range(1, horizon + 1):
        phi_sum = sum(damping_phi ** j for j in range(1, h + 1))
        s_idx = (arr.size + h - 1) % season_length
        raw[h - 1] = level + phi_sum * trend + seasonals[s_idx]
    return _finalize(
        "holt_winters_add",
        raw,
        diagnostics={
            "season_length": season_length, "alpha": alpha, "beta": beta, "gamma": gamma,
            "damping_phi": damping_phi, "final_level": level, "final_trend": trend,
        },
    )


def select_ses_alpha(history: np.ndarray, alpha_grid: tuple[float, ...] = (0.1, 0.2, 0.3, 0.5, 0.7, 0.9)) -> float:
    """Select SES alpha strictly on historical data via one-step-ahead MAE."""
    valid = _valid_values(history)
    if valid.size < 4:
        return 0.3
    best_alpha = alpha_grid[0]
    best_mae = math.inf
    for alpha in alpha_grid:
        level = float(valid[0])
        errs = []
        for y in valid[1:]:
            errs.append(abs(float(y) - level))
            level = ses_update(level, float(y), alpha)
        mae = sum(errs) / len(errs)
        if mae < best_mae - 1e-12:
            best_mae = mae
            best_alpha = alpha
    return best_alpha
