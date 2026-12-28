"""Reproducible Phase 2C rolling-origin forecasting & inventory backtest CLI (R04, R06, R10, R11).

Usage:
    python -m scripts.backtest_forecasts --seed 42 --days 730
"""
import argparse
from datetime import date, timedelta
import json
from pathlib import Path

import numpy as np
import pandas as pd

from engines.demand_features import build_feature_frame
from engines.demand_observations import build_daily_panel
from engines.forecasting.baselines import (
    forecast_historical_mean,
    forecast_holt,
    forecast_holt_winters_additive,
    forecast_moving_average,
    forecast_naive,
    forecast_seasonal_naive,
    forecast_ses,
    forecast_weighted_moving_average,
)
from engines.forecasting.intermittent import forecast_croston, forecast_sba, forecast_tsb
from engines.forecasting.metrics import compute_metrics, select_champion_model
from engines.forecasting.regression import fit_ridge, predict_ridge
from mockworld.demand_evaluation import generate_evaluation_world

STAT_MODELS = {
    "naive": lambda h, hz: forecast_naive(h, hz).forecasts,
    "seasonal_naive": lambda h, hz: forecast_seasonal_naive(h, hz, 7).forecasts,
    "historical_mean": lambda h, hz: forecast_historical_mean(h, hz).forecasts,
    "ma_7": lambda h, hz: forecast_moving_average(h, hz, 7).forecasts,
    "ma_28": lambda h, hz: forecast_moving_average(h, hz, 28).forecasts,
    "wma": lambda h, hz: forecast_weighted_moving_average(h, hz).forecasts,
    "ses": lambda h, hz: forecast_ses(h, hz, alpha=0.3).forecasts,
    "holt": lambda h, hz: forecast_holt(h, hz, alpha=0.3, beta=0.1, damping_phi=0.9).forecasts,
    "holt_winters_add": lambda h, hz: forecast_holt_winters_additive(h, hz, season_length=7).forecasts,
    "croston": lambda h, hz: forecast_croston(h, hz, alpha=0.15).forecasts,
    "sba": lambda h, hz: forecast_sba(h, hz, alpha=0.15).forecasts,
    "tsb": lambda h, hz: forecast_tsb(h, hz, alpha_d=0.15, alpha_p=0.15).forecasts,
}


