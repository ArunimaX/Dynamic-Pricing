# Phase 4 Model Card — FreshRetailNet-50K Full-Panel Development Evaluation

- **Status:** `RESEARCH_ONLY_NOT_PROMOTED` (`is_production_eligible: false`, `execution_status: DISABLED_NO_COMMERCIAL_ACTION_EXECUTED`)
- **Operating mode:** `REAL_DATA_RESEARCH`
- **Dataset:** `Dingdong-Inc/FreshRetailNet-50K` (`train.parquet`, rev `c374e85975c82816c495acfa904cc55ab14a47d3`, SHA-256 `6706832db892bbae4969c19d87e07975d2543d2ba7d7d4756360654785de5a3d`, CC BY 4.0)
- **Frozen holdout:** `eval.parquet` remains **completely untouched** (not downloaded, opened, profiled, or tuned against).
- **Target:** Normalized observed daily sales (`sale_amount`), including stockout-flagged rows. **Not** physical stock units, **not** unconstrained latent demand, **not** GBP revenue.

## Model & Validation Design

- **Folds:** 4 expanding development windows (`62`, `69`, `76`, `83` train days) → 7-day holdout (`2024-05-29`, `2024-06-05`, `2024-06-12`, `2024-06-19`).
- **Scale:** All `50,000` complete series × `7` days × `4` folds = **`350,000` forecasts/fold**, **`1,400,000` forecasts/candidate**. Zero exclusions.
- **Streaming solver:** Two-pass Chan parallel variance + Householder QR pooled direct Ridge (`alpha=10.0`, zero explicit inversion). Verified against exact `engines.forecasting.regression.fit_ridge` on the 1,000-series pilot (`max|diff| = 1.53e-13`).
- **Feature allowlist:**
  - `ridge_direct`: `lag_{1,2,3,7,14,21,28}`, `rolling_mean_{7,14,28}` (all `<= origin`).
  - `ridge_stockout_hist` (challenger): same 10 features + `stockout_flag_lag_1`, `stockout_hrs_lag_1`, `stockout_hrs_mean_7`, `stockout_freq_28d` (all strictly `<= origin`).
  - `ridge_avail_only` (censoring sensitivity): same 10 features trained only on unflagged target days (`stock_hour6_22_cnt[t+h] == 0`).
  - Realized future stockouts, discounts, weather, and activity flags are **excluded**.
- **Leakage tests passed:** Post-cutoff mutations (`t >= split`) yield `0.0` change in weights and predictions; cross-series mutations yield `0` change in other series' feature rows.

## Aggregate Results (All 50,000 Series, 4 Expanding Folds)

| Candidate | Pilot 1K Eq-Fold WAPE | Rem 49K Eq-Fold WAPE | All 50K Eq-Fold WAPE | All 50K Pooled WAPE | Eq-Fold Weekly WAPE | Eq-Fold Signed Bias | Δ vs `last_week_mean` | Clears 1% Rule? |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| `seasonal_naive` | `0.412593` | `0.423490` | `0.423262` | `0.422931` | `0.203659` | `-0.02966` | `-16.94%` | No |
| `last_week_mean` *(ref)* | `0.352447` | `0.362139` | `0.361935` | `0.362071` | `0.203659` | `-0.02966` | `0.00%` | Reference |
| `ses` (`α=0.2`) | `0.350743` | `0.359895` | `0.359704` | `0.359740` | `0.199266` | `-0.01215` | `+0.62%` | No |
| `sba` (`α=0.15`) | `0.358830` | `0.365157` | `0.365025` | `0.365558` | `0.210080` | `-0.08688` | `-0.85%` | No |
| `ridge_direct` | `0.348966` | `0.358181` | `0.357988` | `0.357966` | `0.201451` | `-0.00187` | **`+1.09%`** | Yes |
| `ridge_avail_only` | `0.348311` | `0.357933` | `0.357731` | `0.357743` | `0.202666` | `-0.00665` | **`+1.16%`** | Yes |
| `ridge_stockout_hist` | `0.346827` | `0.356413` | **`0.356212`** | **`0.356187`** | **`0.197994`** | `-0.01058` | **`+1.58%`** | Yes |

### Paired Series-Level Bootstrap (B=1,000, seed=42, vs `last_week_mean`)

- `ridge_direct`: ΔWAPE `-0.004104` (95% CI `[-0.004423, -0.003789]`, significant improvement)
- `ridge_avail_only`: ΔWAPE `-0.004328` (95% CI `[-0.004630, -0.004023]`, significant improvement)
- `ridge_stockout_hist`: ΔWAPE `-0.005884` (95% CI `[-0.006256, -0.005520]`, significant improvement)

## Key Diagnostic Caveats

1. **Pilot did not predict full panel:** On the 1,000-series pilot (`0.3524 vs 0.3501`), `ridge_direct` improved by only `0.67%`; on all 50,000 series it clears `1%` (`+1.09%`), and `ridge_stockout_hist` reaches `+1.58%` (daily) and best weekly WAPE (`0.1980`).
2. **Segment heterogeneity:** `ridge_stockout_hist` gains most on high-volume (`Q3`: `0.3015 vs 0.3121` LWM) and dense series (`0.3073 vs 0.3148`), while slightly trailing `last_week_mean` on lowest-volume `Q0` (`0.4554 vs 0.4552`) and `Q1` (`0.4328 vs 0.4302`).
3. **Final-fold shock:** Fold `83` (`2024-06-19`) showed a pronounced negative bias (`LWM=-0.1159`, `RSO=-0.0935`), demonstrating temporal instability across the short 90-day span.
4. **Probabilistic intervals (past-OOS residual calibration, nominal 80% P10–P90):** Fold `62` reported `INSUFFICIENT_PAST_OOS_RESIDUALS`. Folds `69`/`76`/`83` achieved daily coverage `78.37%` / `80.17%` / `76.47%` and weekly cumulative coverage `75.61%` / `80.99%` / `75.31%` (weekly calibrated directly on 7-day OOS residuals, never summed daily quantiles).
5. **Artificial masking (labelled NOT real latent demand):** Masking 30.05% of 5,000 unflagged series by 0.3–0.7× raises LWM WAPE `0.3596 → 0.4786` and shifts signed bias `+0.0028 → +0.1799`, illustrating censoring distortion only.
6. **Governance decision:** **Do NOT promote** any candidate to production. Freeze recipes for a future separate holdout run on `eval.parquet` only when explicitly authorized.
