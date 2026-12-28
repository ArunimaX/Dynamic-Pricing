"""Unit tests for Phase 4 isolated research pipeline, catalog validation, replay, and adapters.
Zero network calls, zero downloads, zero operational DB writes.
"""
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from contracts.research import (
    DatasetManifest,
    FirstKnownAtStatus,
    IngestionStatus,
    LicenseReviewStatus,
    ModelRunRecord,
    OperatingMode,
    QuarantineReason,
)
from engines.research.catalog import (
    ResearchCatalog,
    assert_research_mode,
    compute_table_digest,
    validate_dataframe,
)
from engines.research.commodity_adapter import (
    build_schema_fixture_dataframe as build_comm_fixture,
    evaluate_commodity_series,
    run_commodity_research,
)
from engines.research.competitive_adapter import (
    build_schema_fixture_dataframe as build_comp_fixture,
    evaluate_competitive_observations,
    run_competitive_research,
)


def _sample_manifest(file_sha: str = "a" * 64, **overrides) -> DatasetManifest:
    base = dict(
        dataset_id="test-ds",
        dataset_version="v1",
        release_revision="rev1",
        file_sha256=file_sha,
        byte_size=128,
        source_uri="local://test.parquet",
        source_timezone="UTC",
        first_known_at=None,
        first_known_at_status=FirstKnownAtStatus.UNKNOWN_NOT_PUBLISHED,
        acquired_at=datetime(2026, 12, 26, tzinfo=UTC),
        license_reference="CC BY 4.0",
        license_review_status=LicenseReviewStatus.APPROVED_RESEARCH_ONLY,
        attribution="Test attribution",
        entity_id_columns=("series_id", "dt"),
        grain="series-day",
        unit="NORMALIZED_UNIT",
        is_physical_unit=False,
        transformation_version="t@1",
        operating_mode=OperatingMode.REAL_DATA_RESEARCH,
    )
    base.update(overrides)
    return DatasetManifest(**base)


def test_operating_mode_fails_closed():
    assert assert_research_mode(OperatingMode.REAL_DATA_RESEARCH) == OperatingMode.REAL_DATA_RESEARCH
    with pytest.raises(PermissionError, match="RETAILER_INTEGRATION"):
        assert_research_mode(OperatingMode.RETAILER_INTEGRATION)
    with pytest.raises(PermissionError, match="REAL_DATA_RESEARCH"):
        assert_research_mode(OperatingMode.SYNTHETIC_DEMO)
    with pytest.raises(ValueError, match="UNKNOWN_OPERATING_MODE"):
        assert_research_mode("BAD_MODE")
    with pytest.raises(ValueError, match="do not fabricate"):
        _sample_manifest(first_known_at=datetime(2026, 1, 1, tzinfo=UTC), first_known_at_status=FirstKnownAtStatus.UNKNOWN_NOT_PUBLISHED)


def test_order_independent_digest_and_validation_rejects_bad_data():
    df1 = pd.DataFrame({"series_id": ["B", "A"], "dt": ["2026-01-01", "2026-01-01"], "val": [2.0, 1.0], "unit": ["KG", "KG"]})
    df2 = df1.iloc[::-1].reset_index(drop=True)
    assert compute_table_digest(df1, key_cols=("series_id", "dt")) == compute_table_digest(df2, key_cols=("series_id", "dt"))

    m = _sample_manifest()
    # Missing required column
    q_miss = validate_dataframe(df1.drop(columns=["val"]), manifest=m, required_columns=("series_id", "dt", "val"))
    assert q_miss.passed is False and QuarantineReason.MISSING_REQUIRED_COLUMNS in q_miss.quarantine_reasons

    # Duplicate composite keys
    df_dup = pd.concat([df1, df1.iloc[[0]]], ignore_index=True)
    q_dup = validate_dataframe(df_dup, manifest=m, required_columns=("series_id", "dt", "val"))
    assert q_dup.passed is False and QuarantineReason.DUPLICATE_COMPOSITE_KEYS in q_dup.quarantine_reasons

    # Invalid timestamp
    df_ts = df1.copy()
    df_ts.loc[0, "dt"] = "not-a-date"
    q_ts = validate_dataframe(df_ts, manifest=m, required_columns=("series_id", "dt", "val"), timestamp_columns=("dt",))
    assert q_ts.passed is False and QuarantineReason.INVALID_TIMESTAMP in q_ts.quarantine_reasons

    # Non-finite value
    df_nf = df1.copy()
    df_nf.loc[0, "val"] = np.inf
    q_nf = validate_dataframe(df_nf, manifest=m, required_columns=("series_id", "dt", "val"), numeric_columns=("val",))
    assert q_nf.passed is False and QuarantineReason.NON_FINITE_VALUE in q_nf.quarantine_reasons

    # Incompatible unit
    df_u = df1.copy()
    df_u.loc[0, "unit"] = "LB"
    q_u = validate_dataframe(df_u, manifest=m, required_columns=("series_id", "dt", "val", "unit"), expected_unit="KG", unit_column="unit")
    assert q_u.passed is False and QuarantineReason.INCOMPATIBLE_UNIT in q_u.quarantine_reasons


