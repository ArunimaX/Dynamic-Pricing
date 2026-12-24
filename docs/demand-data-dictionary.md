# Demand Feature Data Dictionary (`demand_features@1.0.0`)

All historical features are strictly computed from observations with `business_date <= origin_date (T)` within the same `(world_version, scenario_id, sku, store_id)` series.

| Feature Group | Name(s) | Definition / Formula | Units | Min History | Leakage Risk |
|---|---|---|---|---:|---|
| Keys | `world_version`, `scenario_id`, `sku`, `store_id`, `origin_date`, `target_date`, `horizon_days` | Series & temporal alignment keys (`target_date = origin_date + horizon_days`) | id/date | 1d | Low |
| Sales lags | `lag_1`, `lag_2`, `lag_3`, `lag_7`, `lag_14`, `lag_21`, `lag_28` | `observed_sales.shift(k-1)` (`lag_1 = T`, `lag_7 = T-6`) | units | `k` days | None (`<= T`) |
| Rolling demand | `rolling_{mean,median,std,min,max,sum}_{3,7,14,28}` | Window `[T-w+1 .. T]` inclusive; `std` uses sample `ddof=1` | units | 1d (`min_periods=1`) | None (`<= T`) |
| Quality counts | `valid_obs_count_{w}`, `missing_obs_count_{w}`, `zero_sales_count_{w}`, `pot_censored_count_{w}`, `availability_ratio_{w}` | Observation quality summaries over window `w` | count / ratio | 1d | None (`<= T`) |
| Trend & intermittency | `wow_change`, `recent_vs_prior_7d_ratio`, `nonzero_freq_28d`, `days_since_last_sale` | 7d-vs-prior-7d delta/ratio, non-zero frequency, recency | units / ratio / days | 1–14d | None (`<= T`) |
| Price & rival | `shelf_price_lag_1`, `shelf_price_lag_7`, `price_change_7d`, `price_pct_change_7d`, `comp_unit_price_lag_1`, `comp_gap_pct_lag_1` | Pack-normalized shelf & rival unit prices `<= T` | GBP / % | 1–7d | None (`<= T`) |
| Inventory | `closing_stock_lag_1`, `zero_stock_freq_28d`, `days_since_last_stockout`, `censoring_freq_28d` | Historical stock availability indicators (separate from demand) | units / ratio / days | 1d | None (`<= T`) |
| Calendar | `target_dow`, `target_is_weekend`, `target_day_of_month`, `target_month`, `target_iso_week`, `target_quarter` | Deterministic calendar attributes of `target_date` | int/bool | 0d | None (known ahead) |
| Warm-up | `has_min_history` | True when series has `>= 28` days through `origin_date` | bool | 28d | None |
