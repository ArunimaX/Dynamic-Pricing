# ADR: Real-Data and Training Foundation (Phase 3-I Readiness)

- **Status:** Proposed (architecture & documentation only — no production migrations or production models created in Phase 3-I)
- **Date:** 2026-12-26
- **Scope:** Preparation for Phase 4 real-world data ingestion, ML experimentation, and governance separation from the synthetic reference world (`w1-44d77103e6`).

## Context

UC4 currently operates on a deterministic synthetic retail universe (`w1-44d77103e6`, seeded via `mockworld/load.py`). In Phase 3-I we ran a bounded offline research pilot on **FreshRetailNet-50K** (`Dingdong-Inc/FreshRetailNet-50K`, pinned revision `c374e85975c82816c495acfa904cc55ab14a47d3`, `train.parquet` SHA-256 `6706832db892bbae4969c19d87e07975d2543d2ba7d7d4756360654785de5a3d`, CC BY 4.0) strictly outside the database and outside the repository.

Key structural findings from the pilot and schema review:

1. **Normalized public sales are not physical stock units:** FreshRetailNet-50K contains `4,036,741` fractional sales rows out of `4,500,000` daily observations and `1,992,006` rows with stockout hours (`stock_hour6_22_cnt > 0`). Writing these values into UC4's integer physical inventory ledger (`inventory.stock_movement` / `facts.stock_snapshot`) would violate unit conservation and fabricate stock positions.
2. **Stockout-censored observations are not unconstrained latent demand:** Observed sales during stockout periods underestimate true latent demand. Treating censored sales as uncensored targets biases forecasts downward without censoring-aware modelling.
3. **Existing `facts.*` tables assume a single coherent retailer universe:** Current primary keys and `world_version` scoping isolate synthetic simulation worlds (`w1-44d77103e6`) but are **not** designed to mix unrelated public datasets (e.g., Chinese fresh grocery, European open-food crowdsourced prices, global World Bank commodities, Argentine retail prices) under synthetic SKUs, GBP prices, or fabricated supplier contracts.
4. **No commercial calibration is derivable from normalized public sales alone:** GBP revenue, physical case packs, transfer freight costs, supplier pass-through, causal price elasticity, and net contribution require actual retailer POS, cost, WMS, and contract evidence.

## Decision

### 1. Three Explicit Operating Modes

Every run, API response, and UI view must eventually declare one of three mutually exclusive operating modes:

| Mode | Purpose | Allowed Data Sources | Allowed Actions |
|---|---|---|---|
| `SYNTHETIC_DEMO` | Deterministic demonstrations, regression testing, executive walkthroughs | Seeded `mockworld` (`w1-44d77103e6`) | Human approval simulation only (`DISABLED_NO_COMMERCIAL_ACTION_EXECUTED`) |
| `REAL_DATA_RESEARCH` | Offline ML benchmarking, dataset profiling, feature validation, drift experiments | Registered, version-pinned, license-reviewed public/research datasets stored in isolated research schemas/buckets | Read-only research evaluation; never populates physical stock ledger or operational pricing recommendations |
| `RETAILER_INTEGRATION` | Future controlled pilot with a real retail partner | Authenticated partner ERP/POS/WMS/contract feeds with explicit DQ gates and contracts | Human-approved recommendations only until separate production authorization |

### 2. Proposed Isolated Research & ML Schema Architecture (Not Implemented Yet)

Do **not** add speculative empty migrations during Phase 3-I. When Phase 4 begins, introduce isolated schemas (e.g., `research.*` and `ml.*`) covering:

- **Dataset governance:** `dataset_registry`, `dataset_version`, `source_manifest` (immutable URI, revision, SHA-256, byte size), `dataset_license_review`, `ingestion_run`, `data_quality_report`.
- **Dataset-qualified observation tables** (keyed by `(dataset_id, dataset_version, entity_key, observation_date)` so unrelated sources can never collide):
  - `research_demand_observation` (retains raw unit type, normalization flag, censoring/stockout flag)
  - `research_market_price_observation` (currency, pack size, store/region, source quality)
  - `research_commodity_observation` (benchmark index, currency, canonical unit, release lag)
  - `research_promotion_observation` (promo mechanics, discount depth, baseline flag)
  - `research_customer_session` (anonymized intent/session features, no PII)
- **ML lifecycle & governance:** `training_run` (code SHA, dataset manifest hash, feature schema version, seed, split definition), `model_registry` (artifact checksum, operating mode, champion/challenger status, approval record), `backtest_result` (per-window metrics, baseline comparison, simplicity rule decision), `model_drift_report`.

Reuse existing deterministic utilities where compatible: `engines/demand_features.py`, `engines/forecasting/*`, `engines/commodity_market.py`, and hash-chained audit logging.

### 3. Candidate Future Datasets

