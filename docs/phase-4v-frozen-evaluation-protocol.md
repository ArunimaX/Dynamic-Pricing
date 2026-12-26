# UC4 Phase 4-V0 — Frozen Real-World Evaluation Protocol

**Protocol ID:** `uc4-frn-frozen-eval` (`v1.0.0`)  
**Machine-readable config:** `docs/research_frozen_eval_v1.json`  
**Operating mode:** `REAL_DATA_RESEARCH` (strictly isolated from operational PostgreSQL schemas)  
**Status:** `FROZEN_PENDING_HOLDOUT_AUTHORIZATION` — real holdout evaluation (`eval.parquet`) is **disabled** during Phase 4-V0.

---

## 1. Purpose & Governance Boundary

This document freezes every model candidate, feature definition, hyperparameter, standardization rule, residual calibration recipe, evaluation metric, bootstrap configuration, and selection policy **before** any unseen holdout data (`eval.parquet`) is opened, profiled, or evaluated.

- **No holdout tuning:** Hyperparameters, feature allowlists, and selection thresholds may not be modified after observing holdout results.
- **No production promotion:** Outputs remain research-only (`is_production_eligible: false`). Normalized observed sales are **not** physical units, **not** unconstrained latent demand, and **not** retailer revenue or margin.
- **No operational writes:** Research evaluation never writes to PostgreSQL operational tables, emits outbox events, or modifies pricing/inventory policies.

---

## 2. Dataset Pin

| Field | Value |
|---|---|
| Publisher / Dataset | `Dingdong-Inc/FreshRetailNet-50K` (CC BY 4.0) |
| Pinned Revision | `c374e85975c82816c495acfa904cc55ab14a47d3` |
| Training File | `train.parquet` (`106,436,287` bytes) |
| Training SHA-256 | `6706832db892bbae4969c19d87e07975d2543d2ba7d7d4756360654785de5a3d` |
| Panel Dimensions | `50,000` store-product series × `90` daily dates (`2024-03-28` to `2024-06-25`) |
| Target | `sale_amount` (normalized observed sales, stockout-censored where `stock_hour6_22_cnt > 0`) |

---

## 3. Frozen Candidates & Model Roles

All 7 candidates are pinned at `frn-benchmark@2.0.1`, evaluated in `float64`, and clipped to `>= 0.0`:

| Candidate ID | Complexity Rank | Key Parameters | Feature Set |
|---|---:|---|---|
| `seasonal_naive` | 2 | `season_days=7` | History sales only |
| `last_week_mean` | 2 | `window_days=7` | History sales only (**reference baseline**) |
| `ses` | 4 | `alpha=0.2` | History sales only (**primary development-selected model**) |
| `sba` | 4 | `alpha=0.15` | History sales only |
| `ridge_direct` | 7 | `alpha=10.0`, streaming Householder QR | `base_features_ordered` (10 features) |
| `ridge_avail_only` | 7 | `alpha=10.0`, `avail_only_targets=true` | `base_features_ordered` (10 features) |
| `ridge_stockout_hist` | 8 | `alpha=10.0`, `include_stockout=true` | `base_features_ordered` + 4 lagged stockout features (**primary ML challenger**) |

### Feature Ordering & Leakage Prevention
- **Base features (10):** `lag_1`, `lag_2`, `lag_3`, `lag_7`, `lag_14`, `lag_21`, `lag_28`, `rolling_mean_7`, `rolling_mean_14`, `rolling_mean_28` (strictly `<= origin`).
- **Stockout history extra features (4):** `stockout_flag_lag_1`, `stockout_hrs_lag_1`, `stockout_hrs_mean_7`, `stockout_freq_28d` (strictly `<= origin`).
- **Forbidden future predictors:** realized future `sale_amount`, future `stock_hour6_22_cnt`, future discounts, activities, and weather columns.
- **Standardization:** two-pass Chan mean/std computed strictly on training rows; zero-variance columns mapped to `0.0`.
- **Direct multi-horizon:** 7 separate Ridge models (`h=1..7`) predicted from a single frozen forecast origin.

---

## 4. Primary & Secondary Evaluation Criteria

- **Primary metric:** Daily observed-sales **WAPE** (`sum(|pred - actual|) / sum(actual)`).
- **Simplicity selection rule:** `engines.forecasting.metrics.select_champion_model` with `tie_rel_tol = 0.01` (1% relative WAPE). Among models within 1% of the best WAPE, the lower `complexity_rank` wins.
- **Secondary diagnostics:** Cumulative 7-day weekly WAPE, MAE, RMSE, signed bias (`sum(pred - actual) / sum(actual)`), stockout-stratified WAPE (`stock_hour6_22_cnt > 0` vs `0`), true available-zero MAE, segment-level slices, and empirical P10/P50/P90 interval coverage, width, and pinball loss.
- **Zero-denominator handling:** Explicitly returned as `None` with reason codes; never replaced with `0.0` or MAPE.
- **Single-origin holdout rule:** If the unseen holdout exposes only one eligible 7-day forecast origin, report that limitation explicitly. Do not invent multiple independent folds from a single origin.

---

## 5. Interval Calibration & Bootstrap Specification

- **Intervals (`last_week_mean`, `ses`, `ridge_stockout_hist`):** Additive empirical quantiles (`q10`, `q50`, `q90`) computed strictly from **past out-of-sample residuals** preceding the forecast origin, clipped at `0.0`. Weekly intervals use direct 7-day-total OOS residuals (never summed daily quantiles).
- **Primary bootstrap:** Paired series-level resampling aligned across folds (`n_boot=1000`, `seed=42`).
- **Secondary sensitivity bootstrap:** Paired **store-cluster** resampling (`n_boot=1000`, `seed=42`) to account for within-store cross-SKU dependence.
- **Interpretation:** Bootstrap win rates are **empirical resampling frequencies**, not posterior probabilities or proof of generalization beyond the observed panel.

---

## 6. Known Development Limitations (Phase 4-V0)

1. **Temporal dependence:** Only 4 expanding overlapping temporal windows across 90 days (shared calendar/weather shocks).
2. **Cross-SKU dependence:** Product-store series share store-level shocks (mitigated analytically via secondary store-cluster bootstrap).
3. **Final-fold demand surge:** Fold 83 exhibited higher sales than the prior week (`mean_sale_holdout > mean_sale_prev_wk` across all 4 volume quartiles), driving negative signed bias across all candidates (`last_week_mean -0.1159`, `ses -0.0995`, `ridge_stockout_hist -0.0935`).
4. **Interval undercoverage:** Final-fold weekly empirical coverage (~75%) was below nominal 80% (P10–P90) due to the regime shift between folds 76 and 83.
5. **Low-volume behavior:** Low-volume quartile (`Q0`) exhibited steeper negative relative bias (`-0.1383` on previous-week mean).
6. **Target semantics:** Normalized observed sales only; latent unconstrained demand is unobserved.
7. **Commercial assumptions:** Synthetic commodity release lags and absence of real retailer margin/cost calibration preclude any claim of causal elasticity, revenue uplift, real-world ROI, or production readiness.

---

## 7. Implementation Hash Binding

Exact SHA-256 digests of the frozen implementation modules are recorded in `docs/research_frozen_eval_v1.json` under `implementation_sha256` and verified at runtime before any rehearsal or future authorized evaluation.
