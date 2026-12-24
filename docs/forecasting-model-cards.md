# Forecasting Model Cards (Phase 2C)

All models forecast **observed sales** (`OBSERVED_SALES`, labeled `ESTIMATE`). None are validated unconstrained latent demand estimators on real retailer data.

| Model ID | Family | Algorithm Version | Key Parameters | Common-Origin WAPE (`1d / 7d / 14d / 28d`) | Limitations |
|---|---|---|---|---|---|
| `ridge_A_demand_calendar` | Pooled Linear ML | `forecast-ridge@1.0.0` | `alpha=10.0`, 41 demand+calendar features | `0.22792 / 0.22331 / 0.23092 / 0.24098` | Synthetic-only; linear correlations are not causal price elasticity |
| `ridge_B_demand_calendar_price` | Pooled Linear ML | `forecast-ridge@1.0.0` | `alpha=10.0`, 47 +price features | `0.22792 / 0.22295 / 0.23092` | Within 1% tie of simpler Profile A |
| `ridge_C_full_availability` | Pooled Linear ML | `forecast-ridge@1.0.0` | `alpha=10.0`, 71 +availability features | `0.23091 / 0.22253 / 0.23073` | Risk of learning stock constraints as demand preference |
| `sba` | Intermittent | `forecast-intermittent@1.0.0` | `alpha=0.15` | `0.23598 / 0.23002 / 0.23349` | Flat horizon path; best non-ML baseline |
| `ses` | Smoothing | `forecast-baselines@1.0.0` | `alpha=0.3` | `0.2450 / 0.25423` (`holdout=0.25190`) | Flat horizon path; no seasonality |
| `croston` / `tsb` | Intermittent | `forecast-intermittent@1.0.0` | `alpha=0.15` | `0.24466 / 0.24354 (1d)` | TSB decays demand probability during prolonged zeros |
| `seasonal_naive` | Baseline | `forecast-baselines@1.0.0` | `season=7` | `0.31087 (7d)`, `0.2966 (14d)`, `0.3214 (28d)` | High variance on spiky SKUs |

Reproduce: `python -m scripts.backtest_forecasts --seed 42 --days 730`.
