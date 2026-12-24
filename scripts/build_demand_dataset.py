"""Build deterministic demand dataset, feature frame, and manifest (Phase 2C-1).

Usage:
    python -m scripts.build_demand_dataset --source reference --as-of 2026-11-29 --out-dir tmp_out
    python -m scripts.build_demand_dataset --source evaluation --seed 42 --days 730 --out-dir tmp_out
"""
import argparse
from datetime import date
import json
from pathlib import Path

from contracts.demand import DemandEvidenceOrigin
from engines.demand_features import build_feature_frame, generate_temporal_splits, load_feature_spec
from engines.demand_observations import build_daily_panel
from engines.demand_validation import build_manifest, validate_observations
from infra.db import get_engine
from infra.demand_store import extract_reference_demand_rows
from infra.settings import get_settings
from mockworld.demand_evaluation import generate_evaluation_world


def main() -> None:
    ap = argparse.ArgumentParser(description="Build reproducible demand dataset and temporal features.")
    ap.add_argument("--source", choices=("reference", "evaluation"), required=True)
    ap.add_argument("--as-of", type=date.fromisoformat, default=None)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--days", type=int, default=730)
    ap.add_argument("--horizon", type=int, default=1)
    ap.add_argument("--out-dir", type=Path, required=True)
    args = ap.parse_args()

    spec = load_feature_spec()
    if args.source == "reference":
        raw_rows, wv, resolved_as_of = extract_reference_demand_rows(
            get_engine(get_settings().database_url), as_of_date=args.as_of
        )
        if resolved_as_of is None:
            raise SystemExit("No reference sales data found. Run: python -m mockworld.load")
        obs, dup_errors = build_daily_panel(
            raw_rows, world_version=wv, evidence_origin=DemandEvidenceOrigin.SYNTHETIC_OBSERVATION
        )
        ds_type = "REFERENCE"
        seed = None
        ds_id = f"demand-ref-{wv}-{resolved_as_of.isoformat()}"
    else:
        raw_rows, _truth, wv = generate_evaluation_world(seed=args.seed, days=args.days)
        resolved_as_of = max(r["business_date"] for r in raw_rows)
        obs, dup_errors = build_daily_panel(
            raw_rows, world_version=wv, evidence_origin=DemandEvidenceOrigin.SYNTHETIC_OBSERVATION
        )
        ds_type = "EVALUATION"
        seed = args.seed
        ds_id = f"demand-eval-s{args.seed}-d{args.days}"

    report = validate_observations(obs, extra_errors=dup_errors)
    feat = build_feature_frame(obs, spec=spec, horizon_days=args.horizon, origin_cutoff=resolved_as_of)
    dates = [o.business_date for o in obs]
    splits = generate_temporal_splits(
        date_start=min(dates), date_end=max(dates), mode="expanding", horizon_days=args.horizon, min_train_days=28
    ) if dates else []

    manifest = build_manifest(
        dataset_id=ds_id,
        source_world_version=wv,
        dataset_type=ds_type,
        spec=spec,
        observations=obs,
        feature_frame=feat,
        report=report,
        as_of_date=resolved_as_of,
        splits=splits,
        seed=seed,
    )

    args.out_dir.mkdir(parents=True, exist_ok=True)
    feat.to_csv(args.out_dir / "features.csv", index=False)
    (args.out_dir / "manifest.json").write_text(
        json.dumps(manifest.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({
        "dataset_id": manifest.dataset_id,
        "series": manifest.series_count,
        "input_rows": manifest.input_row_count,
        "output_rows": manifest.output_row_count,
        "features": manifest.feature_count,
        "output_fingerprint": manifest.output_fingerprint,
    }, sort_keys=True))


if __name__ == "__main__":
    main()
