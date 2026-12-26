"""Permanent Phase 4-R regression tests covering every defect found by phase4_review.py."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
import json
import math
import sqlite3

import numpy as np
import pandas as pd
import pytest

from contracts.forecasting import ForecastMetricSummary
from contracts.research import (
    DatasetManifest,
    FirstKnownAtStatus,
    IngestionStatus,
    LicenseReviewStatus,
    OperatingMode,
    QuarantineReason,
)
from engines.forecasting.metrics import MODEL_COMPLEXITY_RANK, select_champion_model
from engines.research.catalog import (
    ResearchCatalog,
    compute_table_digest,
    safe_storage_key,
    validate_dataframe,
)
from engines.research.commodity_adapter import (
    build_schema_fixture_dataframe as build_comm_fixture,
    evaluate_commodity_series,
)
from engines.research.competitive_adapter import (
    build_schema_fixture_dataframe as build_comp_fixture,
    evaluate_competitive_observations,
)


def _manifest(file_sha: str = "a" * 64, **overrides) -> DatasetManifest:
    base = dict(
        dataset_id="p4r-ds",
        dataset_version="v1",
        release_revision="r1",
        file_sha256=file_sha,
        byte_size=64,
        source_uri="local://p4r",
        source_timezone="UTC",
        first_known_at=None,
        first_known_at_status=FirstKnownAtStatus.UNKNOWN_NOT_PUBLISHED,
        acquired_at=datetime(2026, 12, 26, tzinfo=UTC),
        license_reference="CC BY 4.0",
        license_review_status=LicenseReviewStatus.APPROVED_RESEARCH_ONLY,
        attribution="Test",
        entity_id_columns=("series_id", "dt"),
        grain="series-day",
        unit="NORM",
        is_physical_unit=False,
        transformation_version="t@2",
        operating_mode=OperatingMode.REAL_DATA_RESEARCH,
    )
    base.update(overrides)
    return DatasetManifest(**base)


def test_catalog_rejects_qty_3_then_99_and_tampered_records(tmp_path: Path):
    cat = ResearchCatalog(tmp_path / "cat")
    m = _manifest()
    d3 = pd.DataFrame({"series_id": ["a"], "dt": ["2024-04-01"], "qty": [3]})
    q3 = validate_dataframe(d3, manifest=m, required_columns=tuple(d3.columns))
    assert cat.register_dataset(m, quality_report=q3, rows_in=1, rows_out=1, output_sha256=q3.content_digest).status == IngestionStatus.REGISTERED

    # Exact replay succeeds
    r_rep = cat.register_dataset(m, quality_report=q3, rows_in=1, rows_out=1, output_sha256=q3.content_digest)
    assert r_rep.status == IngestionStatus.IDEMPOTENT_REPLAY

    # Altered content (qty 3 -> 99) MUST be rejected!
    d99 = pd.DataFrame({"series_id": ["a"], "dt": ["2024-04-01"], "qty": [99]})
    q99 = validate_dataframe(d99, manifest=m, required_columns=tuple(d99.columns))
    with pytest.raises(ValueError, match="CONTENT_HASH_MISMATCH"):
        cat.register_dataset(m, quality_report=q99, rows_in=1, rows_out=1, output_sha256=q99.content_digest)

    # Altered output_sha256 only MUST be rejected!
    with pytest.raises(ValueError, match="CONTENT_HASH_MISMATCH"):
        cat.register_dataset(m, quality_report=q3, rows_in=1, rows_out=1, output_sha256="f" * 64)

    # Mismatched report identity rejected even on first write
    m_other = _manifest(dataset_id="other-ds")
    with pytest.raises(ValueError, match="REPORT_IDENTITY_MISMATCH"):
        cat.register_dataset(m_other, quality_report=q3, rows_in=1, rows_out=1)

    # Missing quality sidecar file detected on replay
    qfile = cat.quality_dir / f"{safe_storage_key(m.dataset_id, m.dataset_version)}.json"
    qfile.unlink()
    with pytest.raises(ValueError, match="MISSING_QUALITY_FILE"):
        cat.register_dataset(m, quality_report=q3, rows_in=1, rows_out=1, output_sha256=q3.content_digest)
    # Restore sidecar, tamper SQLite row -> detected!
    qfile.write_text("{}", encoding="utf-8")
    with sqlite3.connect(str(cat.db_path)) as conn:
        conn.execute("UPDATE dataset_registration SET quality_json = '{\"tampered\":true}' WHERE dataset_id = 'p4r-ds'")
        conn.commit()
    with pytest.raises(ValueError, match="TAMPERED_CATALOG_RECORD"):
        cat.register_dataset(m, quality_report=q3, rows_in=1, rows_out=1, output_sha256=q3.content_digest)


def test_catalog_unambiguous_digest_legacy_detection_and_concurrency(tmp_path: Path):
    # Delimiter collision & float precision checks
    d_a = pd.DataFrame({"series_id": ["a|b"], "dt": ["c"], "val": [1.0000000000001]})
    d_b = pd.DataFrame({"series_id": ["a"], "dt": ["b|c"], "val": [1.0000000000002]})
    assert compute_table_digest(d_a, key_cols=("series_id", "dt")) != compute_table_digest(d_b, key_cols=("series_id", "dt"))

    # Legacy v1 JSON catalog refused silently
    leg = tmp_path / "legacy"
    (leg / "manifests").mkdir(parents=True)
    (leg / "manifests" / "old.json").write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="LEGACY_CATALOG_V1_DETECTED"):
        ResearchCatalog(leg)

    # Blocked license rejected
    cat = ResearchCatalog(tmp_path / "conc")
    m_blk = _manifest(license_review_status=LicenseReviewStatus.BLOCKED)
    q_blk = validate_dataframe(d_a, manifest=m_blk, required_columns=("series_id", "dt"))
    assert q_blk.passed is False and QuarantineReason.UNKNOWN_OR_BLOCKED_LICENSE in q_blk.quarantine_reasons

    # Concurrent exact duplicate writers -> all succeed with 1 unique registration!
    m = _manifest()
    q = validate_dataframe(d_a, manifest=m, required_columns=("series_id", "dt"))
    def worker(_):
        return cat.register_dataset(m, quality_report=q, rows_in=1, rows_out=1, output_sha256=q.content_digest).status
    with ThreadPoolExecutor(max_workers=4) as pool:
        statuses = list(pool.map(worker, range(4)))
    assert statuses.count(IngestionStatus.REGISTERED) == 1
    assert statuses.count(IngestionStatus.IDEMPOTENT_REPLAY) == 3
    assert cat.count_registrations() == 1


def test_commodity_adapter_respects_release_lag_and_revisions():
    d = build_comm_fixture()
    sid = d.series_id.iloc[0]
    sub = d[d.series_id == sid].copy()
    orig = evaluate_commodity_series(sub)[sid]
    assert orig["n_points"] == 24

    # Excessive release lag (9999 days) -> no history available at origins!
    lag_df = sub.copy()
    lag_df["release_lag_days"] = 9999
    lag_df["available_at"] = None
    lag_res = evaluate_commodity_series(lag_df)[sid]
    assert lag_res["status"] == "INSUFFICIENT_AVAILABLE_HISTORY_AT_ORIGINS"

    # Extra revision of SAME month must NOT increase n_points (24, never 25!)
    rev_df = pd.concat([sub, sub.iloc[:1].assign(source_revision="fixture-rev-2", price_value=9.99)], ignore_index=True)
    rev_res = evaluate_commodity_series(rev_df)[sid]
    assert rev_res["n_points"] == 24
    assert rev_res["n_raw_rows"] == 25

    # Order invariance
    rev_df_shuffled = rev_df.iloc[::-1].reset_index(drop=True)
    assert evaluate_commodity_series(rev_df_shuffled)[sid]["metrics"] == rev_res["metrics"]


def test_competitive_adapter_deduplicates_identical_and_rejects_conflicts():
    r = build_comp_fixture().iloc[:1].copy()
    dup = pd.concat([r, r.assign(observation_id="dup-different-id")], ignore_index=True)
    out = evaluate_competitive_observations(dup, as_of=datetime(2026, 12, 20, 12, tzinfo=UTC))
    assert out["raw_rows"] == 2
    assert out["duplicates_collapsed"] == 1
    assert out["unique_eligible_observations"] == 1

    # Duplicated pandas index safe
    dup_idx = pd.concat([r, r.assign(observation_id="dup2")])
    out2 = evaluate_competitive_observations(dup_idx, as_of=datetime(2026, 12, 20, 12, tzinfo=UTC))
    assert out2["unique_eligible_observations"] == 1

    # Conflicting price at identical (product, location, timestamp) rejected
    conflict = pd.concat([r, r.assign(observation_id="c2", price=9.99)], ignore_index=True)
    out_c = evaluate_competitive_observations(conflict, as_of=datetime(2026, 12, 20, 12, tzinfo=UTC))
    assert out_c["unique_eligible_observations"] == 0
    assert out_c["rejection_reasons"]["CONFLICTING_DUPLICATE_IDENTITY"] == 2
    assert out_c == evaluate_competitive_observations(conflict.iloc[::-1], as_of=datetime(2026, 12, 20, 12, tzinfo=UTC))
    assert not out_c["by_product_summary"]

    # Non-boolean promo flag rejected
    bad_promo = r.copy()
    bad_promo["is_promotion"] = "yes"
    out_p = evaluate_competitive_observations(bad_promo, as_of=datetime(2026, 12, 20, 12, tzinfo=UTC))
    assert out_p["rejection_reasons"]["NON_BOOLEAN_PROMOTION_FLAG"] == 1


def test_metrics_selector_nullable_mae_invalid_tol_and_explicit_ranks():
    rows = [
        ForecastMetricSummary(model_id="ses", horizon_days=7, n_obs=100, wape=0.3597, mae=None, bias=None, availability_rate=1.0),
        ForecastMetricSummary(model_id="ridge_stockout_hist", horizon_days=7, n_obs=100, wape=0.3562, mae=None, bias=None, availability_rate=1.0),
    ]
    winner, rationale = select_champion_model(rows, tie_rel_tol=0.01)
    assert winner == "ses"
    assert "mae=N/A" in rationale and "bias=N/A" in rationale

    for bad_tol in (math.nan, math.inf, -math.inf, -0.01):
        with pytest.raises(ValueError, match="finite"):
            select_champion_model(rows, tie_rel_tol=bad_tol)

    for k in ("last_week_mean", "ridge_direct", "ridge_avail_only", "ridge_stockout_hist"):
        assert k in MODEL_COMPLEXITY_RANK


def test_benchmark_helpers_importable_without_duckdb_and_qr_84_checks():
    from scripts import freshretail_benchmark as b

    rng = np.random.default_rng(7)
    y = rng.random((19, 90))
    o = rng.integers(0, 3, y.shape)
    largest = 0.0
    for split in (62, 69, 76, 83):
        for h in range(1, 8):
            for so, avail in ((False, False), (True, False), (False, True)):
                m, s, w, intercept, n = b.fit_streaming_qr_ridge(
                    y, o, split=split, h=h, include_stockout=so, avail_only_targets=avail, batch_size=4
                )
                X, Y = [], []
                for a, d in zip(y, o):
                    for t in range(28, split - h + 1):
                        if avail and d[t + h - 1]:
                            continue
                        row = [a[t - k] for k in (1, 2, 3, 7, 14, 21, 28)] + [a[t - k : t].mean() for k in (7, 14, 28)]
                        if so:
                            row.extend([float(d[t - 1] > 0), d[t - 1], d[t - 7 : t].mean(), (d[t - 28 : t] > 0).mean()])
                        X.append(row)
                        Y.append(a[t + h - 1])
                Xa = np.array(X)
                Ya = np.array(Y)
                sd = Xa.std(0)
                z = (Xa - Xa.mean(0)) / np.where(sd > 1e-12, sd, 1.0)
                direct = np.linalg.lstsq(
                    np.vstack([z, np.sqrt(10.0) * np.eye(len(w))]),
                    np.r_[Ya - Ya.mean(), np.zeros(len(w))],
                    rcond=None,
                )[0]
                largest = max(largest, float(np.max(np.abs(direct - w))))
                assert n == len(Ya) and abs(intercept - Ya.mean()) < 1e-12 and largest < 1e-10
                yy = y.copy()
                oo = o.copy()
                yy[:, split:] = 999.0
                oo[:, split:] = 999
                for p1, q1 in zip((m, s, w, intercept, n), b.fit_streaming_qr_ridge(yy, oo, split=split, h=h, include_stockout=so, avail_only_targets=avail, batch_size=4)):
                    np.testing.assert_array_equal(p1, q1)
                np.testing.assert_array_equal(
                    b.predict_streaming_ridge(y, o, split=split, feat_mean=m, feat_std=s, w=w, intercept=intercept, include_stockout=so),
                    b.predict_streaming_ridge(yy, oo, split=split, feat_mean=m, feat_std=s, w=w, intercept=intercept, include_stockout=so),
                )


def test_quality_sidecar_modified(tmp_path):
    cat = ResearchCatalog(tmp_path)
    m = _manifest()
    d = pd.DataFrame({"series_id":["a"],"dt":["2024-04-01"],"qty":[3]})
    q = validate_dataframe(d, manifest=m, required_columns=tuple(d.columns))
    cat.register_dataset(m, quality_report=q, rows_in=1, rows_out=1)
    next(cat.quality_dir.glob("*.json")).write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="TAMPERED_CATALOG_RECORD"):
        cat.register_dataset(m, quality_report=q, rows_in=1, rows_out=1)


def test_midmonth_revision_and_explicit_late_availability():
    d = build_comm_fixture()
    sid = d.series_id.iloc[0]
    d = d[d.series_id == sid]
    changed = d.iloc[:1].assign(period_month="2024-01-15", available_at="2024-01-20", source_revision="revision2")
    assert evaluate_commodity_series(pd.concat([d, changed]))[sid]["n_points"] == 24
    result = evaluate_commodity_series(d.assign(available_at="2050-01-01"))[sid]
    assert result["status"] == "INSUFFICIENT_AVAILABLE_HISTORY_AT_ORIGINS"


def test_zero_reference_bootstrap():
    from scripts.freshretail_benchmark import paired_equal_fold_and_pooled_bootstrap as boot
    a = np.ones((4, 3))
    out = boot(a, a*0, a, n_boot=8)
    assert out["undefined_relative_replicates"] == 8
    assert out["equal_fold"]["obs_rel_improvement"] is None
    assert out["equal_fold"]["obs_delta_cand_minus_ref"] == 1
    with pytest.raises(ValueError, match="UNDEFINED_FOLD_WAPE"):
        boot(a, a, a*0)


def test_summary_corruption_and_array_corruption(tmp_path):
    import json
    from scripts.freshretail_benchmark import _write_checkpoint, _read_checkpoint
    path = tmp_path / "fold.meta.json"
    _write_checkpoint(path, {}, {"wape": .2}, {"values": np.arange(5)})
    meta, arr = _read_checkpoint(path, {})
    np.testing.assert_array_equal(arr["values"], np.arange(5))
    original = path.read_bytes()
    path.write_bytes(original.replace(b"0.2", b"0.9"))
    with pytest.raises(ValueError, match="CORRUPT_CHECKPOINT"):
        _read_checkpoint(path, {})
    path.write_bytes(original)
    (tmp_path / (meta["arrays_sha256"] + ".npz")).write_bytes(b"broken")
    with pytest.raises(ValueError, match="CORRUPT_CHECKPOINT"):
        _read_checkpoint(path, {})
