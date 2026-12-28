"""Unit tests for scripts.evaluate_unseen_once (Phase 4-V).

Runs completely offline with zero downloads and zero DuckDB dependency.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import numpy as np
import pytest

from scripts.evaluate_unseen_once import (
    CANDIDATE_ORDER,
    _align_and_join_targets,
    _atomic_claim_attempt,
    compute_pure_metrics,
    score_from_arrays,
    validate_panel_integrity,
    verify_independent_guard,
)


def _mini_panel(S: int = 3, days: int = 4):
    s = np.repeat(np.array([10, 20, 30][:S]), days)
    p = np.repeat(np.array([101, 102, 103][:S]), days)
    d = np.tile(np.array(["2024-03-28", "2024-03-29", "2024-03-30", "2024-03-31"][:days], dtype="datetime64[D]"), S)
    y = np.full(S * days, 1.5, dtype=np.float64)
    o = np.zeros(S * days, dtype=np.int32)
    return s, p, d, y, o


def test_panel_integrity_catches_missing_date_in_last_series() -> None:
    s, p, d, y, o = _mini_panel(3, 4)
    # Break date in the LAST series (index -1)
    d[-1] = np.datetime64("2024-04-05", "D")
    with pytest.raises(ValueError, match="CALENDAR_MISMATCH_AT_SERIES_2"):
        validate_panel_integrity(s, p, d, y, o, expected_series=3, expected_days=4, expected_start_date="2024-03-28", expected_end_date="2024-03-31")


def test_panel_integrity_catches_null_ids_nonfinite_and_duplicate_pairs() -> None:
    s, p, d, y, o = _mini_panel(2, 2)
    s_obj = s.astype(object)
    s_obj[0] = None
    with pytest.raises(ValueError, match="NULL_ID"):
        validate_panel_integrity(s_obj, p, d, y, o, expected_series=2, expected_days=2, expected_start_date="2024-03-28", expected_end_date="2024-03-29")

    s, p, d, y, o = _mini_panel(2, 2)
    y[2] = np.nan
    with pytest.raises(ValueError, match="NON_FINITE_OR_NEGATIVE_SALES"):
        validate_panel_integrity(s, p, d, y, o, expected_series=2, expected_days=2, expected_start_date="2024-03-28", expected_end_date="2024-03-29")

    s, p, d, y, o = _mini_panel(2, 2)
    s[2:] = s[:2]
    p[2:] = p[:2]
    with pytest.raises(ValueError, match="DUPLICATE_SERIES_PAIR"):
        validate_panel_integrity(s, p, d, y, o, expected_series=2, expected_days=2, expected_start_date="2024-03-28", expected_end_date="2024-03-29")


def test_panel_integrity_catches_misordered_and_extra_history() -> None:
    s, p, d, y, o = _mini_panel(2, 2)
    d_swap = d.copy()
    d_swap[0], d_swap[1] = d_swap[1], d_swap[0]
    with pytest.raises(ValueError, match="CALENDAR_MISMATCH"):
        validate_panel_integrity(s, p, d_swap, y, o, expected_series=2, expected_days=2, expected_start_date="2024-03-28", expected_end_date="2024-03-29")

    with pytest.raises(ValueError, match="PANEL_ROW_COUNT_MISMATCH"):
        validate_panel_integrity(s, p, d, y, o, expected_series=2, expected_days=3, expected_start_date="2024-03-28", expected_end_date="2024-03-30")


def test_key_join_reports_missing_unseen_duplicate_and_out_of_period() -> None:
    ps = np.array([1, 2])
    pp = np.array([10, 20])
    td = ("2024-06-26", "2024-06-27")
    ts = np.array([1, 1, 99, 1, 2])
    tp = np.array([10, 10, 999, 10, 20])
    tdt = np.array(["2024-06-26", "2024-06-26", "2024-06-26", "2024-07-10", "2024-06-26"])
    ty = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
    to = np.array([0, 0, 0, 0, 1])
    res = _align_and_join_targets(ps, pp, td, ts, tp, tdt, ty, to)
    assert res["matched_count"] == 2
    assert res["missing_count"] == 2
    assert res["duplicate_count"] == 1
    assert res["unseen_count"] == 1
    assert res["out_of_period_count"] == 1


def test_zero_denominator_returns_none_with_reason() -> None:
    pred = np.ones((2, 3), dtype=np.float64)
    actual = np.zeros((2, 3), dtype=np.float64)
    stockout = np.zeros((2, 3), dtype=bool)
    m = compute_pure_metrics(pred, actual, stockout)
    assert m["wape"] is None
    assert m["signed_bias"] is None
    assert m["weekly_wape"] is None
    assert "ZERO_DENOMINATOR" in m["undefined_reasons"]


def test_atomic_claim_blocks_duplicate_attempt(tmp_path: Path) -> None:
    claim = tmp_path / "attempt.claim.json"
    _atomic_claim_attempt(claim, {"state": "CLAIMED"})
    with pytest.raises(RuntimeError, match="DUPLICATE_OR_CONCURRENT_EVALUATION_CLAIMED"):
        _atomic_claim_attempt(claim, {"state": "CLAIMED"})


def test_guard_rejects_tampered_script(tmp_path: Path) -> None:
    fake = tmp_path / "verify_uc4_freeze.py"
    fake.write_text("# tampered\n", encoding="utf-8")
    with pytest.raises(ValueError, match="GUARD_SCRIPT_SHA_MISMATCH"):
        verify_independent_guard(fake, Path("."))


def test_score_from_arrays_is_pure_and_deterministic() -> None:
    S = 4
    manifest = {
        "dataset_id": "test",
        "dataset_revision": "rev",
        "target_dates": [f"2024-06-{26 + i}" for i in range(5)] + ["2024-07-01", "2024-07-02"],
        "bootstrap_recipe": {"repetitions": 50, "random_seed": 42},
        "calibration_quantiles_frozen": {
            m: {
                "daily": {"q10": -0.5, "q50": 0.0, "q90": 0.5},
                "weekly": {"q10": -1.0, "q50": 0.0, "q90": 1.0},
            }
            for m in ("last_week_mean", "ses", "ridge_stockout_hist")
        },
    }
    npz_data = {
        "store_id": np.array([1, 1, 2, 2]),
        "product_id": np.array([10, 11, 10, 11]),
        "vol_tier": np.array([0, 1, 2, 3], dtype=np.int32),
        "low_vol_mask": np.array([True, False, False, False]),
    }
    for i, c in enumerate(CANDIDATE_ORDER):
        npz_data[f"pred_{c}"] = np.full((S, 7), 1.0 + 0.05 * i, dtype=np.float64)
    y = np.full((S, 7), 1.2, dtype=np.float64)
    o = np.zeros((S, 7), dtype=np.int32)
    r = score_from_arrays(
        manifest, npz_data, y, o,
        join_summary={"expected_total": 28, "matched_count": 28, "missing_count": 0, "unseen_count": 0, "duplicate_count": 0, "out_of_period_count": 0},
        eval_file_meta={"bytes": 1, "sha256": hashlib.sha256(b"x").hexdigest(), "filename": "test.parquet"},
        classification="UNIT_TEST",
    )
    assert r["production_eligible"] is False
    assert r["primary_development_selected"] == "ses"
    assert set(r["metrics_by_candidate"].keys()) == set(CANDIDATE_ORDER)
    assert r["bootstrap_store_cluster"]["daily_ridge_stockout_vs_ses"]["n_store_clusters"] == 2
