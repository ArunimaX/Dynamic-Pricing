"""Read-only technical profiling report for demand datasets (Phase 2C-1).

Usage:
    python -m scripts.profile_demand_dataset --source reference --as-of 2026-11-29
    python -m scripts.profile_demand_dataset --source evaluation --seed 42 --days 730
"""
import argparse
from datetime import date
import json

from contracts.demand import DemandEvidenceOrigin
from engines.demand_features import build_feature_frame, generate_temporal_splits, load_feature_spec
from engines.demand_observations import build_daily_panel
from engines.demand_validation import build_manifest, validate_observations
from infra.db import get_engine
from infra.demand_store import extract_reference_demand_rows
from infra.settings import get_settings
from mockworld.demand_evaluation import generate_evaluation_world


def main() -> None:
    ap = argparse.ArgumentParser(description="Profile reference or evaluation demand dataset.")
    ap.add_argument("--source", choices=("reference", "evaluation"), required=True)
    ap.add_argument("--as-of", type=date.fromisoformat, default=None)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--days", type=int, default=730)
    args = ap.parse_args()

    spec = load_feature_spec()
    if args.source == "reference":
        raw_rows, wv, resolved = extract_reference_demand_rows(
            get_engine(get_settings().database_url), as_of_date=args.as_of
        )
        if resolved is None:
            raise SystemExit("No reference sales data found.")
        ds_type = "REFERENCE"
        seed = None
    else:
        raw_rows, _truth, wv = generate_evaluation_world(seed=args.seed, days=args.days)
        resolved = max(r["business_date"] for r in raw_rows)
        ds_type = "EVALUATION"
        seed = args.seed

    obs, dup_errors = build_daily_panel(
        raw_rows, world_version=wv, evidence_origin=DemandEvidenceOrigin.SYNTHETIC_OBSERVATION
    )
    report = validate_observations(obs, extra_errors=dup_errors)
    feat = build_feature_frame(obs, spec=spec, horizon_days=1, origin_cutoff=resolved)
    dates = [o.business_date for o in obs]
    splits = {
        f"{h}d": len([s for s in generate_temporal_splits(date_start=min(dates), date_end=max(dates), horizon_days=h) if s.status == "OK"])
        for h in spec.horizons
    } if dates else {}
    manifest = build_manifest(
        dataset_id=f"profile-{args.source}-{wv}",
        source_world_version=wv,
        dataset_type=ds_type,
        spec=spec,
        observations=obs,
        feature_frame=feat,
        report=report,
        as_of_date=resolved,
        seed=seed,
    )
    print(json.dumps({
        "dataset_id": manifest.dataset_id,
        "world_version": wv,
        "date_range": [str(manifest.date_start), str(manifest.date_end)],
        "series": manifest.series_count,
        "total_observations": report.total_observations,
        "eligible_observations": report.eligible_count,
        "potentially_censored": report.potentially_censored_count,
        "missing": report.missing_count,
        "quality_counts": report.quality_counts,
        "feature_count": manifest.feature_count,
        "fold_counts_by_horizon": splits,
        "source_fingerprint": manifest.source_fingerprint,
        "output_fingerprint": manifest.output_fingerprint,
    }, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
