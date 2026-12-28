"""Frozen holdout evaluation runner for FreshRetailNet-50K (Phase 4-V0).

Supports:
  --validate-protocol        Verify frozen config schema, parameters, and implementation SHA-256 digests.
  --dry-run                  Validate protocol + show execution plan without opening any data file.
  --development-rehearsal    Run a DEVELOPMENT_REHEARSAL_ONLY 83-day-train / 7-day-holdout simulation
                             on pinned `train.parquet` with past-OOS residuals from fold 76, paired-series
                             and store-cluster bootstraps, and active leakage mutation checks.

Real holdout evaluation (`eval.parquet`) is EXPLICITLY DISABLED in Phase 4-V0. This script never
locates, downloads, opens, inspects, hashes, or profiles `eval.parquet`.
"""
from __future__ import annotations

import argparse
from datetime import UTC, datetime
import hashlib
import json
import math
from pathlib import Path
from typing import Any

import numpy as np

from contracts.forecasting import ForecastMetricSummary
from engines.forecasting.metrics import MODEL_COMPLEXITY_RANK, select_champion_model
from scripts.freshretail_benchmark import (
    BASE_FEATURES,
    BENCHMARK_CODE_VERSION,
    CANDIDATES,
    INTERVAL_MODELS,
    STOCKOUT_FEATURES,
    compute_interval_metrics,
    fit_streaming_qr_ridge,
    metrics_dict,
    paired_equal_fold_and_pooled_bootstrap,
    predict_streaming_ridge,
    vectorized_sba,
    vectorized_ses,
)

REQUIRED_PANEL_COLUMNS: frozenset[str] = frozenset({
    "store_id",
    "product_id",
    "city_id",
    "first_category_id",
    "dt",
    "sale_amount",
    "stock_hour6_22_cnt",
})
REHEARSAL_LABEL = "DEVELOPMENT_REHEARSAL_ONLY"
DEFAULT_CONFIG_PATH = Path("docs/research_frozen_eval_v1.json")


