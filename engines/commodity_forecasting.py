"""Pure deterministic commodity price forecasting & empirical residual intervals (Phase 3C).

Candidates:
- last_observed (baseline)
- moving_average_7
- ses (simple exponential smoothing)
- damped_trend (Holt damped trend)

Strict temporal ordering: uses ONLY observations <= origin_date.
Falls back honestly to last_observed when history < min_history_points.
"""
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import math

from contracts.commodity import CommodityForecastResult, NormalizedQuote

FORECAST_ALGO_VERSION = "comm-fc@1.0.0"


def _q4(v: float | Decimal) -> Decimal:
    return Decimal(str(v)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def _last_obs(hist: list[float], horizon: int) -> list[float]:
    return [hist[-1]] * horizon


def _ma(hist: list[float], horizon: int, window: int = 7) -> list[float]:
    w = hist[-min(window, len(hist)) :]
    val = sum(w) / len(w)
    return [val] * horizon


def _ses(hist: list[float], horizon: int, alpha: float = 0.3) -> list[float]:
    level = hist[0]
    for y in hist[1:]:
        level = alpha * y + (1.0 - alpha) * level
    return [level] * horizon


def _damped_trend(hist: list[float], horizon: int, alpha: float = 0.3, beta: float = 0.1, phi: float = 0.85) -> list[float]:
    level = hist[0]
    trend = hist[1] - hist[0] if len(hist) >= 2 else 0.0
    for y in hist[1:]:
        prev_level = level
        level = alpha * y + (1.0 - alpha) * (level + phi * trend)
        trend = beta * (level - prev_level) + (1.0 - beta) * phi * trend
    out = []
    damp = 0.0
    for _ in range(horizon):
        damp = damp * phi + phi
        out.append(max(0.0001, level + damp * trend))
    return out


_CANDIDATES = {
    "last_observed": _last_obs,
    "ma_7": _ma,
    "ses": _ses,
    "damped_trend": _damped_trend,
}


def _wape(actuals: list[float], preds: list[float]) -> float | None:
    denom = sum(abs(a) for a in actuals)
    if denom == 0.0:
        return None
    return sum(abs(a - p) for a, p in zip(actuals, preds)) / denom


def _mae(actuals: list[float], preds: list[float]) -> float | None:
    if not actuals:
        return None
    return sum(abs(a - p) for a, p in zip(actuals, preds)) / len(actuals)


def forecast_commodity_prices(
    *,
    commodity_id: str,
    quotes: list[NormalizedQuote],
    origin_date: date,
    horizon_days: int = 14,
    min_history_points: int = 28,
) -> CommodityForecastResult:
    """Select best baseline via rolling-origin validation and produce point + residual intervals."""
    eligible = sorted(
        [q for q in quotes if q.commodity_id == commodity_id and q.effective_date <= origin_date],
        key=lambda x: (x.effective_date, str(x.quote_id)),
    )
    if not eligible:
        return CommodityForecastResult(
            commodity_id=commodity_id,
            model_id="none",
            origin_date=origin_date,
            horizon_days=horizon_days,
            point_forecasts=(),
            sample_size=0,
            fallback_used=True,
            warnings=("NO_ELIGIBLE_HISTORY",),
        )

    series = [float(q.normalized_price_gbp) for q in eligible]
    n = len(series)
    if n < min_history_points:
        pf = tuple(_q4(max(0.0001, v)) for v in _last_obs(series, horizon_days))
        return CommodityForecastResult(
            commodity_id=commodity_id,
            model_id="last_observed",
            origin_date=origin_date,
            horizon_days=horizon_days,
            point_forecasts=pf,
            lower_bounds=tuple(None for _ in pf),
            upper_bounds=tuple(None for _ in pf),
            sample_size=n,
            fallback_used=True,
            warnings=(f"INSUFFICIENT_HISTORY_{n}_LT_{min_history_points}",),
        )

    # Rolling-origin validation on last min(14, n//3) origins (1-step evaluation)
    val_count = min(14, max(5, n // 3))
    start_idx = n - val_count
    scores: dict[str, tuple[float | None, float | None, list[float]]] = {}
    for mid, fn in _CANDIDATES.items():
        acts, preds, resids = [], [], []
        for i in range(start_idx, n):
            p = fn(series[:i], 1)[0]
            a = series[i]
            acts.append(a)
            preds.append(p)
            resids.append(abs(a - p))
        scores[mid] = (_wape(acts, preds), _mae(acts, preds), resids)

    base_wape = scores["last_observed"][0]
    best_mid = min(
        scores.keys(),
        key=lambda m: (scores[m][0] if scores[m][0] is not None else 999.0, m),
    )
    best_wape, best_mae, best_resids = scores[best_mid]

    # Empirical 80% half-width scaled with sqrt(step) for horizon uncertainty
    sorted_r = sorted(best_resids)
    q80_idx = min(len(sorted_r) - 1, int(math.ceil(0.80 * len(sorted_r))) - 1)
    base_hw = sorted_r[q80_idx] if sorted_r else 0.0

    raw_pf = _CANDIDATES[best_mid](series, horizon_days)
    pf = tuple(_q4(max(0.0001, v)) for v in raw_pf)
    lows = tuple(_q4(max(0.0001, raw_pf[h] - base_hw * math.sqrt(h + 1))) for h in range(horizon_days))
    highs = tuple(_q4(raw_pf[h] + base_hw * math.sqrt(h + 1)) for h in range(horizon_days))

    return CommodityForecastResult(
        commodity_id=commodity_id,
        model_id=best_mid,
        algorithm_version=FORECAST_ALGO_VERSION,
        origin_date=origin_date,
        horizon_days=horizon_days,
        point_forecasts=pf,
        lower_bounds=lows,
        upper_bounds=highs,
        sample_size=n,
        mae_backtest=_q4(best_mae) if best_mae is not None else None,
        wape_backtest=_q4(best_wape) if best_wape is not None else None,
        baseline_wape_backtest=_q4(base_wape) if base_wape is not None else None,
        fallback_used=False,
        warnings=(),
    )