def test_catalog_idempotent_replay_hash_mismatch_and_quarantine(tmp_path: Path):
    cat = ResearchCatalog(tmp_path / "catalog")
    df = pd.DataFrame({"series_id": ["A"], "dt": ["2026-01-01"], "val": [1.0]})
    m1 = _sample_manifest(file_sha="1" * 64)
    qr1 = validate_dataframe(df, manifest=m1, required_columns=("series_id", "dt", "val"))
    r1 = cat.register_dataset(m1, quality_report=qr1, rows_in=1, rows_out=1)
    assert r1.status == IngestionStatus.REGISTERED

    # Exact replay (even with later acquired_at wall-clock timestamp) creates no duplicate
    m_replay = _sample_manifest(file_sha="1" * 64, acquired_at=datetime(2026, 12, 27, tzinfo=UTC))
    qr_replay = validate_dataframe(df, manifest=m_replay, required_columns=("series_id", "dt", "val"))
    r2 = cat.register_dataset(m_replay, quality_report=qr_replay, rows_in=1, rows_out=1)
    assert r2.status == IngestionStatus.IDEMPOTENT_REPLAY
    assert r2.run_id == r1.run_id
    assert cat.count_registrations() == 1

    # Changed content under same (dataset_id, dataset_version) fails closed
    m_changed = _sample_manifest(file_sha="2" * 64)
    qr_changed = validate_dataframe(df, manifest=m_changed, required_columns=("series_id", "dt", "val"))
    with pytest.raises(ValueError, match="CONTENT_HASH_MISMATCH"):
        cat.register_dataset(m_changed, quality_report=qr_changed, rows_in=1, rows_out=1)

    # Checkpoint save/load
    cat.save_checkpoint("job-1", {"completed_batches": [0, 1]})
    assert cat.load_checkpoint("job-1") == {"completed_batches": [0, 1]}

    # Model run record enforces research-only non-promoted status
    mr = ModelRunRecord(
        run_id="run-1",
        dataset_id="test-ds",
        dataset_version="v1",
        manifest_sha256="1" * 64,
        model_id="last_week_mean",
        model_version="1.0",
        feature_version="f@1",
        feature_allowlist=("lag_1",),
        target_definition="normalized observed sales",
        split_definition={"folds": [62, 69, 76, 83]},
        metrics={"wape": 0.35},
        code_sha="0" * 40,
        created_at=datetime(2026, 12, 26, tzinfo=UTC),
    )
    assert mr.is_production_eligible is False
    assert mr.promotion_status == "RESEARCH_ONLY_NOT_PROMOTED"
    assert cat.save_model_run(mr).exists()


def test_commodity_and_competitive_adapters_use_explicit_fixture_labels(tmp_path: Path):
    cat = ResearchCatalog(tmp_path / "catalog")
    cm_res = run_commodity_research(
        catalog=cat,
        input_df=build_comm_fixture(),
        source_kind="SCHEMA_FIXTURE_NOT_LIVE_SOURCE",
        source_uri="fixture://wb",
    )
    assert cm_res["quality_passed"] is True
    assert "SCHEMA_FIXTURE_NOT_LIVE_SOURCE" in cm_res["warnings"]
    assert cm_res["series_evaluations"]["FIXTURE_COCOA_USD_KG"]["metrics"]["last_observed"]["n_eval"] == 12

    cp_res = run_competitive_research(
        catalog=cat,
        input_df=build_comp_fixture(),
        source_kind="SCHEMA_FIXTURE_NOT_LIVE_SOURCE",
        source_uri="fixture://off",
        as_of=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
        reference_catalog={"5000159461122": {"name": "Ref"}},
    )
    assert cp_res["quality_passed"] is True
    ev = cp_res["evaluation"]
    assert ev["comparable_observations"] == 2
    assert ev["rejection_reasons"]["STALE_OBSERVATION"] == 1
    assert ev["rejection_reasons"]["CURRENCY_MISMATCH"] == 1
    assert ev["rejection_reasons"]["PACK_UNIT_MISMATCH"] == 1
    assert ev["rejection_reasons"]["UNMATCHED_PRODUCT_CODE"] == 1
    assert ev["executable_price_actions_generated"] == 0
    assert ev["market_share_inferred"] is False
    assert ev["causal_elasticity_inferred"] is False
