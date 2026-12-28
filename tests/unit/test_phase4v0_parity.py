"""Positive and negative unit tests for engines.research.parity (Phase 4-V0)."""
from __future__ import annotations

import copy
import hashlib
import math
from pathlib import Path
import numpy as np
import pytest

from engines.research.parity import (
    EXPECTED_V2_BOOTSTRAP_KEYS,
    EXPECTED_V2_CODE_VERSION,
    SCHEMA_EXTENSION_LABEL,
    compare_checkpoints,
    evaluate_parity,
)


def _synthetic_benchmark_payload() -> dict:
    boot_entry = {
        "n_boot": 1000,
        "seed": 42,
        "undefined_replicates": 0,
        "undefined_relative_replicates": 0,
        "equal_fold": {"obs_delta_cand_minus_ref": -0.003, "ci95_low": -0.004, "ci95_high": -0.002},
        "pooled": {"obs_delta_cand_minus_ref": -0.003, "ci95_low": -0.004, "ci95_high": -0.002},
    }
    return {
        "code_version": EXPECTED_V2_CODE_VERSION,
        "resumed_folds": [],
        "computed_folds": [62, 69, 76, 83],
        "resource_usage": {"wall_sec_total": 100.0},
        "generated_at_utc": "2026-12-26T00:00:00+00:00",
        "full_50k_pooled_and_equal_fold": {
            "ses": {"n_obs": 1400000, "equal_fold_wape": 0.35970, "pooled_wape": 0.35974},
            "last_week_mean": {"n_obs": 1400000, "equal_fold_wape": 0.36500, "pooled_wape": 0.36510},
        },
        "pilot_1k_inside_full": {"ses": {"n_obs": 28000, "equal_fold_wape": 0.35}},
        "remaining_49k_inside_full": {"ses": {"n_obs": 1372000, "equal_fold_wape": 0.36}},
        "simplicity_selector_results": {
            "equal_fold_wape": {"raw_error_leader": "ridge_stockout_hist", "simplicity_winner": "ses", "best_wape": 0.35621},
        },
        "bootstrap_aligned_equal_fold_and_pooled": {k: copy.deepcopy(boot_entry) for k in sorted(EXPECTED_V2_BOOTSTRAP_KEYS)},
        "calibration_by_model_and_fold": {
            "83": {"ses": {"daily": {"coverage_p10_p90": 0.78, "signed_bias": -0.099527}}},
        },
        "final_fold_83_bias_by_volume_quartile": {
            "Q0": {"n_series": 12497, "lwm_signed_bias": -0.138323},
        },
    }


def _make_orig_v2_from(a: dict) -> dict:
    orig = copy.deepcopy(a)
    for v in orig["bootstrap_aligned_equal_fold_and_pooled"].values():
        del v["undefined_relative_replicates"]
    return orig


def _write_ckpt_pair(tmp_path: Path, arr_a: dict[str, np.ndarray], arr_b: dict[str, np.ndarray]):
    import json
    da, db = tmp_path / "a", tmp_path / "b"
    (da / "checkpoints").mkdir(parents=True)
    (db / "checkpoints").mkdir(parents=True)
    for d, arrs in ((da, arr_a), (db, arr_b)):
        p_tmp = d / "checkpoints" / "tmp.npz"
        np.savez(p_tmp, **arrs)
        digest = hashlib.sha256(p_tmp.read_bytes()).hexdigest()
        p_tmp.rename(d / "checkpoints" / f"{digest}.npz")
        (d / "checkpoints" / "fold_62.meta.json").write_text(
            json.dumps({"arrays_sha256": digest}), encoding="utf-8"
        )
    return da, db


def test_parity_positive_exact_and_expected_v2_extension(tmp_path: Path) -> None:
    a = _synthetic_benchmark_payload()
    b = copy.deepcopy(a)
    b["resumed_folds"] = [62, 69]
    b["computed_folds"] = [76, 83]
    b["resource_usage"] = {"wall_sec_total": 50.0}
    b["generated_at_utc"] = "2026-12-26T01:00:00+00:00"
    orig_v2 = _make_orig_v2_from(a)
    da, db = _write_ckpt_pair(tmp_path, {"x": np.array([1.0, 2.0])}, {"x": np.array([1.0, 2.0])})
    ckpt = compare_checkpoints(da, db, folds=(62,))
    res = evaluate_parity(a, b, orig_v2_json=orig_v2, ckpt_result=ckpt)
    assert res["scientific_parity_passed"] is True
    assert res["checkpoint_parity_passed"] is True
    assert res["schema_compatibility_passed"] is True
    assert res["unexpected_difference_count"] == 0
    assert res["all_passed"] is True
    exts = res["comparison_b_orig_v2_vs_corrected"]["expected_schema_extensions"]
    assert len(exts) == 4
    assert all(e["classification"] == SCHEMA_EXTENSION_LABEL and e["value"] == 0 for e in exts)


