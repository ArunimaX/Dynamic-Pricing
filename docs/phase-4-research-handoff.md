# Phase 4 Model Evaluation & Frontend Research Handoff

Read-only handoff specification for **Indrani** (`Indrani/mvp1`) and reviewers. Existing 50 operational FastAPI routes remain **100% backward compatible**; no speculative UI changes or public training endpoints were added in Phase 4.

## Reproducible Offline Commands

```powershell
# 1. Profile FreshRetailNet-50K train.parquet (NEVER touches eval.parquet)
& $researchPy C:\Users\PromotheshChatterjee\Documents\UC4-Phase4-Work\scripts\profile_freshretail.py

# 2. Register in isolated catalog + verify exact idempotent replay
$env:PYTHONPATH = (Get-Location).Path
python -m scripts.research_cli register-freshretail --catalog <catalog_dir> --input <train.parquet> --profile-json <profile.json>

# 3. Commodity & competitive schema-fixture adapter reports
python -m scripts.research_cli eval-commodity --catalog <catalog_dir> --mode fixture --out <out.json>
python -m scripts.research_cli eval-competitive --catalog <catalog_dir> --mode fixture --out <out.json>

# 4. Full 50,000-series streaming FreshRetailNet-50K benchmark (research-venv, DuckDB 2.0.1)
& $researchPy scripts\freshretail_benchmark.py
```

## Research Artifact Contract (For Future Cockpit Read-Only Views)

All Phase 4 outputs are **local versioned JSON exports** under `REAL_DATA_RESEARCH`, `is_production_eligible: false`, `promotion_status: "RESEARCH_ONLY_NOT_PROMOTED"`, `execution_status: "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED"`.

| Field | Type | Unit / Semantics | Classification | Missing / Null State |
|---|---|---|---|---|
| `operating_mode` | enum | `SYNTHETIC_DEMO` / `REAL_DATA_RESEARCH` / `RETAILER_INTEGRATION` (unavailable) | Governance | Required (never null) |
| `dataset_id` / `dataset_version` | string | Qualified source identity | Provenance | Required |
| `manifest_sha256` | hex64 | Deterministic hash of immutable metadata (excludes volatile `acquired_at`) | Provenance | Required |
| `file_sha256` | hex64 | Exact SHA-256 of pinned raw file | Provenance | Required |
| `first_known_at` / `first_known_at_status` | ISO \| null / enum | `KNOWN_EXPLICIT` / `UNKNOWN_NOT_PUBLISHED` / `INFERRED_PUBLICATION_LAG` | Temporal | `null` when unknown (never fabricated) |
| `target` | string | Normalized observed sales incl. censored periods (NOT physical units, NOT latent demand) | Research | Required |
| `quarantine_reasons` | array\<enum\> | e.g., `NORMALIZED_NON_PHYSICAL_UNITS`, `SCHEMA_FIXTURE_ONLY` | DQ | Empty array `[]` if none |
| `calibration_past_oos_residuals` | object | Past-fold OOS residual P10–P90 intervals; fold 0 is `INSUFFICIENT_PAST_OOS_RESIDUALS` | Probabilistic | Explicit status string |
| `paired_series_bootstrap` | object | 1,000 series-level resamples (seed 42), delta WAPE vs `last_week_mean` with 95% CI | Uncertainty | Required |

## Example Sanitized Research Record

```json
{
  "dataset_id": "freshretailnet-50k-train",
  "dataset_version": "rev-c374e85975c8",
  "manifest_sha256": "dd07e33989abfe128e46db305707ddb3e0327237a01c77732d8d3cf19b714395",
  "operating_mode": "REAL_DATA_RESEARCH",
  "status": "IDEMPOTENT_REPLAY",
  "quarantine_reasons": ["NORMALIZED_NON_PHYSICAL_UNITS"],
  "is_production_eligible": false,
  "promotion_status": "RESEARCH_ONLY_NOT_PROMOTED",
  "execution_status": "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED"
}
```

## Error Codes (Offline CLI / Catalog)

- `PermissionError`: `RETAILER_INTEGRATION is unavailable in Phase 4` or non-`REAL_DATA_RESEARCH` mode supplied.
- `ValueError("CONTENT_HASH_MISMATCH")`: Changed content submitted under an existing `(dataset_id, dataset_version)`.
- `ValueError("DATASET_QUARANTINED")`: Missing required columns, duplicate composite keys, invalid timestamps, non-finite values, incompatible units, or blocked license.
- No HTTP endpoints were changed; operational API error semantics (`403`, `404`, `409`, `422`) remain unchanged.
