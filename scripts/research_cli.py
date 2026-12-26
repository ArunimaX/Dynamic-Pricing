"""Deterministic offline CLI for Phase 4-R research workflows.

Requires explicit `--operating-mode REAL_DATA_RESEARCH` BEFORE creating any files.
Never touches operational PostgreSQL tables, outbox events, eval.parquet, or production models.
"""
import argparse
from datetime import UTC, datetime
import json
from pathlib import Path

from contracts.research import (
    DataQualityReport,
    DatasetManifest,
    FirstKnownAtStatus,
    LicenseReviewStatus,
    OperatingMode,
    QuarantineReason,
)
from engines.research.catalog import (
    ResearchCatalog,
    assert_research_mode,
    file_sha256,
    manifest_sha256,
)
from engines.research.commodity_adapter import (
    build_schema_fixture_dataframe as build_comm_fixture,
    run_commodity_research,
)
from engines.research.competitive_adapter import (
    build_schema_fixture_dataframe as build_comp_fixture,
    run_competitive_research,
)
from scripts.profile_freshretail import (
    EXPECTED_BYTES,
    EXPECTED_REVISION,
    EXPECTED_SHA,
    profile_parquet,
    verify_profile_against_actual,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="UC4 Phase 4-R isolated research CLI")
    parser.add_argument(
        "--operating-mode",
        required=True,
        help="Must be explicitly set to REAL_DATA_RESEARCH before any file is created.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_reg = sub.add_parser("register-freshretail")
    p_reg.add_argument("--catalog", required=True)
    p_reg.add_argument("--input", required=True)
    p_reg.add_argument("--profile-json", default=None)

    p_cm = sub.add_parser("eval-commodity")
    p_cm.add_argument("--catalog", required=True)
    p_cm.add_argument("--mode", choices=("fixture",), default="fixture")
    p_cm.add_argument("--out", default=None)

    p_cp = sub.add_parser("eval-competitive")
    p_cp.add_argument("--catalog", required=True)
    p_cp.add_argument("--mode", choices=("fixture",), default="fixture")
    p_cp.add_argument("--out", default=None)

    args = parser.parse_args()
    # Fail closed BEFORE creating any directory or SQLite file!
    assert_research_mode(args.operating_mode)
    catalog = ResearchCatalog(Path(args.catalog))

    if args.cmd == "register-freshretail":
        pq = Path(args.input)
        if pq.name.lower() == "eval.parquet":
            raise PermissionError("FORBIDDEN: eval.parquet is closed during Phase 4 / 4-R")
        fsha, fsize = file_sha256(pq)
        if fsize != EXPECTED_BYTES or fsha != EXPECTED_SHA:
            raise ValueError(f"CONTENT_HASH_MISMATCH: size={fsize} sha={fsha}")

        # Always recompute profile from actual parquet so edited/unrelated profile JSON cannot sneak past!
        actual_prof = profile_parquet(pq, verify_pinned=True)
        if args.profile_json is not None:
            supplied_prof = json.loads(Path(args.profile_json).read_text(encoding="utf-8"))
            verify_profile_against_actual(supplied_prof, actual_prof)
        prof = actual_prof

        # Full structural gates (never rely only on duplicate count!)
        core = prof["core_profile"]
        cal = prof["calendar_completeness"]
        hourly = prof["hourly_reconciliation"]
        nulls = prof["null_counts"]
        blocking_errors = []
        if core["rows"] != 4500000 or core["series"] != 50000:
            blocking_errors.append(f"unexpected shape rows={core['rows']} series={core['series']}")
        if core["duplicate_keys"] != 0:
            blocking_errors.append(f"duplicate_keys={core['duplicate_keys']}")
        if cal["incomplete_series"] != 0:
            blocking_errors.append(f"incomplete_series={cal['incomplete_series']}")
        if any(v != 0 for v in nulls.values()):
            blocking_errors.append("nonzero null counts")
        if hourly and (
            hourly.get("sale_len_min") != 24
            or hourly.get("sale_len_max") != 24
            or hourly.get("stock_len_min") != 24
            or hourly.get("stock_len_max") != 24
            or hourly.get("sale_mismatch_gt_1e4") != 0
            or hourly.get("stock_6_22_1idx_mismatch") != 0
        ):
            blocking_errors.append(f"hourly reconciliation failed: {hourly}")
        if blocking_errors:
            raise ValueError(f"PROFILE_VALIDATION_FAILED: {'; '.join(blocking_errors)}")

        manifest = DatasetManifest(
            dataset_id="freshretailnet-50k-train",
            dataset_version="rev-c374e85975c8",
            release_revision=EXPECTED_REVISION,
            file_sha256=fsha,
            byte_size=fsize,
            source_uri="https://huggingface.co/datasets/Dingdong-Inc/FreshRetailNet-50K/resolve/c374e85975c82816c495acfa904cc55ab14a47d3/data/train.parquet",
            source_timezone="Asia/Shanghai (local store calendar day; tz-naive dt column)",
            source_time_start=str(core["first_date"])[:10],
            source_time_end=str(core["last_date"])[:10],
            first_known_at=None,
            first_known_at_status=FirstKnownAtStatus.UNKNOWN_NOT_PUBLISHED,
            acquired_at=datetime.now(UTC),
            license_reference="CC BY 4.0 (verify commercial terms prior to operational use)",
            license_review_status=LicenseReviewStatus.APPROVED_RESEARCH_ONLY,
            attribution="Dingdong-Inc, FreshRetailNet-50K, CC BY 4.0",
            entity_id_columns=("store_id", "product_id", "dt"),
            grain="store-product-day",
            unit="NORMALIZED_OBSERVED_SALES_NON_PHYSICAL",
            currency=None,
            is_physical_unit=False,
            transformation_version="frn-profile@2.0.0",
            operating_mode=OperatingMode.REAL_DATA_RESEARCH,
            source_kind="LOCAL_VERIFIED_ARCHIVE",
            quarantine_reasons=(QuarantineReason.NORMALIZED_NON_PHYSICAL_UNITS,),
        )
        qr = DataQualityReport(
            dataset_id=manifest.dataset_id,
            dataset_version=manifest.dataset_version,
            manifest_sha256=manifest_sha256(manifest),
            content_digest=fsha,
            row_count=int(core["rows"]),
            unique_key_count=int(core["rows"] - core["duplicate_keys"]),
            duplicate_key_count=int(core["duplicate_keys"]),
            null_counts={k: int(v) for k, v in nulls.items()},
            censoring_summary={
                "stockout_days_6_22": int(core["stockout_days_6_22"]),
                "true_available_zero_sales": int(core["true_available_zero_sales"]),
                "stockout_zero_sales": int(core["stockout_zero_sales"]),
                "stockout_positive_sales": int(core["stockout_positive_sales"]),
            },
            calendar_summary=cal,
            quarantine_reasons=manifest.quarantine_reasons,
            passed=True,
        )
        rec = catalog.register_dataset(
            manifest, quality_report=qr, rows_in=qr.row_count, rows_out=qr.row_count, output_sha256=fsha
        )
        print(json.dumps(rec.model_dump(mode="json"), indent=2))

    elif args.cmd == "eval-commodity":
        res = run_commodity_research(
            catalog=catalog,
            input_df=build_comm_fixture(),
            source_kind="SCHEMA_FIXTURE_NOT_LIVE_SOURCE",
            source_uri="fixture://worldbank-pink-sheet/schema-fixture-v1",
        )
        txt = json.dumps(res, indent=2)
        if args.out:
            Path(args.out).write_text(txt, encoding="utf-8")
        print(txt)

    elif args.cmd == "eval-competitive":
        res = run_competitive_research(
            catalog=catalog,
            input_df=build_comp_fixture(),
            source_kind="SCHEMA_FIXTURE_NOT_LIVE_SOURCE",
            source_uri="fixture://openfoodfacts-open-prices/schema-fixture-v1",
            as_of=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
            reference_catalog={"5000159461122": {"name": "Reference Chocolate Bar 100g"}},
        )
        txt = json.dumps(res, indent=2)
        if args.out:
            Path(args.out).write_text(txt, encoding="utf-8")
        print(txt)


if __name__ == "__main__":
    main()