| # | Dataset | Intended Agent(s) | Key Fields | Grain & Timing | Currency / UoM / Geography | Known Limitations | License / Review Status | Required Retailer Data for Calibration | Key Metrics |
|---|---|---|---|---|---|---|---|---|---|
| 1 | **FreshRetailNet-50K** (Dingdong-Inc) | Inventory / Demand Forecasting | `store_id`, `product_id`, `dt`, `sale_amount`, `stock_hour6_22_cnt`, holiday/weather/discount flags | Store-product-day (`2024-03-28`–`2024-06-25`, 90 days) | Normalized sales (fractional), anonymized stores, China fresh retail | 44.3% rows have stockout hours; no real currency or physical unit count; short 90-day span | CC BY 4.0 (attribution preserved; verify commercial terms before ops use) | Uncensored POS units, real on-hand stock, lead times, case packs, unit cost | WAPE, weekly WAPE, signed bias, flagged vs unflagged WAPE, MASE |
| 2 | **World Bank Commodity Price Data (Pink Sheet)** | Commodity Intelligence | Monthly commodity indices/prices | Commodity-month, monthly publication lag | USD, metric units (tonnes/kg/barrel), global benchmark | Low frequency (monthly), spot/benchmark lag, no supplier-specific contract pass-through | World Bank open data terms (review before operational redistribution) | Supplier contracts, pass-through clauses, FX rates, BOM exposure | Forecast MAE/RMSE, directional accuracy, lag sensitivity |
| 3 | **Open Food Facts Open Prices** | Competitive Intelligence | Product GTIN/name, price, currency, store, date, location | Crowdsourced price observation | Multi-currency, multi-country (mainly EU) | Sparse/non-random coverage, inconsistent pack normalization, crowdsourced noise | ODbL / verify current Open Prices terms | Official competitor panel, exact SKU/pack matching, store-zone mapping | Coverage rate, pack-match precision, gap stability |
| 4 | **Argentina SEPA** | Competitive Intelligence | Retailer/branch ID, product EAN, reported daily price | Retailer-branch-product-day | ARS, retail units, Argentina | High-inflation macro regime; non-UK consumer dynamics | Government open data (review reuse terms) | Target-market pricing rules, currency/inflation normalization | Price-gap persistence, matching latency, volatility |
| 5 | **AGMARKNET** | Commodity Intelligence | Mandi/market, commodity, arrival qty, min/max/modal price | Market-commodity-day | INR, quintal, India | Regional agricultural wholesale dynamics; missing/noisy entries | Government portal terms (verify automated access & redistribution) | Import/freight parity, FX, local sourcing share | WAPE, anomaly detection recall, seasonal error |
| 6 | **UCI Online Retail** | Promotion / Demand Analytics | Invoice, StockCode, Quantity, UnitPrice, InvoiceDate, Country | Transaction line item | GBP, units, UK online giftware wholesale | Not grocery; B2B bulk/returns noise; dated (2010–2011) | CC BY 4.0 (review UCI citation terms) | Current retail basket/POS data, promo calendar | Basket lift, promo ROI error, repeat-purchase calibration |
| 7 | **UCI Online Shoppers Purchasing Intention** | Customer Intent | Session behavioral counts, bounce/exit rates, month, `Revenue` | Anonymized web session | N/A (binary conversion), online retail | No SKU/price/offer exposure; static snapshot; not grocery | CC BY 4.0 (review UCI citation terms) | Real session/loyalty events, offer exposure logs, fairness constraints | PR-AUC, ROC-AUC, Brier calibration, slice parity |
| 8 | **Dominick's Finer Foods (Booth/Kilts)** | Competitive / Promo / Elasticity | UPC, store, week, price, movement, profit/margin, promo flags | Store-UPC-week | USD, physical units, US Chicago grocery | Legacy era (1989–1997); requires authorization/terms compliance | **Subject to authorization** (do not download/redistribute without approval) | Contemporary POS/promo/elasticity panel | Price-elasticity CI width, out-of-time WAPE, revenue bias |

## FreshRetailNet-50K Phase 3-I Pilot Interpretation

Reproduced on the patched `engines/forecasting/regression.py` (`copy=True` for pandas CoW):

- Sample: deterministic 1,000 complete store-product series, 4 expanding windows (62, 69, 76, 83 train days), 7 direct Ridge models/window (`alpha=10`), 28,000 total evaluated observations.
- 4-window macro-average daily WAPE:
  - Seasonal Naive: `0.41259291268033504`
  - Previous-week Mean: `0.35244680522248234`
  - Direct Ridge: `0.3500785017137011`
- Mean weekly aggregate WAPE: Previous-week Mean `~19.96%` vs Direct Ridge `~20.15%`.
- Relative daily WAPE gain of Direct Ridge vs Previous-week Mean: **0.67%** — **below the 1.0% relative simplicity threshold**.
- **Decision:** Retain **Previous-week Mean** as the simpler benchmark in this exploratory pilot. Do **not** promote Direct Ridge as a production champion.

## Non-Goals

- No dataset is merged into a single fictional retailer universe.
- No production model is registered or promoted in Phase 3-I.
- No real retailer execution is enabled.