def _sha256_file(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest().lower()


def load_and_validate_protocol(config_path: Path, repo_root: Path) -> dict[str, Any]:
    """Validate frozen protocol JSON, candidate parameters, and implementation SHA-256 digests."""
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    if cfg.get("protocol_id") != "uc4-frn-frozen-eval":
        raise ValueError("INVALID_PROTOCOL_ID")
    if cfg.get("operating_mode") != "REAL_DATA_RESEARCH":
        raise ValueError("INVALID_OPERATING_MODE")
    if cfg.get("real_holdout_evaluation_enabled") is not False:
        raise PermissionError("REAL_HOLDOUT_MUST_REMAIN_DISABLED_IN_PHASE_4V0")
    if cfg.get("is_production_eligible") is not False:
        raise PermissionError("RESEARCH_PROTOCOL_CANNOT_BE_PRODUCTION_ELIGIBLE")

    cand_ids = tuple(c["id"] for c in cfg["candidates"])
    if cand_ids != CANDIDATES:
        raise ValueError(f"CANDIDATE_MISMATCH: {cand_ids} != {CANDIDATES}")
    for c in cfg["candidates"]:
        if c["version"] != BENCHMARK_CODE_VERSION:
            raise ValueError(f"CANDIDATE_VERSION_MISMATCH: {c['id']} -> {c['version']}")

    fd = cfg["feature_definitions"]
    if tuple(fd["base_features_ordered"]) != BASE_FEATURES:
        raise ValueError("BASE_FEATURE_ORDER_MISMATCH")
    if tuple(fd["base_features_ordered"] + fd["stockout_extra_features_ordered"]) != STOCKOUT_FEATURES:
        raise ValueError("STOCKOUT_FEATURE_ORDER_MISMATCH")

    if float(cfg["selection_policy"]["relative_simplicity_tolerance"]) != 0.01:
        raise ValueError("SIMPLICITY_TOLERANCE_MUST_BE_0_01")

    # Verify frozen implementation hashes
    mismatches: list[dict[str, str]] = []
    for rel, expected_sha in cfg["implementation_sha256"].items():
        fp = repo_root / rel
        if not fp.is_file():
            mismatches.append({"file": rel, "status": "MISSING"})
            continue
        actual = _sha256_file(fp)
        if actual != expected_sha.lower():
            mismatches.append({"file": rel, "status": "HASH_MISMATCH", "expected": expected_sha, "actual": actual})
    if mismatches:
        raise ValueError(f"IMPLEMENTATION_HASH_MISMATCH: {mismatches}")

    return cfg


def validate_schema_adapter(
    columns: set[str] | frozenset[str],
    *,
    duplicate_key_count: int,
    has_non_finite: bool,
    dates_sorted_contiguous: bool,
    unseen_entity_count: int = 0,
) -> dict[str, Any]:
    """Fail-closed schema adapter check for any candidate evaluation panel."""
    missing = sorted(REQUIRED_PANEL_COLUMNS - set(columns))
    if missing:
        raise ValueError(f"UNSUPPORTED_SCHEMA_MISSING_COLUMNS: {missing}")
    if duplicate_key_count != 0:
        raise ValueError(f"DUPLICATE_COMPOSITE_KEYS: {duplicate_key_count}")
    if has_non_finite:
        raise ValueError("NON_FINITE_VALUES_IN_PANEL")
    if not dates_sorted_contiguous:
        raise ValueError("NON_CONTIGUOUS_CALENDAR")
    return {
        "schema_valid": True,
        "required_columns": sorted(REQUIRED_PANEL_COLUMNS),
        "duplicate_key_count": 0,
        "has_non_finite": False,
        "dates_sorted_contiguous": True,
        "unseen_entity_count": int(unseen_entity_count),
    }


def paired_store_cluster_bootstrap(
    cand_ae: np.ndarray,
    ref_ae: np.ndarray,
    act: np.ndarray,
    store_ids: np.ndarray,
    *,
    n_boot: int = 1000,
    seed: int = 42,
) -> dict[str, Any]:
    """Secondary store-cluster paired bootstrap accounting for within-store cross-SKU dependence."""
    if cand_ae.shape != ref_ae.shape or cand_ae.shape != act.shape or cand_ae.ndim != 1:
        raise ValueError("INVALID_CLUSTER_BOOTSTRAP_SHAPES")
    if store_ids.shape != act.shape:
        raise ValueError("STORE_ID_SHAPE_MISMATCH")
    if not (np.all(np.isfinite(cand_ae)) and np.all(np.isfinite(ref_ae)) and np.all(np.isfinite(act))):
        raise ValueError("NON_FINITE_CLUSTER_BOOTSTRAP_INPUT")
    uniq_stores, inv = np.unique(store_ids, return_inverse=True)
    G = len(uniq_stores)
    if G < 2:
        raise ValueError("INSUFFICIENT_STORE_CLUSTERS")
    c_grp = np.bincount(inv, weights=cand_ae, minlength=G)
    r_grp = np.bincount(inv, weights=ref_ae, minlength=G)
    a_grp = np.bincount(inv, weights=act, minlength=G)

    rng = np.random.default_rng(seed)
    deltas = np.empty(n_boot, dtype=np.float64)
    rel_imps = np.empty(n_boot, dtype=np.float64)
    undef = 0
    undef_rel = 0
    for b in range(n_boot):
        idx = rng.integers(0, G, size=G)
        d = float(a_grp[idx].sum())
        if d <= 0.0:
            undef += 1
            deltas[b] = np.nan
            rel_imps[b] = np.nan
            continue
        cw = float(c_grp[idx].sum() / d)
        rw = float(r_grp[idx].sum() / d)
        deltas[b] = cw - rw
        if rw > 0.0:
            rel_imps[b] = (rw - cw) / rw
        else:
            undef_rel += 1
            rel_imps[b] = np.nan

    vd = deltas[np.isfinite(deltas)]
    vr = rel_imps[np.isfinite(rel_imps)]
    if not vd.size:
        raise ValueError("NO_DEFINED_CLUSTER_BOOTSTRAP_REPLICATES")
    tot_a = float(a_grp.sum())
    obs_cw = float(c_grp.sum() / tot_a)
    obs_rw = float(r_grp.sum() / tot_a)
    return {
        "method": "paired_store_cluster_bootstrap",
        "n_store_clusters": int(G),
        "n_boot": int(n_boot),
        "seed": int(seed),
        "undefined_replicates": int(undef),
        "undefined_relative_replicates": int(undef_rel),
        "obs_delta_cand_minus_ref": obs_cw - obs_rw,
        "ci95_low": float(np.quantile(vd, 0.025)),
        "ci95_high": float(np.quantile(vd, 0.975)),
        "obs_rel_improvement": (obs_rw - obs_cw) / obs_rw if obs_rw > 0.0 else None,
        "rel_imp_ci95_low": float(np.quantile(vr, 0.025)) if vr.size else None,
        "rel_imp_ci95_high": float(np.quantile(vr, 0.975)) if vr.size else None,
        "empirical_freq_beats_zero": float(np.mean(vr > 0.0)) if vr.size else None,
        "empirical_freq_beats_1pct": float(np.mean(vr > 0.01)) if vr.size else None,
        "interpretation": "empirical_resampling_frequency_not_posterior_probability",
    }


def _predict_all_candidates(
    y_all: np.ndarray,
    o_all: np.ndarray,
    *,
    split: int,
    batch_size: int = 5000,
) -> tuple[dict[str, np.ndarray], dict[str, list[np.ndarray]]]:
    """Fit and predict all 7 frozen candidates from a single origin `split`.

    Only indices `< split` are read for both fitting and feature construction.
    """
    y_hist = y_all[:, :split]
    o_hist = o_all[:, :split]
    preds: dict[str, np.ndarray] = {
        "seasonal_naive": y_hist[:, split - 7 : split].copy(),
        "last_week_mean": np.repeat(y_hist[:, split - 7 : split].mean(axis=1, keepdims=True), 7, axis=1),
        "ses": np.repeat(vectorized_ses(y_hist, alpha=0.2)[:, None], 7, axis=1),
        "sba": np.repeat(vectorized_sba(y_hist, alpha=0.15)[:, None], 7, axis=1),
    }
    weights: dict[str, list[np.ndarray]] = {"ridge_direct": [], "ridge_stockout_hist": [], "ridge_avail_only": []}
    rg_b, rg_s, rg_a = [], [], []
    for h in range(1, 8):
        m1, s1, w1, i1, _ = fit_streaming_qr_ridge(y_hist, o_hist, split=split, h=h, alpha=10.0, batch_size=batch_size)
        rg_b.append(predict_streaming_ridge(y_hist, o_hist, split=split, feat_mean=m1, feat_std=s1, w=w1, intercept=i1))
        weights["ridge_direct"].append(w1)

        m2, s2, w2, i2, _ = fit_streaming_qr_ridge(y_hist, o_hist, split=split, h=h, alpha=10.0, include_stockout=True, batch_size=batch_size)
        rg_s.append(predict_streaming_ridge(y_hist, o_hist, split=split, feat_mean=m2, feat_std=s2, w=w2, intercept=i2, include_stockout=True))
        weights["ridge_stockout_hist"].append(w2)

        m3, s3, w3, i3, _ = fit_streaming_qr_ridge(y_hist, o_hist, split=split, h=h, alpha=10.0, avail_only_targets=True, batch_size=batch_size)
        rg_a.append(predict_streaming_ridge(y_hist, o_hist, split=split, feat_mean=m3, feat_std=s3, w=w3, intercept=i3))
        weights["ridge_avail_only"].append(w3)

    preds["ridge_direct"] = np.column_stack(rg_b)
    preds["ridge_stockout_hist"] = np.column_stack(rg_s)
    preds["ridge_avail_only"] = np.column_stack(rg_a)
    return preds, weights


def run_development_rehearsal(
    train_parquet: Path,
    cfg: dict[str, Any],
    *,
    out_path: Path | None = None,
    threads: int = 4,
    batch_size: int = 5000,
) -> dict[str, Any]:
    """Run a single-origin 83-day train / 7-day holdout rehearsal strictly on `train.parquet`."""
    if train_parquet.name.lower() == "eval.parquet":
        raise PermissionError("FORBIDDEN: eval.parquet is strictly prohibited in Phase 4-V0")
    ds = cfg["dataset"]
    fsize = train_parquet.stat().st_size
    fsha = _sha256_file(train_parquet)
    if fsize != ds["training_bytes"] or fsha != ds["training_sha256"]:
        raise ValueError(f"TRAINING_FILE_HASH_MISMATCH: size={fsize} sha={fsha}")

    import duckdb
    con = duckdb.connect(config={"threads": threads, "memory_limit": "2GB"})
    try:
        pq = str(train_parquet).replace("\\", "/")
        con.execute(f"CREATE VIEW src AS SELECT * FROM read_parquet('{pq}')")
        cols = {r[0] for r in con.execute("DESCRIBE src").fetchall()}
        dup_n = int(con.execute("SELECT count(*) - count(DISTINCT (store_id, product_id, dt)) FROM src").fetchone()[0])
        non_fin = bool(con.execute("SELECT count(*) > 0 FROM src WHERE NOT isfinite(sale_amount) OR stock_hour6_22_cnt IS NULL").fetchone()[0])
        data = con.execute("""
            SELECT store_id, product_id, cast(dt as date) AS d, sale_amount AS y, stock_hour6_22_cnt AS o
            FROM src
            ORDER BY store_id, product_id, d
        """).fetchnumpy()
    finally:
        con.close()

    S, n_days = 50000, 90
    if len(data["y"]) != S * n_days:
        raise ValueError(f"UNEXPECTED_PANEL_ROW_COUNT: {len(data['y'])}")
    dates_0 = data["d"][:n_days]
    # Verify daily contiguity
    diffs_days = np.diff(dates_0.astype("datetime64[D]")).astype(np.int64)
    contiguous = bool(np.all(diffs_days == 1))
    schema_check = validate_schema_adapter(
        cols,
        duplicate_key_count=dup_n,
        has_non_finite=non_fin,
        dates_sorted_contiguous=contiguous,
        unseen_entity_count=0,
    )

    y_all = np.asarray(data["y"], dtype=np.float64).reshape(S, n_days)
    o_all = np.asarray(data["o"], dtype=np.int32).reshape(S, n_days)
    store_ids = data["store_id"].reshape(S, n_days)[:, 0]

    # Historical-only low-volume quartile mask (first 62 days <= earliest origin)
    mean_vol_62 = y_all[:, :62].mean(axis=1)
    q_vol = np.quantile(mean_vol_62, [0.25, 0.5, 0.75])
    low_vol_mask = np.digitize(mean_vol_62, q_vol) == 0

    # Prior fold 76 for strictly past OOS residuals (no future leakage)
    split_prev, split = 76, 83
    preds_76, _ = _predict_all_candidates(y_all, o_all, split=split_prev, batch_size=batch_size)
    actual_76 = y_all[:, split_prev : split_prev + 7]

    # Rehearsal origin 83
    preds_83, weights_83 = _predict_all_candidates(y_all, o_all, split=split, batch_size=batch_size)
    actual_83 = y_all[:, split : split + 7]
    stockout_83 = o_all[:, split : split + 7] > 0

    # Active leakage mutation probe on a 200-series slice: mutate future targets & future stockout hours
    y_mut = y_all[:200].copy()
    o_mut = o_all[:200].copy()
    y_mut[:, split:] += 999.0
    o_mut[:, split:] = 16
    p_orig_slice, w_orig_slice = _predict_all_candidates(y_all[:200], o_all[:200], split=split, batch_size=200)
    p_mut_slice, w_mut_slice = _predict_all_candidates(y_mut, o_mut, split=split, batch_size=200)
    max_pred_mut_diff = max(float(np.max(np.abs(p_orig_slice[c] - p_mut_slice[c]))) for c in CANDIDATES)
    max_wt_mut_diff = max(
        float(np.max(np.abs(w_orig_slice[m][h] - w_mut_slice[m][h])))
        for m in weights_83
        for h in range(7)
    )
    if max_pred_mut_diff != 0.0 or max_wt_mut_diff != 0.0:
        raise RuntimeError(f"LEAKAGE_DETECTED: pred_diff={max_pred_mut_diff} wt_diff={max_wt_mut_diff}")

    # Metrics, calibration, selector
    cand_metrics = {c: metrics_dict(preds_83[c], actual_83, stockout_83) for c in CANDIDATES}
    cal_83: dict[str, Any] = {}
    for m in INTERVAL_MODELS:
        prev_d_res = actual_76 - preds_76[m]
        prev_w_res = actual_76.sum(axis=1) - preds_76[m].sum(axis=1)
        cal_83[m] = {
            "daily": compute_interval_metrics(preds_83[m], actual_83, prev_d_res, low_vol_mask),
            "weekly": compute_interval_metrics(preds_83[m].sum(axis=1), actual_83.sum(axis=1), prev_w_res, low_vol_mask),
        }

    # Selector (daily WAPE, single origin)
    sel_rows = [
        ForecastMetricSummary(
            model_id=c,
            horizon_days=7,
            n_obs=cand_metrics[c]["n_obs"],
            wape=cand_metrics[c]["wape"],
            mae=cand_metrics[c]["mae"],
            bias=cand_metrics[c]["signed_bias"],
            availability_rate=1.0,
        )
        for c in CANDIDATES
    ]
    winner, rationale = select_champion_model(sel_rows, tie_rel_tol=0.01)

    # Bootstraps (single-origin 83: paired series-level & store-cluster)
    act_s = actual_83.sum(axis=1)
    ae_rsh = np.abs(preds_83["ridge_stockout_hist"] - actual_83).sum(axis=1)
    ae_lwm = np.abs(preds_83["last_week_mean"] - actual_83).sum(axis=1)
    ae_ses = np.abs(preds_83["ses"] - actual_83).sum(axis=1)
    n_boot = int(cfg["bootstrap"]["repetitions"])
    seed = int(cfg["bootstrap"]["random_seed"])

    result = {
        "classification": REHEARSAL_LABEL,
        "protocol_id": cfg["protocol_id"],
        "protocol_version": cfg["protocol_version"],
        "real_holdout_evaluated": False,
        "single_origin_limitation": "Only one 7-day forecast origin (train_days=83); do not fabricate multiple independent folds.",
        "training_sha256": fsha,
        "schema_check": schema_check,
        "leakage_mutation_check": {
            "max_prediction_diff_under_future_mutation": max_pred_mut_diff,
            "max_weight_diff_under_future_mutation": max_wt_mut_diff,
            "passed": True,
        },
        "metrics_by_candidate": cand_metrics,
        "calibration_from_fold_76_oos_residuals": cal_83,
        "single_origin_selector": {
            "raw_error_leader": min(sel_rows, key=lambda r: r.wape or math.inf).model_id,
            "simplicity_winner": winner,
            "rationale": rationale,
            "complexity_ranks": {c: MODEL_COMPLEXITY_RANK[c] for c in CANDIDATES},
        },
        "bootstrap_series_level": {
            "daily_ridge_stockout_vs_last_week_mean": paired_equal_fold_and_pooled_bootstrap(
                ae_rsh[None, :], ae_lwm[None, :], act_s[None, :], n_boot=n_boot, seed=seed
            ),
            "daily_ridge_stockout_vs_ses": paired_equal_fold_and_pooled_bootstrap(
                ae_rsh[None, :], ae_ses[None, :], act_s[None, :], n_boot=n_boot, seed=seed
            ),
        },
        "bootstrap_store_cluster": {
            "daily_ridge_stockout_vs_last_week_mean": paired_store_cluster_bootstrap(
                ae_rsh, ae_lwm, act_s, store_ids, n_boot=n_boot, seed=seed
            ),
            "daily_ridge_stockout_vs_ses": paired_store_cluster_bootstrap(
                ae_rsh, ae_ses, act_s, store_ids, n_boot=n_boot, seed=seed
            ),
        },
        "generated_at_utc": datetime.now(UTC).isoformat(),
    }
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Frozen holdout evaluation runner (Phase 4-V0)")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--validate-protocol", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--development-rehearsal", action="store_true")
    parser.add_argument("--train-parquet", default=None)
    parser.add_argument("--out", default=None)
    parser.add_argument("--eval-parquet", default=None, help="Disabled in Phase 4-V0; will fail closed.")
    args = parser.parse_args()

    if args.eval_parquet is not None:
        raise PermissionError("REAL_HOLDOUT_DISABLED_IN_PHASE_4V0: eval.parquet is prohibited")

    cfg = load_and_validate_protocol(Path(args.config), Path(args.repo_root))

    if args.validate_protocol and not args.dry_run and not args.development_rehearsal:
        print(json.dumps({"status": "PROTOCOL_VALID", "protocol_id": cfg["protocol_id"], "protocol_version": cfg["protocol_version"], "real_holdout_evaluation_enabled": False}, indent=2))
        return

    if args.dry_run:
        print(json.dumps({
            "status": "DRY_RUN_OK",
            "classification": REHEARSAL_LABEL,
            "protocol_id": cfg["protocol_id"],
            "protocol_version": cfg["protocol_version"],
            "candidates": [c["id"] for c in cfg["candidates"]],
            "real_holdout_evaluation_enabled": False,
            "data_files_opened": 0,
        }, indent=2))
        return

    if args.development_rehearsal:
        if not args.train_parquet:
            raise ValueError("--train-parquet is required for --development-rehearsal")
        res = run_development_rehearsal(
            Path(args.train_parquet),
            cfg,
            out_path=Path(args.out) if args.out else None,
        )
        print(json.dumps({
            "classification": res["classification"],
            "leakage_mutation_check": res["leakage_mutation_check"],
            "single_origin_selector": res["single_origin_selector"],
            "biases": {
                m: res["metrics_by_candidate"][m]["signed_bias"]
                for m in ("last_week_mean", "ses", "ridge_stockout_hist")
            },
        }, indent=2))
        return

    raise ValueError("Specify one of --validate-protocol, --dry-run, or --development-rehearsal")


if __name__ == "__main__":
    main()
