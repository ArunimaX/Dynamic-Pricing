"""Portable, deterministic benchmark parity and schema-compatibility comparator (Phase 4-V0).

Independently compares:
  A. Clean corrected benchmark vs. resumed corrected benchmark (scientific + checkpoint arrays).
  B. Archived V2 benchmark vs. corrected V2.0.1 benchmark (strictly allowing only the 4 documented
     `undefined_relative_replicates` integer=0 schema-extension keys).

Never mutates inputs, never masks unexpected differences, and rejects NaN/Inf.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

import numpy as np

VOLATILE_KEYS: frozenset[str] = frozenset({
    "generated_at_utc",
    "resource_usage",
    "resumed_folds",
    "computed_folds",
    "wall_sec",
})

EXPECTED_V2_CODE_VERSION = "frn-benchmark@2.0.1"
EXPECTED_SCHEMA_EXTENSION_KEY = "undefined_relative_replicates"
EXPECTED_V2_BOOTSTRAP_KEYS: frozenset[str] = frozenset({
    "daily_ridge_stockout_vs_last_week_mean",
    "daily_ridge_stockout_vs_ses",
    "weekly_ridge_stockout_vs_last_week_mean",
    "weekly_ridge_stockout_vs_ses",
})
EXPECTED_V2_SCIENTIFIC_SECTIONS: tuple[str, ...] = (
    "full_50k_pooled_and_equal_fold",
    "pilot_1k_inside_full",
    "remaining_49k_inside_full",
    "simplicity_selector_results",
    "bootstrap_aligned_equal_fold_and_pooled",
    "calibration_by_model_and_fold",
    "final_fold_83_bias_by_volume_quartile",
)
ALLOWED_V2_EXTENSION_PATHS: frozenset[str] = frozenset(
    f"v2.bootstrap_aligned_equal_fold_and_pooled.{k}.{EXPECTED_SCHEMA_EXTENSION_KEY}"
    for k in EXPECTED_V2_BOOTSTRAP_KEYS
)
FOLDS: tuple[int, ...] = (62, 69, 76, 83)
SCHEMA_EXTENSION_LABEL = "EXPECTED_BACKWARD_COMPATIBLE_SCHEMA_EXTENSION"


def _is_int_not_bool(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_real_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _check_finite(v: Any, path: str, diffs: list[dict[str, Any]]) -> bool:
    if isinstance(v, float) and not math.isfinite(v):
        diffs.append({"path": path, "kind": "non_finite_value", "value": repr(v)})
        return False
    return True


def compare_objects(
    a: Any,
    b: Any,
    path: str,
    diffs: list[dict[str, Any]],
    max_diff: list[float],
    *,
    tol: float = 1e-12,
    allowed_added_int_zero_paths: frozenset[str] = frozenset(),
    expected_extensions: list[dict[str, Any]] | None = None,
) -> None:
    """Recursively compare JSON-like values strictly.

    - Dict keys must match exactly (excluding VOLATILE_KEYS) unless a key's full path is in
      `allowed_added_int_zero_paths` AND its value is an integer equal to 0.
    - Integers, booleans, strings, and None require exact equality (int vs float mismatch fails).
    - Floats require finite values and `math.isclose(rel_tol=tol, abs_tol=tol)`.
    """
    if tol > 1e-12:
        raise ValueError(f"Tolerance {tol} exceeds maximum allowed 1e-12")

    if isinstance(a, dict) and isinstance(b, dict):
        ka = set(a.keys()) - VOLATILE_KEYS
        kb = set(b.keys()) - VOLATILE_KEYS
        only_a = sorted(ka - kb)
        only_b = sorted(kb - ka)
        for k in only_a:
            diffs.append({"path": f"{path}.{k}", "kind": "missing_in_b", "a": a[k]})
        for k in only_b:
            full_p = f"{path}.{k}"
            val_b = b[k]
            if (
                full_p in allowed_added_int_zero_paths
                and _is_int_not_bool(val_b)
                and val_b == 0
            ):
                if expected_extensions is not None:
                    expected_extensions.append({
                        "path": full_p,
                        "type": type(val_b).__name__,
                        "value": val_b,
                        "classification": SCHEMA_EXTENSION_LABEL,
                    })
            else:
                diffs.append({"path": full_p, "kind": "unexpected_added_in_b", "b": val_b})
        for k in sorted(ka & kb):
            compare_objects(
                a[k],
                b[k],
                f"{path}.{k}",
                diffs,
                max_diff,
                tol=tol,
                allowed_added_int_zero_paths=allowed_added_int_zero_paths,
                expected_extensions=expected_extensions,
            )
        return

    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            diffs.append({"path": path, "kind": "length_mismatch", "len_a": len(a), "len_b": len(b)})
            return
        for i, (va, vb) in enumerate(zip(a, b)):
            compare_objects(
                va,
                vb,
                f"{path}[{i}]",
                diffs,
                max_diff,
                tol=tol,
                allowed_added_int_zero_paths=allowed_added_int_zero_paths,
                expected_extensions=expected_extensions,
            )
        return

    if isinstance(a, bool) or isinstance(b, bool):
        if type(a) is not type(b) or a != b:
            diffs.append({"path": path, "kind": "bool_mismatch", "a": a, "b": b})
        return

    if _is_int_not_bool(a) and _is_int_not_bool(b):
        if a != b:
            diffs.append({"path": path, "kind": "int_mismatch", "a": a, "b": b})
        return

    if _is_real_number(a) and _is_real_number(b):
        fa_ok = _check_finite(float(a), path, diffs)
        fb_ok = _check_finite(float(b), path, diffs)
        if not (fa_ok and fb_ok):
            return
        if type(a) is not type(b):
            diffs.append({"path": path, "kind": "numeric_type_mismatch", "type_a": type(a).__name__, "type_b": type(b).__name__, "a": a, "b": b})
            return
        d = abs(float(a) - float(b))
        if d > max_diff[0]:
            max_diff[0] = d
        if not math.isclose(float(a), float(b), rel_tol=tol, abs_tol=tol):
            diffs.append({"path": path, "kind": "numeric_diff", "a": a, "b": b, "abs_diff": d})
        return

    if type(a) is not type(b) or a != b:
        diffs.append({"path": path, "kind": "value_mismatch", "a": a, "b": b})


def _scan_finite(obj: Any, path: str, diffs: list[dict[str, Any]]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k not in VOLATILE_KEYS:
                _scan_finite(v, f"{path}.{k}", diffs)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _scan_finite(v, f"{path}[{i}]", diffs)
    elif isinstance(obj, float) and not math.isfinite(obj):
        diffs.append({"path": path, "kind": "non_finite_value", "value": repr(obj)})


def compare_checkpoints(
    dir_a: Path,
    dir_b: Path,
    *,
    folds: tuple[int, ...] = FOLDS,
    tol: float = 1e-12,
) -> dict[str, Any]:
    """Compare content-addressed checkpoint `.npz` arrays by key, shape, dtype, value, and SHA-256."""
    if tol > 1e-12:
        raise ValueError(f"Tolerance {tol} exceeds maximum allowed 1e-12")
    by_fold: dict[str, Any] = {}
    max_abs = 0.0
    all_ok = True
    for split in folds:
        ma_path = dir_a / "checkpoints" / f"fold_{split}.meta.json"
        mb_path = dir_b / "checkpoints" / f"fold_{split}.meta.json"
        if not ma_path.exists() or not mb_path.exists():
            by_fold[str(split)] = {"ok": False, "reason": "MISSING_CHECKPOINT_META"}
            all_ok = False
            continue
        ma = json.loads(ma_path.read_text(encoding="utf-8"))
        mb = json.loads(mb_path.read_text(encoding="utf-8"))
        pa = dir_a / "checkpoints" / f"{ma['arrays_sha256']}.npz"
        pb = dir_b / "checkpoints" / f"{mb['arrays_sha256']}.npz"
        if not pa.exists() or not pb.exists():
            by_fold[str(split)] = {"ok": False, "reason": "MISSING_CHECKPOINT_NPZ"}
            all_ok = False
            continue
        sha_a = hashlib.sha256(pa.read_bytes()).hexdigest()
        sha_b = hashlib.sha256(pb.read_bytes()).hexdigest()
        sha_ok = (sha_a == ma["arrays_sha256"]) and (sha_b == mb["arrays_sha256"]) and (sha_a == sha_b)
        with np.load(pa, allow_pickle=False) as na, np.load(pb, allow_pickle=False) as nb:
            keys_a, keys_b = sorted(na.files), sorted(nb.files)
            keys_match = keys_a == keys_b
            fold_max = 0.0
            key_issues: list[dict[str, Any]] = []
            if keys_match:
                for k in keys_a:
                    aa, ab = na[k], nb[k]
                    if aa.shape != ab.shape:
                        key_issues.append({"key": k, "issue": "shape_mismatch", "a": list(aa.shape), "b": list(ab.shape)})
                        continue
                    if aa.dtype != ab.dtype:
                        key_issues.append({"key": k, "issue": "dtype_mismatch", "a": str(aa.dtype), "b": str(ab.dtype)})
                        continue
                    if not (np.all(np.isfinite(aa)) and np.all(np.isfinite(ab))):
                        key_issues.append({"key": k, "issue": "non_finite"})
                        continue
                    d = float(np.max(np.abs(aa - ab))) if aa.size else 0.0
                    fold_max = max(fold_max, d)
                    if d > tol:
                        key_issues.append({"key": k, "issue": "numeric_diff", "max_abs_diff": d})
            else:
                key_issues.append({"issue": "keys_mismatch", "only_a": sorted(set(keys_a) - set(keys_b)), "only_b": sorted(set(keys_b) - set(keys_a))})
            max_abs = max(max_abs, fold_max)
            fold_ok = keys_match and sha_ok and len(key_issues) == 0 and fold_max <= tol
            if not fold_ok:
                all_ok = False
            by_fold[str(split)] = {
                "ok": fold_ok,
                "keys_match": keys_match,
                "array_count": len(keys_a),
                "max_abs_diff": fold_max,
                "same_content_sha256": sha_ok,
                "issues": key_issues,
            }
    return {
        "passed": all_ok,
        "max_abs_diff": max_abs,
        "by_fold": by_fold,
    }


def evaluate_parity(
    a_json: dict[str, Any],
    b_json: dict[str, Any],
    *,
    orig_v2_json: dict[str, Any] | None = None,
    ckpt_result: dict[str, Any] | None = None,
    expected_code_version: str = EXPECTED_V2_CODE_VERSION,
    tol: float = 1e-12,
) -> dict[str, Any]:
    """Compare clean (A) vs resumed (B) and optionally archived V2 vs corrected V2.0.1 (A)."""
    # Comparison A: Clean vs Resumed (strict zero diffs, exact code_version)
    ab_diffs: list[dict[str, Any]] = []
    ab_max = [0.0]
    if a_json.get("code_version") != expected_code_version:
        ab_diffs.append({"path": "$.code_version", "kind": "unexpected_code_version", "expected": expected_code_version, "actual": a_json.get("code_version")})
    if b_json.get("code_version") != expected_code_version:
        ab_diffs.append({"path": "$.code_version", "kind": "unexpected_code_version", "expected": expected_code_version, "actual": b_json.get("code_version")})
    _scan_finite(a_json, "$A", ab_diffs)
    _scan_finite(b_json, "$B", ab_diffs)
    compare_objects(a_json, b_json, "$", ab_diffs, ab_max, tol=tol)
    scientific_parity_passed = len(ab_diffs) == 0

    # Checkpoints
    checkpoint_parity_passed = True if ckpt_result is None else bool(ckpt_result.get("passed", False))

    # Comparison B: Archived V2 vs Corrected V2.0.1
    v2_diffs: list[dict[str, Any]] = []
    v2_max = [0.0]
    expected_extensions: list[dict[str, Any]] = []
    if orig_v2_json is not None:
        for sec in EXPECTED_V2_SCIENTIFIC_SECTIONS:
            if sec not in orig_v2_json or sec not in a_json:
                v2_diffs.append({"path": f"v2.{sec}", "kind": "missing_section"})
                continue
            compare_objects(
                orig_v2_json[sec],
                a_json[sec],
                f"v2.{sec}",
                v2_diffs,
                v2_max,
                tol=tol,
                allowed_added_int_zero_paths=ALLOWED_V2_EXTENSION_PATHS,
                expected_extensions=expected_extensions,
            )
        # Ensure all 4 expected extensions are present with int 0 when comparing V2 -> V2.0.1
        ext_paths = {e["path"] for e in expected_extensions}
        if ext_paths != ALLOWED_V2_EXTENSION_PATHS:
            missing_ext = sorted(ALLOWED_V2_EXTENSION_PATHS - ext_paths)
            extra_ext = sorted(ext_paths - ALLOWED_V2_EXTENSION_PATHS)
            v2_diffs.append({
                "path": "v2.bootstrap_aligned_equal_fold_and_pooled",
                "kind": "schema_extension_mismatch",
                "missing": missing_ext,
                "extra": extra_ext,
            })
    schema_compatibility_passed = len(v2_diffs) == 0

    unexpected_difference_count = len(ab_diffs) + len(v2_diffs) + (0 if checkpoint_parity_passed else 1)
    all_passed = scientific_parity_passed and checkpoint_parity_passed and schema_compatibility_passed and (unexpected_difference_count == 0)

    return {
        "scientific_parity_passed": scientific_parity_passed,
        "checkpoint_parity_passed": checkpoint_parity_passed,
        "schema_compatibility_passed": schema_compatibility_passed,
        "unexpected_difference_count": unexpected_difference_count,
        "all_passed": all_passed,
        "expected_code_version": expected_code_version,
        "tolerance": tol,
        "comparison_a_clean_vs_resumed": {
            "diff_count": len(ab_diffs),
            "max_numeric_diff": ab_max[0],
            "diffs": ab_diffs[:25],
        },
        "checkpoint_array_parity": ckpt_result,
        "comparison_b_orig_v2_vs_corrected": {
            "unexpected_diff_count": len(v2_diffs),
            "max_shared_numeric_diff": v2_max[0],
            "expected_schema_extensions": sorted(expected_extensions, key=lambda x: x["path"]),
            "unexpected_diffs": v2_diffs[:25],
        },
    }


def compare_benchmark_dirs(
    dir_a: Path,
    dir_b: Path,
    *,
    orig_v2_path: Path | None = None,
    result_filename: str = "full-50k-benchmark-v2.json",
    tol: float = 1e-12,
) -> dict[str, Any]:
    a_json = json.loads((dir_a / result_filename).read_text(encoding="utf-8"))
    b_json = json.loads((dir_b / result_filename).read_text(encoding="utf-8"))
    orig_v2 = json.loads(orig_v2_path.read_text(encoding="utf-8")) if orig_v2_path and orig_v2_path.exists() else None
    ckpt_res = compare_checkpoints(dir_a, dir_b, tol=tol)
    return evaluate_parity(a_json, b_json, orig_v2_json=orig_v2, ckpt_result=ckpt_res, tol=tol)