def test_rejects_modified_wape() -> None:
    a = _synthetic_benchmark_payload()
    b = copy.deepcopy(a)
    b["full_50k_pooled_and_equal_fold"]["ses"]["equal_fold_wape"] += 1e-6
    res = evaluate_parity(a, b)
    assert res["scientific_parity_passed"] is False
    assert res["all_passed"] is False


def test_rejects_modified_candidate_winner() -> None:
    a = _synthetic_benchmark_payload()
    b = copy.deepcopy(a)
    b["simplicity_selector_results"]["equal_fold_wape"]["simplicity_winner"] = "ridge_stockout_hist"
    res = evaluate_parity(a, b)
    assert res["scientific_parity_passed"] is False
    assert res["all_passed"] is False


def test_rejects_unexpected_additional_field() -> None:
    a = _synthetic_benchmark_payload()
    orig_v2 = _make_orig_v2_from(a)
    a["full_50k_pooled_and_equal_fold"]["ses"]["surprise_field"] = 123
    res = evaluate_parity(a, copy.deepcopy(a), orig_v2_json=orig_v2)
    assert res["schema_compatibility_passed"] is False
    assert res["all_passed"] is False


def test_rejects_missing_calibration_metric() -> None:
    a = _synthetic_benchmark_payload()
    b = copy.deepcopy(a)
    del b["calibration_by_model_and_fold"]["83"]["ses"]["daily"]["coverage_p10_p90"]
    res = evaluate_parity(a, b)
    assert res["scientific_parity_passed"] is False
    assert res["all_passed"] is False


def test_rejects_altered_checkpoint_array(tmp_path: Path) -> None:
    da, db = _write_ckpt_pair(
        tmp_path,
        {"x": np.array([1.0, 2.0], dtype=np.float64)},
        {"x": np.array([1.0, 2.0001], dtype=np.float64)},
    )
    ckpt = compare_checkpoints(da, db, folds=(62,))
    assert ckpt["passed"] is False
    a = _synthetic_benchmark_payload()
    res = evaluate_parity(a, copy.deepcopy(a), ckpt_result=ckpt)
    assert res["checkpoint_parity_passed"] is False
    assert res["all_passed"] is False


def test_rejects_changed_evaluation_count() -> None:
    a = _synthetic_benchmark_payload()
    b = copy.deepcopy(a)
    b["full_50k_pooled_and_equal_fold"]["ses"]["n_obs"] = 1399999
    res = evaluate_parity(a, b)
    assert res["scientific_parity_passed"] is False
    assert res["all_passed"] is False


@pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf])
def test_rejects_nan_or_infinity(bad_val: float) -> None:
    a = _synthetic_benchmark_payload()
    b = copy.deepcopy(a)
    b["full_50k_pooled_and_equal_fold"]["ses"]["equal_fold_wape"] = bad_val
    res = evaluate_parity(a, b)
    assert res["scientific_parity_passed"] is False
    assert res["all_passed"] is False


def test_rejects_unexpected_schema_code_version() -> None:
    a = _synthetic_benchmark_payload()
    b = copy.deepcopy(a)
    b["code_version"] = "frn-benchmark@9.9.9"
    res = evaluate_parity(a, b)
    assert res["scientific_parity_passed"] is False
    assert res["all_passed"] is False


def test_rejects_nonzero_undefined_relative_replicates_in_v2_extension() -> None:
    a = _synthetic_benchmark_payload()
    a["bootstrap_aligned_equal_fold_and_pooled"]["daily_ridge_stockout_vs_ses"]["undefined_relative_replicates"] = 1
    orig_v2 = _make_orig_v2_from(a)
    res = evaluate_parity(a, copy.deepcopy(a), orig_v2_json=orig_v2)
    assert res["schema_compatibility_passed"] is False
    assert res["all_passed"] is False
