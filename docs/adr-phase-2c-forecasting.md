# ADR: Phase 2C — Demand Forecasting, Probabilistic Uncertainty, Inventory Risk & Replenishment

- **Status:** Implemented locally on `Promothesh/mvp1` (not committed/pushed yet)
- **Date:** 2026-12-24
- **Interim Owner:** `Promothesh Chatterjee`

## 1. Architecture Overview
Complete deterministic CPU-only forecasting and inventory intelligence pipeline using **only existing pinned dependencies** (`numpy==2.5.5`, `pandas==3.1.2`, `pydantic==2.14.4`, `SQLAlchemy==2.1.10`, `fastapi==0.168.3`):
- **Contracts:** `contracts/forecasting.py` (strict immutable Pydantic v2 models; `Decimal` money; monotonic quantiles; explicit `ESTIMATE` flags).
- **Phase 2C-2 Baselines:** `engines/forecasting/baselines.py` (Naive, Seasonal Naive, Historical Mean, MA 3/7/14/28, WMA, SES, Holt linear/damped, Additive Holt-Winters) & `engines/forecasting/intermittent.py` (Croston, SBA, TSB).
- **Phase 2C-3 ML Candidate:** `engines/forecasting/regression.py` (NumPy Ridge regression via augmented SVD `lstsq`, training-only median imputation & standardization, zero-variance protection, safe dict serialization, fail-closed `get_model_eligible_features()` boundary, Profiles A/B/C).
- **Phase 2C-4 Uncertainty:** `engines/forecasting/uncertainty.py` (rolling-origin residual quantiles P10–P95, monotonicity repair, seeded moving-block residual bootstrap for coherent cumulative lead-time distributions).
- **Phase 2C-5 Inventory Risk:** `engines/inventory_risk.py` (reuses `engines.inventory.compute_atp()`, preserves unclamped raw ATP, explicit `BEFORE_DEMAND` / `AFTER_DEMAND` inbound ordering, `DELAYED` exclusion, unknown carrying cost = `None`).
- **Phase 2C-6 Replenishment:** `engines/replenishment.py` (distribution-quantile & analytical safety stock, ROP, order-up-to, deterministic case-pack/MOQ/max-order rounding, `Decimal` financials with `INSUFFICIENT_FINANCIAL_EVIDENCE` when incomplete).
- **Phase 2C-7 Evaluation & Governance:** `engines/forecasting/metrics.py` (MAE, RMSE, WAPE, MASE, bias, MedAE, pinball loss, coverage, width, complexity-aware tie-breaking champion selection, offline monitoring alerts).
- **Phase 2C-8 Persistence, Events & APIs:** Forward-only migration `013_forecasting_and_inventory_intelligence.sql`, `infra/forecast_store.py` (idempotent + conflict-rejecting + atomic outbox events `forecast.generated.v1`, `inventory.risk_assessed.v1`, `inventory.replenishment_estimated.v1`), read-only FastAPI endpoints in `api/main.py` respecting `AUTH_MODE=deny`.

## 2. Pre-Holdout Benchmark (`eval-demand-v1-s42-d730`, holdout `2026-12-04..2026-12-31` protected)
- **Statistical Champions (17 rolling origins × 60 series = 1,020 obs/horizon):**
  - `1d`: `sba` (`MAE=4.2770`, `RMSE=5.8833`, `WAPE=0.2536`, `bias=+0.1021`)
  - `7d`: `wma` (`MAE=5.3989`, `WAPE=0.2372` within 1% tie of `ses` `WAPE=0.2351`)
  - `14d`: `croston` (`MAE=5.4938`, `RMSE=8.3010`, `WAPE=0.2368`, `bias=-0.1338`)
  - `28d`: `ses` (`MAE=5.5858`, `RMSE=8.0458`, `WAPE=0.2435`, `bias=-0.0941`)
- **Pooled Ridge ML (`H=1d`, train `<= 2026-06-30`, val `2026-07-01..2026-12-03`):**
  - Profile A (`41` demand+calendar features): `MAE=4.1532`, `RMSE=5.8400`, `WAPE=0.23025`, `bias=+0.00415` (**best**)
  - Profile B (`47` +price features): `MAE=4.1537`, `WAPE=0.23028`, `bias=+0.00421`
  - Profile C (`71` +availability features): `MAE=4.1644`, `WAPE=0.23087`, `bias=+0.00819`

## 3. Optional Future Dependencies (NOT Installed)
`scikit-learn`, `statsmodels`, `lightgbm`, `xgboost` are not in `requirements.txt` and were not installed. Adding any requires team approval.

## 4. Recovery & Boundaries
- Migration `013` adds only the isolated `forecasting` schema (`001`–`012` untouched).
- No autonomous purchase orders, stock transfers, price changes, or Phase 2D agents implemented.
- Observed-sales forecasts are NOT validated unconstrained latent demand estimators.