def run_benchmark(seed: int = 42, days: int = 730, holdout_days: int = 28) -> dict[str, object]:
    obs_raw, truth_df, wv = generate_evaluation_world(seed=seed, days=days)
    panel, _ = build_daily_panel(obs_raw, world_version=wv)
    all_dates = sorted({o.business_date for o in panel})
    holdout_start = all_dates[-holdout_days]
    pre_cutoff = holdout_start - timedelta(days=1)

    pre_obs = [o for o in panel if o.business_date < holdout_start]
    obs_df = pd.DataFrame([
        {
            "sku": o.sku, "store_id": o.store_id, "d": o.business_date,
            "y": float(o.observed_sales_units) if o.observed_sales_units is not None else np.nan,
        }
        for o in pre_obs
    ]).sort_values(["sku", "store_id", "d"])

    pre_dates = sorted(obs_df["d"].unique())
    date_to_idx = {d: i for i, d in enumerate(pre_dates)}
    # Step 13 (coprime to 7) covers all 7 weekdays uniformly (Phase 2D-0 fix)
    val_start_date = date(2026, 7, 1) if pre_dates[-1] >= date(2026, 7, 1) else pre_dates[len(pre_dates) // 2]
    val_start_idx = next(i for i, d in enumerate(pre_dates) if d >= val_start_date)
    origins = list(range(val_start_idx, len(pre_dates) - 28, 13))
    origin_weekday_counts = {str(w): 0 for w in range(7)}
    for oi in origins:
        origin_weekday_counts[str(pre_dates[oi].weekday())] += 1

    series_map = {k: g["y"].to_numpy() for k, g in obs_df.groupby(["sku", "store_id"], sort=True)}
    sales_lookup = {
        (o.sku, o.store_id, o.business_date): float(o.observed_sales_units)
        for o in pre_obs if o.observed_sales_units is not None
    }

    common_origin_results: dict[str, object] = {}
    selected_champions: dict[str, str | None] = {}

    for H in (1, 7, 14, 28):
        eval_dates = {pre_dates[oi] for oi in origins}
        # Fit Ridge profiles strictly on origins <= val_start_date - H (zero label leakage!)
        feat = build_feature_frame(pre_obs, horizon_days=H, origin_cutoff=pre_cutoff)
        feat["y"] = [sales_lookup.get((r.sku, r.store_id, r.target_date), np.nan) for r in feat.itertuples(index=False)]
        valid = feat.dropna(subset=["y"])
        tr = valid[valid["target_date"] < val_start_date]
        va = valid[valid["origin_date"].isin(eval_dates)].sort_values(["sku", "store_id", "origin_date"])

        actuals = va["y"].to_numpy()
        summaries = []
        # Statistical models on IDENTICAL (sku, store_id, origin_date) rows
        for mname, mfn in STAT_MODELS.items():
            preds = np.array([
                float(mfn(series_map[(r.sku, r.store_id)][: date_to_idx[r.origin_date] + 1], H)[H - 1])
                for r in va.itertuples(index=False)
            ], dtype=np.float64)
            summaries.append(compute_metrics(model_id=mname, horizon_days=H, actual=actuals, forecast=preds))

        # Ridge ML profiles A/B/C on IDENTICAL rows
        if len(tr) >= 100:
            for prof in ("A_demand_calendar", "B_demand_calendar_price", "C_full_availability"):
                rm = fit_ridge(tr, tr["y"].to_numpy(), profile_name=prof, horizon_days=H, alpha=10.0)
                p_arr, _ = predict_ridge(rm, va)
                summaries.append(compute_metrics(model_id=rm.model_id, horizon_days=H, actual=actuals, forecast=p_arr))

        champ, rationale = select_champion_model(summaries)
        selected_champions[f"{H}d"] = champ
        common_origin_results[f"{H}d"] = {
            "origins": len(origins),
            "n_eval": int(actuals.size),
            "champion": champ,
            "rationale": rationale,
            "rankings": [
                {
                    "model_id": s.model_id,
                    "mae": round(s.mae, 4) if s.mae is not None else None,
                    "rmse": round(s.rmse, 4) if s.rmse is not None else None,
                    "wape": round(s.wape, 5) if s.wape is not None else None,
                    "bias": round(s.bias, 5) if s.bias is not None else None,
                    "medae": round(s.medae, 4) if s.medae is not None else None,
                }
                for s in sorted(summaries, key=lambda x: x.wape if x.wape is not None else 999.0)
            ],
        }

    # Isolated final 28-day holdout evaluation (frozen selection + Ridge A/B/C per F12!)
    holdout_df = pd.DataFrame([
        {"sku": o.sku, "store_id": o.store_id, "d": o.business_date, "y": float(o.observed_sales_units)}
        for o in panel if o.business_date >= holdout_start and o.observed_sales_units is not None
    ]).sort_values(["sku", "store_id", "d"])
    holdout_metrics: dict[str, dict[str, object]] = {}
    for model_id in ("seasonal_naive", "sba", "ses"):
        acts_h, preds_h = [], []
        cum_acts, cum_preds = [], []
        for k, g in holdout_df.groupby(["sku", "store_id"], sort=True):
            hist = series_map[k]
            y_h = g["y"].to_numpy()
            pf = STAT_MODELS[model_id](hist, y_h.size)
            acts_h.extend(y_h.tolist())
            preds_h.extend(pf.tolist())
            cum_acts.append(float(np.sum(y_h)))
            cum_preds.append(float(np.sum(pf)))
        sm = compute_metrics(model_id=model_id, horizon_days=holdout_days, actual=np.asarray(acts_h), forecast=np.asarray(preds_h))
        sm_cum = compute_metrics(model_id=model_id, horizon_days=holdout_days, actual=np.asarray(cum_acts), forecast=np.asarray(cum_preds))
        holdout_metrics[model_id] = {
            "mae": round(sm.mae, 4), "rmse": round(sm.rmse, 4),
            "wape": round(sm.wape, 5), "bias": round(sm.bias, 5), "n_eval": sm.n_obs,
            "cumulative_wape": round(sm_cum.wape, 5) if sm_cum.wape is not None else None,
            "cumulative_bias": round(sm_cum.bias, 5) if sm_cum.bias is not None else None,
        }

    # Phase 3-R3 (R3-07): Fair 28-day frozen holdout for Ridge A/B/C via direct horizon models h=1..holdout_days
    full_sales_lookup = {
        (o.sku, o.store_id, o.business_date): float(o.observed_sales_units)
        for o in panel if o.observed_sales_units is not None
    }
    ridge_acts: dict[str, list[float]] = {p: [] for p in ("A_demand_calendar", "B_demand_calendar_price", "C_full_availability")}
    ridge_preds: dict[str, list[float]] = {p: [] for p in ridge_acts}
    ridge_cum_a: dict[str, dict[tuple[str, str], float]] = {p: {} for p in ridge_acts}
    ridge_cum_p: dict[str, dict[tuple[str, str], float]] = {p: {} for p in ridge_acts}
    for h_step in range(1, holdout_days + 1):
        feat_h = build_feature_frame(panel, horizon_days=h_step, origin_cutoff=pre_cutoff)
        feat_h["y"] = [full_sales_lookup.get((r.sku, r.store_id, r.target_date), np.nan) for r in feat_h.itertuples(index=False)]
        valid_h = feat_h.dropna(subset=["y"])
        tr_h = valid_h[valid_h["target_date"] < holdout_start]
        va_h = valid_h[(valid_h["origin_date"] == pre_cutoff) & (valid_h["target_date"] == pre_cutoff + timedelta(days=h_step))].sort_values(["sku", "store_id"])
        if len(tr_h) < 100 or len(va_h) == 0:
            continue
        y_va = va_h["y"].to_numpy()
        for prof in ridge_acts:
            rm = fit_ridge(tr_h, tr_h["y"].to_numpy(), profile_name=prof, horizon_days=h_step, alpha=10.0)
            p_arr, _ = predict_ridge(rm, va_h)
            ridge_acts[prof].extend(y_va.tolist())
            ridge_preds[prof].extend(p_arr.tolist())
            for row, a_v, p_v in zip(va_h.itertuples(index=False), y_va.tolist(), p_arr.tolist()):
                k = (row.sku, row.store_id)
                ridge_cum_a[prof][k] = ridge_cum_a[prof].get(k, 0.0) + a_v
                ridge_cum_p[prof][k] = ridge_cum_p[prof].get(k, 0.0) + p_v
    for prof in ridge_acts:
        if not ridge_acts[prof]:
            continue
        mid = f"ridge_{prof}"
        sm = compute_metrics(model_id=mid, horizon_days=holdout_days, actual=np.asarray(ridge_acts[prof]), forecast=np.asarray(ridge_preds[prof]))
        keys_c = sorted(ridge_cum_a[prof])
        sm_cum = compute_metrics(
            model_id=mid, horizon_days=holdout_days,
            actual=np.asarray([ridge_cum_a[prof][k] for k in keys_c]),
            forecast=np.asarray([ridge_cum_p[prof][k] for k in keys_c]),
        )
        holdout_metrics[mid] = {
            "mae": round(sm.mae, 4), "rmse": round(sm.rmse, 4),
            "wape": round(sm.wape, 5), "bias": round(sm.bias, 5), "n_eval": sm.n_obs,
            "cumulative_wape": round(sm_cum.wape, 5) if sm_cum.wape is not None else None,
            "cumulative_bias": round(sm_cum.bias, 5) if sm_cum.bias is not None else None,
            "eval_note": f"direct multi-step frozen holdout h=1..{holdout_days} origin=pre_cutoff",
        }

    return {
        "world_version": wv,
        "seed": seed,
        "origin_weekday_counts": origin_weekday_counts,
        "holdout_start": holdout_start.isoformat(),
        "holdout_end": all_dates[-1].isoformat(),
        "common_origin_results": common_origin_results,
        "holdout_28d_frozen_eval": holdout_metrics,
        "truth_conservation_ok": bool(
            (truth_df["latent_demand_units"] == truth_df["observed_sales_units"] + truth_df["lost_demand_units"]).all()
        ),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Run reproducible Phase 2C rolling-origin benchmark.")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--days", type=int, default=730)
    ap.add_argument("--holdout-days", type=int, default=28)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()

    report = run_benchmark(seed=args.seed, days=args.days, holdout_days=args.holdout_days)
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
