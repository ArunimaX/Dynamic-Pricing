# ADR: Phase 2C-1 — Demand Dataset Engineering & Temporal Feature Pipeline

- **Status:** Verified & ready for publication on `Promothesh/mvp1` (no model training in Phase 2C-1)
- **Date:** 2026-12-24
- **Interim Owner:** `Promothesh Chatterjee`

## 1. Architecture
Clean separation across:
1. `contracts/demand.py` — strict immutable Pydantic v2 contracts (`ObservationQuality`, `DemandObservation`, `DemandFeatureSpec`, `TemporalSplitDefinition`, `DemandDatasetManifest`).
2. `engines/demand_observations.py` — pure stockout-aware classification & deterministic calendar expansion (never zero-fills missing dates or fabricates lost demand).
3. `engines/demand_features.py` — pure vectorized, point-in-time-correct feature engineering (`demand-features@1.1.0`, calendar-gap-safe contiguous reindexing, fail-closed `APPROVED_FEATURE_GROUPS` allowlist of **71** registered predictors, `evaluate_training_readiness()`, leak-free `generate_temporal_splits()`).
4. `engines/demand_validation.py` — fast streaming column-wise canonical SHA-256 fingerprinting (`demand-pipeline@1.1.0`, `4.119s` → `0.085s` median on `43,800×79`), duplicate-key rejection, `±inf` rejection, `-0.0` normalization.
5. `infra/demand_store.py` — read-only `REPEATABLE READ` PostgreSQL extraction adapter with deterministic `world_version` filtering and pre-aggregated competitor unit prices.
6. `mockworld/demand_evaluation.py` — independent 730-day synthetic evaluation world (`20×3×730 = 43,800` rows) isolating hidden latent demand from operational features.

## 2. Canonical Pristine Reference Fingerprints (`w1-44d77103e6`, `as_of=2026-11-29`)
Verified identical across two independent Python processes on a fresh disposable PostgreSQL 16 instance:
- `source_fingerprint`: `261c74394588a1aabd47ffd490753e1f9905e74079e7295b57b6f30adf6da61d`
- `feature_config_fingerprint`: `9b6eda464d0100fe8be6b33799360ed1e23e8331a0cebc8c873697d3b2a1c56b`
- `output_fingerprint`: `cb9119d125d6b3e136071cc60e6120a2516c96ed928af8c87d82308256630957`
- `quality_counts`: `{"OBSERVED_AVAILABLE": 3356, "ZERO_SALES_AVAILABLE": 4}` (`0` missing, `0` potentially censored)
- Note: A deliberately modified snapshot (1 deleted stock row) produces a distinct fingerprint and `MISSING_STOCK: 1`.
- Note: `demand-pipeline@1.1.0` uses a streaming column-wise SHA-256 format and is intentionally NOT backward-compatible with `1.0.0` JSON-row fingerprints.

## 3. Verification Summary (Phase 2C-1P)
- **Full uninterrupted suite:** `304 passed, 0 failed, 0 skipped` (`engines/` `95%` branch coverage; `competitive.py` `100%`; targeted demand modules `94%`).
- **Predictor governance:** Fail-closed affirmative registry (`79` total columns = `5` identifier + `2` target metadata + `1` provenance + `71` approved predictors + `0` forbidden/unknown).
- **Synthetic stockout classification (`eval-demand-v1-s42-d730`, `43,800` rows):** `TP=516, FP=31, TN=43,253, FN=0`, `precision=0.9433`, `recall=1.0`, `F1=0.9708`, exact conservation `879,781 = 871,768 + 8,013`.
- **Database isolation:** Destructive integration tests restore exact baseline rows in `try ... finally`; post-test pristine fingerprints verified identical (`missing=0, stock=3360`).

## 4. Key Conventions & Assumptions
- **Forecast origin convention:** At end of business date `T`, historical features use strictly `<= T` to forecast `T+H`. `lag_1` equals `T`. Future target dates supply calendar features only.
- **Knowledge cutoff assumption:** `ASSUMPTION` — v1 `facts.*` tables lack ingestion timestamps; business-date `T` facts are assumed available at end of `T`.
- **Stockout censoring:** Positive sales with zero closing stock is classified **`POTENTIALLY_CENSORED`** (never `CONFIRMED_CENSORED` without intraday or truth evidence).
- **Reference world preserved:** `w1-44d77103e6` (56 days, 3,360 rows, 67,745 units) is completely unchanged.

## 5. Known Limitations
- Synthetic data dependency; 56-day reference history yields `0` eligible supervised folds for `H=28d` and `1` for `H=14d`.
- No live retailer promotion flags, historical ingestion timestamps, or empirical elasticity calibration.
- `FN=0` in the synthetic evaluation world reflects absence of intraday stockouts followed by intraday replenishment.
- Model training & evaluation are deferred to Phase 2C-2+.
