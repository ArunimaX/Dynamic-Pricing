# Phase 4 Data Cards & Source Attribution

All Phase 4 datasets operate strictly under `REAL_DATA_RESEARCH`. Zero rows are written into synthetic operational schemas (`facts.*`, `inventory.*`, `events.*`, `commercial.*`, `commodity.*`, `recs.*`).

## 1. FreshRetailNet-50K (`train.parquet` ONLY)

- **Publisher:** Dingdong-Inc
- **Source URL:** `https://huggingface.co/datasets/Dingdong-Inc/FreshRetailNet-50K`
- **Pinned revision:** `c374e85975c82816c495acfa904cc55ab14a47d3`
- **File:** `data/train.parquet` (`106,436,287` bytes, SHA-256 `6706832db892bbae4969c19d87e07975d2543d2ba7d7d4756360654785de5a3d`)
- **`eval.parquet` status:** **UNTOUCHED** — not opened, downloaded, profiled, or tuned against.
- **License & review:** CC BY 4.0 (`APPROVED_RESEARCH_ONLY`; verify commercial terms prior to any operational use). Attribution preserved.
- **Grain & span:** `store_id` × `product_id` × `dt` (calendar day), `2024-03-28` to `2024-06-25` (`90` days).
- **Verified profile (`4,500,000` rows, `50,000` complete series, `898` stores, `865` products, `18` cities):**
  - Duplicate keys: `0`; nulls across all 19 columns: `0`; incomplete series: `0`.
  - `fractional_sales_rows`: `4,036,741` (unit: normalized observed sales, **non-physical**, **no currency**).
  - `stockout_days_6_22`: `1,992,006` (`44.27%`); `zero_stockout_days_6_22`: `2,507,994`.
  - `zero_sales_rows`: `200,760` (`46,944` true-available zeros; `153,816` stockout-exposed zeros).
  - `stockout_positive_sales`: `1,838,190` (flagged day ≠ zero sales or known lost demand!).
  - Hourly reconciliation: `hours_sale` and `hours_stock_status` length strictly `[24, 24]`; `max|sum(hours_sale) - sale_amount| = 1.42e-14`; `stock_hour6_22_cnt` matches 0-indexed hours `[6..21]` (16 hours, `0` mismatches across 4.5M rows).
  - `first_known_at`: `UNKNOWN_NOT_PUBLISHED` (historical release latency not fabricated).
  - Quarantine notice: `NORMALIZED_NON_PHYSICAL_UNITS`.

## 2. World Bank Commodity Price Data (Pink Sheet)

- **Adapter:** `engines/research/commodity_adapter.py` (`wb-pinksheet-adapter@1.0.0`)
- **Live source status in Phase 4:** **Schema-fixture verified only** (`SCHEMA_FIXTURE_NOT_LIVE_SOURCE`). Live ingestion/licensing review pending; no claim of real source validation made from fixtures.
- **Preserved fields:** `series_id`, `commodity_name`, `period_month`, `price_value`, `unit`, `currency`, `release_lag_days`, `source_revision`, `fx_available`.
- **Boundary:** Zero supplier-cost, pass-through, or margin claims absent product exposure and contract evidence.

## 3. Open Food Facts Open Prices

- **Adapter:** `engines/research/competitive_adapter.py` (`off-open-prices-adapter@1.0.0`)
- **Live source status in Phase 4:** **Schema-fixture verified only** (`SCHEMA_FIXTURE_NOT_LIVE_SOURCE`). ODbL terms & live sampling review pending.
- **Preserved fields:** `observation_id`, `product_code`, `pack_quantity`, `pack_unit`, `price`, `currency`, `location_id`, `observed_at`, `is_promotion`.
- **Boundary:** Strict like-for-like matching (product code, pack unit, currency, recency); reports rejection reasons and sparse-coverage sensitivity; zero executable price actions, market share, or causal elasticity inferred.

## 4. Deferred Candidate Datasets (Not Mixed Into UC4 Synthetic World)

- **Argentina SEPA** (government daily retail prices, ARS — non-UK inflation regime; license review pending)
- **AGMARKNET** (Indian wholesale mandi daily commodity prices, INR/quintal — regional terms review pending)
- **UCI Online Retail** (UK giftware wholesale transactions, 2010–2011, CC BY 4.0 — not grocery)
- **UCI Online Shoppers Purchasing Intention** (web session conversion, CC BY 4.0 — no SKU/price/offer exposure)
- **Dominick's Finer Foods** (Booth/Kilts US Chicago grocery, 1989–1997 — **restricted, requires authorization prior to acquisition**)
