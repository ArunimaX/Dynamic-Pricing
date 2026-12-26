"""Separate one-time unseen evaluation runner for UC4 Phase 4-V.

Does NOT modify any of the nine frozen Phase 4-V0 files.
Invokes the independent freeze guard (pinned by SHA-256) before model imports / data access
and again before scoring. Keeps DuckDB lazily imported inside loader functions so all pure
helpers and CI unit tests run without DuckDB.

Subcommands:
  prepare          Train-only preparation (cannot accept a holdout path). Seals predictions,
                   calibration state, and manifest outside Git.
  validate-schema  Validate a candidate holdout Parquet schema & keys without computing errors.
  score            Score-only one-time evaluation (cannot train or predict). Requires explicit
                   authorization phrase, sealed manifest digest, and atomic claim lock.
  render           Read-only markdown summary renderer from saved evaluation JSON.
"""
from __future__ import annotations

import argparse
from datetime import UTC, date, datetime, timedelta
import hashlib
import importlib.metadata
import json
import math
import os
from pathlib import Path
import platform
import subprocess
import sys
import time
from typing import Any

import numpy as np

VERIFY_GUARD_SHA256 = "3f4743bc086a4499283db908b1b4c9f8ebff724382d9dc61d6de6474da08d63e"
DEFAULT_CONFIG_REL = "docs/research_frozen_eval_v1.json"
REQUIRED_AUTH_PHRASE = "Authorize Phase 4-V one-time scoring"
DATASET_REVISION = "c374e85975c82816c495acfa904cc55ab14a47d3"
EXPECTED_TRAIN_BYTES = 106436287
EXPECTED_TRAIN_SHA256 = "6706832db892bbae4969c19d87e07975d2543d2ba7d7d4756360654785de5a3d"
CANDIDATE_ORDER: tuple[str, ...] = (
    "seasonal_naive",
    "last_week_mean",
    "ses",
    "sba",
    "ridge_direct",
    "ridge_stockout_hist",
    "ridge_avail_only",
)
INTERVAL_MODELS: tuple[str, ...] = ("last_week_mean", "ses", "ridge_stockout_hist")
REQUIRED_TARGET_COLS: frozenset[str] = frozenset({
    "store_id",
    "product_id",
    "dt",
    "sale_amount",
    "stock_hour6_22_cnt",
})
RUNNER_VERSION = "uc4-evaluate-unseen-once@1.0.0"


def _sha256_file(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest().lower()


def _sha256_json(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest().lower()


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def verify_independent_guard(guard_script: Path, repo_root: Path) -> dict[str, Any]:
    """Verify the guard script's own SHA-256 and execute it against repo_root."""
    if not guard_script.is_file():
        raise FileNotFoundError(f"GUARD_SCRIPT_MISSING: {guard_script}")
    actual_sha = _sha256_file(guard_script)
    if actual_sha != VERIFY_GUARD_SHA256:
        raise ValueError(f"GUARD_SCRIPT_SHA_MISMATCH: expected={VERIFY_GUARD_SHA256} actual={actual_sha}")
    proc = subprocess.run(
        [sys.executable, "-B", str(guard_script)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"GUARD_FAILED (exit={proc.returncode}): {proc.stdout}\n{proc.stderr}")
    payload = json.loads(proc.stdout)
    if payload.get("status") != "REVIEWED_V0_MATCH" or payload.get("files_checked") != 9:
        raise RuntimeError(f"GUARD_UNEXPECTED_PAYLOAD: {payload}")
    return payload


def _pinball_loss(actual: np.ndarray, q_pred: np.ndarray, q: float) -> float:
    diff = actual - q_pred
    return float(np.mean(np.maximum(q * diff, (q - 1.0) * diff)))


def validate_panel_integrity(
    store_ids: np.ndarray,
    product_ids: np.ndarray,
    dates: np.ndarray,
    y: np.ndarray,
    o: np.ndarray,
    *,
    expected_series: int,
    expected_days: int,
    expected_start_date: str,
    expected_end_date: str,
) -> dict[str, Any]:
    """Validate EVERY series (including the last) before any reshape."""
    n = len(y)
    if not (len(store_ids) == len(product_ids) == len(dates) == len(o) == n):
        raise ValueError("COLUMN_LENGTH_MISMATCH")
    if n == 0:
        raise ValueError("EMPTY_PANEL")
    if np.any(y < 0) or not np.all(np.isfinite(y)):
        raise ValueError("NON_FINITE_OR_NEGATIVE_SALES")
    if not np.all(np.isfinite(o.astype(np.float64))) or np.any(o < 0):
        raise ValueError("INVALID_STOCKOUT_HOURS")
    if n != expected_series * expected_days:
        raise ValueError(f"PANEL_ROW_COUNT_MISMATCH: actual={n} expected={expected_series * expected_days}")

    # Check null/empty identifiers
    for arr, label in ((store_ids, "store_id"), (product_ids, "product_id")):
        if arr.dtype.kind in {"f"} and np.any(~np.isfinite(arr)):
            raise ValueError(f"NULL_OR_NONFINITE_ID: {label}")
        if arr.dtype.kind in {"O", "U", "S"}:
            if any(v is None or str(v) == "" or str(v).lower() == "none" for v in arr):
                raise ValueError(f"NULL_ID: {label}")

    # Check deterministic sorting by (store_id, product_id, date) and every single series' calendar
    d_days = dates.astype("datetime64[D]")
    exp_start = np.datetime64(expected_start_date, "D")
    exp_end = np.datetime64(expected_end_date, "D")
    expected_seq = np.arange(exp_start, exp_end + np.timedelta64(1, "D"), dtype="datetime64[D]")
    if len(expected_seq) != expected_days:
        raise ValueError("EXPECTED_CALENDAR_LENGTH_MISMATCH")

    s_mat = store_ids.reshape(expected_series, expected_days)
    p_mat = product_ids.reshape(expected_series, expected_days)
    d_mat = d_days.reshape(expected_series, expected_days)

    # Every series must have constant store_id and product_id across all days
    if not np.all(s_mat == s_mat[:, :1]) or not np.all(p_mat == p_mat[:, :1]):
        raise ValueError("MISORDERED_OR_INCOMPLETE_SERIES_KEYS")

    # Every series (including the last) must have the exact consecutive calendar dates
    if not np.all(d_mat == expected_seq[None, :]):
        # Pinpoint first offending series for diagnosis
        bad_idx = int(np.flatnonzero(~np.all(d_mat == expected_seq[None, :], axis=1))[0])
        raise ValueError(f"CALENDAR_MISMATCH_AT_SERIES_{bad_idx}_KEY_{s_mat[bad_idx, 0]}_{p_mat[bad_idx, 0]}")

    # Check unique (store_id, product_id) pairs across all series
    pair_keys = np.array(
        list(zip(s_mat[:, 0].tolist(), p_mat[:, 0].tolist())),
        dtype=object,
    )
    seen = set()
    for pair in pair_keys:
        tp = (pair[0], pair[1])
        if tp in seen:
            raise ValueError(f"DUPLICATE_SERIES_PAIR: {tp}")
        seen.add(tp)
    if len(seen) != expected_series:
        raise ValueError(f"UNIQUE_SERIES_COUNT_MISMATCH: {len(seen)} != {expected_series}")

    return {
        "valid": True,
        "rows": int(n),
        "unique_series": int(expected_series),
        "days_per_series": int(expected_days),
        "start_date": expected_start_date,
        "end_date": expected_end_date,
    }


def compute_pure_metrics(
    pred: np.ndarray,
    actual: np.ndarray,
    stockout: np.ndarray,
) -> dict[str, Any]:
    """Compute exact daily & weekly metrics with explicit None on zero denominators."""
    if pred.shape != actual.shape or stockout.shape != actual.shape:
        raise ValueError("METRIC_SHAPE_MISMATCH")
    if not (np.all(np.isfinite(pred)) and np.all(np.isfinite(actual))):
        raise ValueError("NON_FINITE_METRIC_INPUT")
    err = pred - actual
    abs_err = np.abs(err)
    denom = float(actual.sum())
    wk_err = err.sum(axis=1)
    f_mask = stockout.astype(bool)
    u_mask = ~f_mask
    f_denom = float(actual[f_mask].sum())
    u_denom = float(actual[u_mask].sum())
    avail_zero_mask = u_mask & (actual == 0.0)
    return {
        "n_obs": int(actual.size),
        "actual_sum": denom,
        "abs_err_sum": float(abs_err.sum()),
        "sq_err_sum": float((err ** 2).sum()),
        "signed_err_sum": float(err.sum()),
        "wk_abs_err_sum": float(np.abs(wk_err).sum()),
        "mae": float(abs_err.mean()),
        "rmse": float(math.sqrt(float((err ** 2).mean()))),
        "wape": float(abs_err.sum() / denom) if denom > 0.0 else None,
        "signed_bias": float(err.sum() / denom) if denom > 0.0 else None,
        "weekly_wape": float(np.abs(wk_err).sum() / denom) if denom > 0.0 else None,
        "undefined_reasons": ["ZERO_DENOMINATOR"] if denom <= 0.0 else [],
        "flagged_n": int(f_mask.sum()),
        "flagged_wape": float(abs_err[f_mask].sum() / f_denom) if f_denom > 0.0 else None,
        "unflagged_n": int(u_mask.sum()),
        "unflagged_wape": float(abs_err[u_mask].sum() / u_denom) if u_denom > 0.0 else None,
        "true_avail_zero_n": int(avail_zero_mask.sum()),
        "true_avail_zero_mae": float(abs_err[avail_zero_mask].mean()) if avail_zero_mask.any() else None,
    }


def apply_frozen_quantiles(
    pt: np.ndarray,
    actual: np.ndarray,
    q10: float,
    q50: float,
    q90: float,
    low_vol_mask: np.ndarray,
) -> dict[str, Any]:
    """Score nominal 80% intervals using strictly frozen pre-origin residual quantiles."""
    lo = np.maximum(0.0, pt + q10)
    md = np.maximum(0.0, pt + q50)
    hi = np.maximum(0.0, pt + q90)
    err = pt - actual
    act_sum = float(actual.sum())
    la, ll, lh = actual[low_vol_mask], lo[low_vol_mask], hi[low_vol_mask]
    return {
        "status": "FROZEN_PRE_ORIGIN_RESIDUAL_QUANTILES",
        "quantiles_used": {"q10": float(q10), "q50": float(q50), "q90": float(q90)},
        "n_valid": int(actual.size),
        "coverage_p10_p90": float(np.mean((actual >= lo) & (actual <= hi))),
        "mean_width_p10_p90": float(np.mean(hi - lo)),
        "pinball_p10": _pinball_loss(actual.ravel(), lo.ravel(), 0.10),
        "pinball_p50": _pinball_loss(actual.ravel(), md.ravel(), 0.50),
        "pinball_p90": _pinball_loss(actual.ravel(), hi.ravel(), 0.90),
        "signed_bias": float(err.sum() / act_sum) if act_sum > 0.0 else None,
        "low_vol_q0_coverage": float(np.mean((la >= ll) & (la <= lh))) if la.size else None,
        "low_vol_q0_mean_width": float(np.mean(lh - ll)) if la.size else None,
    }


def _align_and_join_targets(
    pred_store: np.ndarray,
    pred_prod: np.ndarray,
    target_dates: tuple[str, ...],
    t_store: np.ndarray,
    t_prod: np.ndarray,
    t_dt_str: np.ndarray,
    t_y: np.ndarray,
    t_o: np.ndarray,
) -> dict[str, Any]:
    """Explicit key join on (store_id, product_id, dt) — never row-position alone.

    Returns exact counts of matched, missing, unseen, duplicated, and out-of-period rows.
    """
    S = len(pred_store)
    H = len(target_dates)
    if len(pred_prod) != S:
        raise ValueError("PREDICTION_KEY_LENGTH_MISMATCH")
    expected_dt_set = set(target_dates)
    dt_to_h = {d: i for i, d in enumerate(target_dates)}
    entity_to_s = {(str(pred_store[i]), str(pred_prod[i])): i for i in range(S)}
    if len(entity_to_s) != S:
        raise ValueError("DUPLICATE_PREDICTION_ENTITIES")

    y_mat = np.full((S, H), np.nan, dtype=np.float64)
    o_mat = np.full((S, H), -1, dtype=np.int32)
    seen_mask = np.zeros((S, H), dtype=bool)

    dup_count = 0
    unseen_count = 0
    out_of_period_count = 0
    matched_count = 0

    for i in range(len(t_y)):
        d_s = str(t_dt_str[i])[:10]
        if d_s not in expected_dt_set:
            out_of_period_count += 1
            continue
        ent = (str(t_store[i]), str(t_prod[i]))
        si = entity_to_s.get(ent)
        if si is None:
            unseen_count += 1
            continue
        hi = dt_to_h[d_s]
        if seen_mask[si, hi]:
            dup_count += 1
            continue
        seen_mask[si, hi] = True
        y_mat[si, hi] = float(t_y[i])
        o_mat[si, hi] = int(t_o[i])
        matched_count += 1

    expected_total = S * H
    missing_count = int(expected_total - matched_count)
    return {
        "y_mat": y_mat,
        "o_mat": o_mat,
        "expected_total": int(expected_total),
        "matched_count": int(matched_count),
        "missing_count": missing_count,
        "unseen_count": int(unseen_count),
        "duplicate_count": int(dup_count),
        "out_of_period_count": int(out_of_period_count),
    }


def _atomic_claim_attempt(claim_path: Path, payload: dict[str, Any]) -> None:
    """Create a unique persistent attempt claim atomically via O_CREAT | O_EXCL."""
    claim_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    try:
        fd = os.open(str(claim_path), flags)
    except FileExistsError as exc:
        raise RuntimeError(f"DUPLICATE_OR_CONCURRENT_EVALUATION_CLAIMED: {claim_path}") from exc
    try:
        os.write(fd, json.dumps(payload, indent=2).encode("utf-8"))
    finally:
        os.close(fd)


def _update_claim_state(claim_path: Path, state: str, extra: dict[str, Any] | None = None) -> None:
    data = json.loads(claim_path.read_text(encoding="utf-8"))
    data["state"] = state
    data["transitions"].append({"state": state, "at_utc": _utc_now()})
    if extra:
        data.update(extra)
    tmp = claim_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, claim_path)


def _pkg_versions() -> dict[str, str]:
    out = {"python": platform.python_version()}
    for pkg in ("numpy", "pandas", "duckdb", "pydantic", "scipy"):
        try:
            out[pkg] = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            out[pkg] = "NOT_INSTALLED"
    return out


def _git_source_diff_digest(repo_root: Path) -> tuple[str, str]:
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo_root), check=True, capture_output=True, text=True).stdout.strip()
    diff = subprocess.run(
        ["git", "diff", "--", ".", ":!docs/assumptions.md"],
        cwd=str(repo_root), check=True, capture_output=True,
    ).stdout
    return head, hashlib.sha256(diff).hexdigest()


def _paired_series_bootstrap_1f(
    cand_ae: np.ndarray, ref_ae: np.ndarray, act: np.ndarray, *, n_boot: int = 1000, seed: int = 42
) -> dict[str, Any]:
    S = len(act)
    rng = np.random.default_rng(seed)
    deltas = np.empty(n_boot, dtype=np.float64)
    rel_imps = np.empty(n_boot, dtype=np.float64)
    undef, undef_rel = 0, 0
    for b in range(n_boot):
        idx = rng.integers(0, S, size=S)
        d = float(act[idx].sum())
        if d <= 0.0:
            undef += 1
            deltas[b] = np.nan
            rel_imps[b] = np.nan
            continue
        cw = float(cand_ae[idx].sum() / d)
        rw = float(ref_ae[idx].sum() / d)
        deltas[b] = cw - rw
        if rw > 0.0:
            rel_imps[b] = (rw - cw) / rw
        else:
            undef_rel += 1
            rel_imps[b] = np.nan
    vd = deltas[np.isfinite(deltas)]
    vr = rel_imps[np.isfinite(rel_imps)]
    tot_a = float(act.sum())
    obs_cw = float(cand_ae.sum() / tot_a) if tot_a > 0.0 else None
    obs_rw = float(ref_ae.sum() / tot_a) if tot_a > 0.0 else None
    obs_diff = (obs_cw - obs_rw) if (obs_cw is not None and obs_rw is not None) else None
    obs_rel = ((obs_rw - obs_cw) / obs_rw) if (obs_cw is not None and obs_rw is not None and obs_rw > 0.0) else None
    return {
        "method": "paired_series_bootstrap",
        "n_boot": n_boot,
        "seed": seed,
        "undefined_replicates": int(undef),
        "undefined_relative_replicates": int(undef_rel),
        "obs_delta_cand_minus_ref": obs_diff,
        "ci95_low": float(np.quantile(vd, 0.025)) if vd.size else None,
        "ci95_high": float(np.quantile(vd, 0.975)) if vd.size else None,
        "obs_rel_improvement": obs_rel,
        "rel_imp_ci95_low": float(np.quantile(vr, 0.025)) if vr.size else None,
        "rel_imp_ci95_high": float(np.quantile(vr, 0.975)) if vr.size else None,
        "empirical_freq_beats_zero": float(np.mean(vr > 0.0)) if vr.size else None,
        "empirical_freq_beats_1pct": float(np.mean(vr > 0.01)) if vr.size else None,
        "interpretation": "empirical_resampling_frequency_not_posterior_probability",
    }


def _paired_store_cluster_bootstrap(
    cand_ae: np.ndarray, ref_ae: np.ndarray, act: np.ndarray, store_ids: np.ndarray, *, n_boot: int = 1000, seed: int = 42
) -> dict[str, Any]:
    uniq_stores, inv = np.unique(store_ids, return_inverse=True)
    G = len(uniq_stores)
    c_grp = np.bincount(inv, weights=cand_ae, minlength=G)
    r_grp = np.bincount(inv, weights=ref_ae, minlength=G)
    a_grp = np.bincount(inv, weights=act, minlength=G)
    rng = np.random.default_rng(seed)
    deltas = np.empty(n_boot, dtype=np.float64)
    rel_imps = np.empty(n_boot, dtype=np.float64)
    undef, undef_rel = 0, 0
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
    tot_a = float(a_grp.sum())
    obs_cw = float(c_grp.sum() / tot_a) if tot_a > 0.0 else None
    obs_rw = float(r_grp.sum() / tot_a) if tot_a > 0.0 else None
    obs_diff = (obs_cw - obs_rw) if (obs_cw is not None and obs_rw is not None) else None
    obs_rel = ((obs_rw - obs_cw) / obs_rw) if (obs_cw is not None and obs_rw is not None and obs_rw > 0.0) else None
    return {
        "method": "paired_store_cluster_bootstrap",
        "n_store_clusters": int(G),
        "n_boot": n_boot,
        "seed": seed,
        "undefined_replicates": int(undef),
        "undefined_relative_replicates": int(undef_rel),
        "obs_delta_cand_minus_ref": obs_diff,
        "ci95_low": float(np.quantile(vd, 0.025)) if vd.size else None,
        "ci95_high": float(np.quantile(vd, 0.975)) if vd.size else None,
        "obs_rel_improvement": obs_rel,
        "rel_imp_ci95_low": float(np.quantile(vr, 0.025)) if vr.size else None,
        "rel_imp_ci95_high": float(np.quantile(vr, 0.975)) if vr.size else None,
        "empirical_freq_beats_zero": float(np.mean(vr > 0.0)) if vr.size else None,
        "empirical_freq_beats_1pct": float(np.mean(vr > 0.01)) if vr.size else None,
        "interpretation": "empirical_resampling_frequency_not_posterior_probability",
    }


def cmd_prepare(args: argparse.Namespace) -> None:
    repo_root = Path(args.repo_root).resolve()
    guard_payload = verify_independent_guard(Path(args.guard_script), repo_root)

    # Import frozen prediction helpers ONLY after guard passes
    from scripts.evaluate_frozen_holdout import _predict_all_candidates

    train_pq = Path(args.train_parquet)
    if train_pq.name.lower() == "eval.parquet":
        raise PermissionError("PREPARE_CANNOT_OPEN_EVAL_PARQUET")
    fsize = train_pq.stat().st_size
    fsha = _sha256_file(train_pq)
    if fsize != EXPECTED_TRAIN_BYTES or fsha != EXPECTED_TRAIN_SHA256:
        raise ValueError(f"TRAIN_FILE_MISMATCH: size={fsize} sha={fsha}")

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    split = int(args.split)
    cal_split = int(args.cal_split)
    if split not in (83, 90):
        raise ValueError("split must be 90 (unseen forecast prep) or 83 (fold-83 rehearsal)")
    if cal_split != split - 7:
        raise ValueError(f"cal_split must equal split - 7 ({split - 7})")

    t0 = time.perf_counter()
    import duckdb
    con = duckdb.connect(config={"threads": 4, "memory_limit": "2GB"})
    try:
        pq = str(train_pq).replace("\\", "/")
        con.execute(f"CREATE VIEW src AS SELECT * FROM read_parquet('{pq}')")
        null_n = int(con.execute(
            "SELECT count(*) FROM src WHERE store_id IS NULL OR product_id IS NULL OR dt IS NULL "
            "OR sale_amount IS NULL OR stock_hour6_22_cnt IS NULL"
        ).fetchone()[0])
        if null_n != 0:
            raise ValueError(f"TRAIN_NULL_ROWS: {null_n}")
        data = con.execute("""
            SELECT store_id, product_id, cast(dt as date) AS d, sale_amount AS y, stock_hour6_22_cnt AS o
            FROM src
            ORDER BY store_id, product_id, d
        """).fetchnumpy()
    finally:
        con.close()

    S, n_days = 50000, 90
    panel_check = validate_panel_integrity(
        data["store_id"], data["product_id"], data["d"],
        np.asarray(data["y"], dtype=np.float64), np.asarray(data["o"], dtype=np.int32),
        expected_series=S, expected_days=n_days,
        expected_start_date="2024-03-28", expected_end_date="2024-06-25",
    )

    y_all = np.asarray(data["y"], dtype=np.float64).reshape(S, n_days)
    o_all = np.asarray(data["o"], dtype=np.int32).reshape(S, n_days)
    s_keys = data["store_id"].reshape(S, n_days)[:, 0]
    p_keys = data["product_id"].reshape(S, n_days)[:, 0]

    # Pre-declared low-volume quartile mask from days 1..62 (strictly <= earliest origin)
    mean_vol_62 = y_all[:, :62].mean(axis=1)
    q_vol = np.quantile(mean_vol_62, [0.25, 0.5, 0.75])
    vol_tier = np.digitize(mean_vol_62, q_vol)
    low_vol_mask = vol_tier == 0

    # Calibration predictions strictly from preceding origin (cal_split = split - 7)
    preds_cal, _ = _predict_all_candidates(y_all, o_all, split=cal_split, batch_size=5000)
    actual_cal = y_all[:, cal_split : cal_split + 7]
    cal_quantiles: dict[str, dict[str, dict[str, float]]] = {}
    for m in INTERVAL_MODELS:
        d_res = actual_cal - preds_cal[m]
        w_res = actual_cal.sum(axis=1) - preds_cal[m].sum(axis=1)
        qd = np.quantile(d_res, [0.10, 0.50, 0.90])
        qw = np.quantile(w_res, [0.10, 0.50, 0.90])
        cal_quantiles[m] = {
            "daily": {"q10": float(qd[0]), "q50": float(qd[1]), "q90": float(qd[2])},
            "weekly": {"q10": float(qw[0]), "q50": float(qw[1]), "q90": float(qw[2])},
        }

    # Generate sealed predictions for target origin
    preds_tgt, _ = _predict_all_candidates(y_all, o_all, split=split, batch_size=5000)
    for c in CANDIDATE_ORDER:
        arr = preds_tgt[c]
        if arr.shape != (S, 7) or not np.all(np.isfinite(arr)) or np.any(arr < 0.0):
            raise ValueError(f"INVALID_PREDICTIONS_FOR_{c}")

    start_dt = date(2024, 3, 28) + timedelta(days=split)
    target_dates = tuple((start_dt + timedelta(days=i)).isoformat() for i in range(7))

    npz_payload: dict[str, np.ndarray] = {
        "store_id": s_keys,
        "product_id": p_keys,
        "vol_tier": vol_tier.astype(np.int32),
        "low_vol_mask": low_vol_mask.astype(np.bool_),
    }
    pred_hashes: dict[str, str] = {}
    for c in CANDIDATE_ORDER:
        arr = preds_tgt[c].astype(np.float64)
        npz_payload[f"pred_{c}"] = arr
        pred_hashes[c] = hashlib.sha256(arr.tobytes(order="C")).hexdigest()

    npz_path = out_dir / "sealed_predictions.npz"
    np.savez(npz_path, **npz_payload)
    npz_sha = _sha256_file(npz_path)

    head_sha, diff_sha = _git_source_diff_digest(repo_root)
    cfg = json.loads((repo_root / DEFAULT_CONFIG_REL).read_text(encoding="utf-8"))
    manifest = {
        "manifest_version": "1.0.0",
        "runner_version": RUNNER_VERSION,
        "mode": "UNSEEN_EVAL_SEALED" if split == 90 else "DEVELOPMENT_REHEARSAL_ONLY",
        "created_at_utc": _utc_now(),
        "dataset_id": "Dingdong-Inc/FreshRetailNet-50K",
        "dataset_revision": DATASET_REVISION,
        "train_parquet_bytes": fsize,
        "train_parquet_sha256": fsha,
        "panel_validation": panel_check,
        "origin_split_train_days": split,
        "calibration_split_train_days": cal_split,
        "target_dates": list(target_dates),
        "candidate_order": list(CANDIDATE_ORDER),
        "forecasts_per_candidate": S * 7,
        "total_forecasts": S * 7 * len(CANDIDATE_ORDER),
        "sealed_npz_filename": npz_path.name,
        "sealed_npz_sha256": npz_sha,
        "prediction_array_sha256": pred_hashes,
        "calibration_quantiles_frozen": cal_quantiles,
        "production_eligible": False,
        "promotion_status": "RESEARCH_ONLY_NOT_PROMOTED",
        "git_head_sha": head_sha,
        "source_diff_sha256": diff_sha,
        "guard_config_sha256": guard_payload["config_sha256"],
        "implementation_sha256": {
            **cfg["implementation_sha256"],
            "scripts/evaluate_unseen_once.py": _sha256_file(Path(__file__)),
            "verify_uc4_freeze.py": VERIFY_GUARD_SHA256,
        },
        "bootstrap_recipe": cfg["bootstrap"],
        "package_versions": _pkg_versions(),
        "operational_assumptions": (
            "Assumes day-90 (2024-06-25) normalized observed sales and stockout hours are fully known "
            "at the frozen forecast origin before predicting 2024-06-26..2024-07-02."
        ),
        "wall_sec": round(time.perf_counter() - t0, 2),
    }
    manifest_path = out_dir / "prediction-manifest.json"
    manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
    manifest_path.write_bytes(manifest_bytes)
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest().lower()

    # Independent pre-score log written BEFORE any holdout file is opened
    pre_log = {
        "recorded_at_utc": _utc_now(),
        "manifest_sha256": manifest_sha,
        "sealed_npz_sha256": npz_sha,
        "origin_split_train_days": split,
        "target_dates": list(target_dates),
        "holdout_accessed": False,
    }
    (out_dir / "pre-score-log.json").write_text(json.dumps(pre_log, indent=2), encoding="utf-8")
    print(json.dumps({"status": "PREPARED_AND_SEALED", "manifest_sha256": manifest_sha, "sealed_npz_sha256": npz_sha, "target_dates": list(target_dates), "wall_sec": manifest["wall_sec"]}, indent=2))


def cmd_validate_schema(args: argparse.Namespace) -> None:
    repo_root = Path(args.repo_root).resolve()
    verify_independent_guard(Path(args.guard_script), repo_root)
    pq_path = Path(args.eval_parquet)
    fsize = pq_path.stat().st_size
    fsha = _sha256_file(pq_path)

    import duckdb
    con = duckdb.connect(config={"threads": 4, "memory_limit": "2GB"})
    try:
        pq = str(pq_path).replace("\\", "/")
        con.execute(f"CREATE VIEW ev AS SELECT * FROM read_parquet('{pq}')")
        schema = [(r[0], r[1]) for r in con.execute("DESCRIBE ev").fetchall()]
        cols = {r[0] for r in schema}
        n_rows = int(con.execute("SELECT count(*) FROM ev").fetchone()[0])
        min_dt, max_dt, n_dt = con.execute("SELECT min(cast(dt as date)), max(cast(dt as date)), count(DISTINCT cast(dt as date)) FROM ev").fetchone()
        n_pairs = int(con.execute("SELECT count(DISTINCT (store_id, product_id)) FROM ev").fetchone()[0])
        null_sale = int(con.execute("SELECT count(*) FROM ev WHERE sale_amount IS NULL").fetchone()[0]) if "sale_amount" in cols else -1
        null_so = int(con.execute("SELECT count(*) FROM ev WHERE stock_hour6_22_cnt IS NULL").fetchone()[0]) if "stock_hour6_22_cnt" in cols else -1
        dup_n = int(con.execute("SELECT count(*) - count(DISTINCT (store_id, product_id, cast(dt as date))) FROM ev").fetchone()[0])
        dt_counts = [(str(r[0]), int(r[1])) for r in con.execute("SELECT cast(dt as date), count(*) FROM ev GROUP BY 1 ORDER BY 1").fetchall()]
    finally:
        con.close()

    missing_cols = sorted(REQUIRED_TARGET_COLS - cols)
    report = {
        "file_bytes": fsize,
        "file_sha256": fsha,
        "schema": schema,
        "missing_required_columns": missing_cols,
        "total_rows": n_rows,
        "unique_pairs": n_pairs,
        "min_date": str(min_dt),
        "max_date": str(max_dt),
        "distinct_dates": int(n_dt),
        "rows_per_date": dt_counts,
        "null_sale_amount": null_sale,
        "null_stock_hour6_22_cnt": null_so,
        "duplicate_key_rows": dup_n,
        "compatible_required_cols": len(missing_cols) == 0 and null_sale == 0 and null_so == 0 and dup_n == 0,
    }
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))


def score_from_arrays(
    manifest: dict[str, Any],
    npz_data: dict[str, np.ndarray],
    y_mat: np.ndarray,
    o_mat: np.ndarray,
    *,
    join_summary: dict[str, int],
    eval_file_meta: dict[str, Any],
    classification: str,
) -> dict[str, Any]:
    """Pure score-only function: NEVER imports or invokes training or prediction helpers."""
    if not (np.all(np.isfinite(y_mat)) and np.all(y_mat >= 0.0)):
        raise ValueError("NON_FINITE_OR_NEGATIVE_TARGETS")
    stockout_mat = o_mat > 0
    low_vol_mask = npz_data["low_vol_mask"].astype(bool)
    vol_tier = npz_data["vol_tier"].astype(np.int32)
    store_ids = npz_data["store_id"]
    cal_q = manifest["calibration_quantiles_frozen"]

    metrics_by_cand: dict[str, Any] = {}
    for c in CANDIDATE_ORDER:
        pt = npz_data[f"pred_{c}"]
        metrics_by_cand[c] = compute_pure_metrics(pt, y_mat, stockout_mat)

    # Intervals using strictly frozen pre-origin quantiles
    intervals: dict[str, Any] = {}
    for m in INTERVAL_MODELS:
        pt = npz_data[f"pred_{m}"]
        qd = cal_q[m]["daily"]
        qw = cal_q[m]["weekly"]
        intervals[m] = {
            "daily": apply_frozen_quantiles(pt, y_mat, qd["q10"], qd["q50"], qd["q90"], low_vol_mask),
            "weekly": apply_frozen_quantiles(pt.sum(axis=1), y_mat.sum(axis=1), qw["q10"], qw["q50"], qw["q90"], low_vol_mask),
        }

    # Pre-declared days 1..62 volume quartile slices (for key models)
    vol_slices: dict[str, Any] = {}
    for q in range(4):
        qm = vol_tier == q
        vol_slices[f"Q{q}"] = {
            "n_series": int(qm.sum()),
            **{
                m: {
                    "wape": compute_pure_metrics(npz_data[f"pred_{m}"][qm], y_mat[qm], stockout_mat[qm])["wape"],
                    "signed_bias": compute_pure_metrics(npz_data[f"pred_{m}"][qm], y_mat[qm], stockout_mat[qm])["signed_bias"],
                }
                for m in INTERVAL_MODELS
            },
        }

    # Bootstraps (seed=42, n_boot=1000)
    act_s = y_mat.sum(axis=1)
    ae_rsh = np.abs(npz_data["pred_ridge_stockout_hist"] - y_mat).sum(axis=1)
    ae_ses = np.abs(npz_data["pred_ses"] - y_mat).sum(axis=1)
    ae_lwm = np.abs(npz_data["pred_last_week_mean"] - y_mat).sum(axis=1)
    n_boot = int(manifest["bootstrap_recipe"]["repetitions"])
    seed = int(manifest["bootstrap_recipe"]["random_seed"])

    # Diagnostic 1-origin simplicity check (development selection remains unchanged: SES)
    from contracts.forecasting import ForecastMetricSummary
    from engines.forecasting.metrics import MODEL_COMPLEXITY_RANK, select_champion_model
    sel_rows = [
        ForecastMetricSummary(
            model_id=c,
            horizon_days=7,
            n_obs=metrics_by_cand[c]["n_obs"],
            wape=metrics_by_cand[c]["wape"],
            mae=metrics_by_cand[c]["mae"],
            bias=metrics_by_cand[c]["signed_bias"],
            availability_rate=1.0,
        )
        for c in CANDIDATE_ORDER
    ]
    diag_winner, diag_rationale = select_champion_model(sel_rows, tie_rel_tol=0.01)

    return {
        "classification": classification,
        "scored_at_utc": _utc_now(),
        "runner_version": RUNNER_VERSION,
        "dataset_id": manifest["dataset_id"],
        "dataset_revision": manifest["dataset_revision"],
        "eval_file": eval_file_meta,
        "target_dates": manifest["target_dates"],
        "join_summary": join_summary,
        "primary_development_selected": "ses",
        "primary_challenger": "ridge_stockout_hist",
        "reference_baseline": "last_week_mean",
        "metrics_by_candidate": metrics_by_cand,
        "relative_vs_ses_and_reference": {
            c: {
                "daily_wape_minus_ses": (
                    metrics_by_cand[c]["wape"] - metrics_by_cand["ses"]["wape"]
                    if metrics_by_cand[c]["wape"] is not None and metrics_by_cand["ses"]["wape"] is not None
                    else None
                ),
                "daily_wape_minus_last_week_mean": (
                    metrics_by_cand[c]["wape"] - metrics_by_cand["last_week_mean"]["wape"]
                    if metrics_by_cand[c]["wape"] is not None and metrics_by_cand["last_week_mean"]["wape"] is not None
                    else None
                ),
            }
            for c in CANDIDATE_ORDER
        },
        "intervals_nominal_80pct": intervals,
        "volume_quartile_slices_days_1_62": vol_slices,
        "bootstrap_series_level": {
            "daily_ridge_stockout_vs_last_week_mean": _paired_series_bootstrap_1f(ae_rsh, ae_lwm, act_s, n_boot=n_boot, seed=seed),
            "daily_ridge_stockout_vs_ses": _paired_series_bootstrap_1f(ae_rsh, ae_ses, act_s, n_boot=n_boot, seed=seed),
        },
        "bootstrap_store_cluster": {
            "daily_ridge_stockout_vs_last_week_mean": _paired_store_cluster_bootstrap(ae_rsh, ae_lwm, act_s, store_ids, n_boot=n_boot, seed=seed),
            "daily_ridge_stockout_vs_ses": _paired_store_cluster_bootstrap(ae_rsh, ae_ses, act_s, store_ids, n_boot=n_boot, seed=seed),
        },
        "single_origin_diagnostic_selector": {
            "raw_error_leader": min(sel_rows, key=lambda r: r.wape if r.wape is not None else math.inf).model_id,
            "simplicity_winner_1pct_diagnostic_only": diag_winner,
            "rationale": diag_rationale,
            "complexity_ranks": {c: MODEL_COMPLEXITY_RANK[c] for c in CANDIDATE_ORDER},
        },
        "production_eligible": False,
        "caveat": (
            "Measures normalized observed sales over a single 7-day forecast origin. "
            "No claims about latent demand, physical stock, causal elasticity, price uplift, "
            "ROI, production safety, or retailer generalization."
        ),
    }


def cmd_score(args: argparse.Namespace) -> None:
    if args.authorization_phrase != REQUIRED_AUTH_PHRASE:
        raise PermissionError("UNAUTHORIZED_SCORE_INVOCATION: exact authorization phrase required")

    repo_root = Path(args.repo_root).resolve()
    verify_independent_guard(Path(args.guard_script), repo_root)

    pred_dir = Path(args.pred_dir)
    manifest_path = pred_dir / "prediction-manifest.json"
    manifest_bytes = manifest_path.read_bytes()
    actual_manifest_sha = hashlib.sha256(manifest_bytes).hexdigest().lower()
    if actual_manifest_sha != args.expected_manifest_sha256.lower():
        raise ValueError(f"MANIFEST_SHA_MISMATCH: expected={args.expected_manifest_sha256} actual={actual_manifest_sha}")
    manifest = json.loads(manifest_bytes.decode("utf-8"))

    npz_path = pred_dir / manifest["sealed_npz_filename"]
    actual_npz_sha = _sha256_file(npz_path)
    if actual_npz_sha != manifest["sealed_npz_sha256"]:
        raise ValueError(f"SEALED_NPZ_SHA_MISMATCH: expected={manifest['sealed_npz_sha256']} actual={actual_npz_sha}")

    # Atomic unique claim lock outside the report folder
    claim_path = Path(args.claim_file)
    _atomic_claim_attempt(claim_path, {
        "state": "CLAIMED",
        "dataset_revision": manifest["dataset_revision"],
        "protocol_id": "uc4-frn-frozen-eval",
        "manifest_sha256": actual_manifest_sha,
        "created_at_utc": _utc_now(),
        "transitions": [{"state": "CLAIMED", "at_utc": _utc_now()}],
    })

    try:
        _update_claim_state(claim_path, "VALIDATING")
        with np.load(npz_path, allow_pickle=False) as loaded:
            npz_data = {k: loaded[k] for k in loaded.files}
        for c in CANDIDATE_ORDER:
            h = hashlib.sha256(npz_data[f"pred_{c}"].tobytes(order="C")).hexdigest()
            if h != manifest["prediction_array_sha256"][c]:
                raise ValueError(f"PREDICTION_ARRAY_HASH_MISMATCH: {c}")

        # Re-verify guard immediately before opening target labels
        verify_independent_guard(Path(args.guard_script), repo_root)

        eval_pq = Path(args.eval_parquet)
        eval_bytes = eval_pq.stat().st_size
        eval_sha = _sha256_file(eval_pq)
        target_dates = tuple(manifest["target_dates"])

        import duckdb
        con = duckdb.connect(config={"threads": 4, "memory_limit": "2GB"})
        try:
            pq = str(eval_pq).replace("\\", "/")
            con.execute(f"CREATE VIEW ev AS SELECT * FROM read_parquet('{pq}')")
            cols = {r[0] for r in con.execute("DESCRIBE ev").fetchall()}
            missing_cols = sorted(REQUIRED_TARGET_COLS - cols)
            if missing_cols:
                raise ValueError(f"INCOMPATIBLE_EVAL_SCHEMA_MISSING: {missing_cols}")
            t_data = con.execute("""
                SELECT store_id, product_id, cast(dt as varchar) AS dt_str, sale_amount AS y, stock_hour6_22_cnt AS o
                FROM ev
            """).fetchnumpy()
        finally:
            con.close()

        join_res = _align_and_join_targets(
            npz_data["store_id"], npz_data["product_id"], target_dates,
            t_data["store_id"], t_data["product_id"], t_data["dt_str"],
            np.asarray(t_data["y"], dtype=np.float64), np.asarray(t_data["o"], dtype=np.int32),
        )
        if join_res["missing_count"] != 0 or join_res["duplicate_count"] != 0:
            raise ValueError(f"EVAL_KEY_JOIN_FAILED: { {k: v for k, v in join_res.items() if k not in ('y_mat', 'o_mat')} }")
        if join_res["unseen_count"] != 0 or join_res["out_of_period_count"] != 0:
            # Explicit note: fail closed if unexpected target rows appear unless documented
            raise ValueError(f"UNEXPLAINED_TARGET_ROWS: { {k: v for k, v in join_res.items() if k not in ('y_mat', 'o_mat')} }")

        _update_claim_state(claim_path, "SCORING", {"eval_file_sha256": eval_sha, "eval_file_bytes": eval_bytes})
        result = score_from_arrays(
            manifest,
            npz_data,
            join_res["y_mat"],
            join_res["o_mat"],
            join_summary={k: v for k, v in join_res.items() if k not in ("y_mat", "o_mat")},
            eval_file_meta={"bytes": eval_bytes, "sha256": eval_sha, "filename": eval_pq.name},
            classification=args.classification,
        )
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
        _update_claim_state(claim_path, "COMPLETED", {"result_sha256": _sha256_file(out_path)})
        print(json.dumps({
            "status": "SCORED_ONCE_COMPLETED",
            "classification": result["classification"],
            "result_path": str(out_path),
            "result_sha256": _sha256_file(out_path),
            "wape_summary": {c: result["metrics_by_candidate"][c]["wape"] for c in CANDIDATE_ORDER},
        }, indent=2))
    except Exception as exc:
        _update_claim_state(claim_path, "FAILED", {"error": f"{type(exc).__name__}: {exc}"})
        raise


def cmd_render(args: argparse.Namespace) -> None:
    res = json.loads(Path(args.result_json).read_text(encoding="utf-8"))
    lines = [
        f"# UC4 Phase 4-V Evaluation Report ({res['classification']})",
        "",
        f"- **Dataset:** `{res['dataset_id']}` (revision `{res['dataset_revision']}`)",
        f"- **Target window:** `{res['target_dates'][0]}` to `{res['target_dates'][-1]}` (single origin)",
        f"- **Scored at (UTC):** `{res['scored_at_utc']}`",
        f"- **Production eligible:** `{res['production_eligible']}`",
        "",
        "## All Seven Frozen Candidates",
        "",
        "| Model | Daily WAPE | Weekly WAPE | MAE | RMSE | Signed Bias | Δ vs SES | Δ vs LWM |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for c in CANDIDATE_ORDER:
        m = res["metrics_by_candidate"][c]
        r = res["relative_vs_ses_and_reference"][c]
        lines.append(
            f"| `{c}` | {m['wape']:.6f} | {m['weekly_wape']:.6f} | {m['mae']:.6f} | {m['rmse']:.6f} | "
            f"{m['signed_bias']:+.6f} | {r['daily_wape_minus_ses']:+.6f} | {r['daily_wape_minus_last_week_mean']:+.6f} |"
        )
    lines += [
        "",
        "## Nominal 80% Intervals (Frozen Pre-Origin Residual Quantiles)",
        "",
        "| Model | Daily Coverage | Daily Width | Daily P10/P50/P90 Pinball | Weekly Coverage | Weekly Width |",
        "|---|---:|---:|---|---:|---:|",
    ]
    for m in INTERVAL_MODELS:
        d = res["intervals_nominal_80pct"][m]["daily"]
        w = res["intervals_nominal_80pct"][m]["weekly"]
        lines.append(
            f"| `{m}` | {d['coverage_p10_p90']:.4f} | {d['mean_width_p10_p90']:.4f} | "
            f"{d['pinball_p10']:.4f} / {d['pinball_p50']:.4f} / {d['pinball_p90']:.4f} | "
            f"{w['coverage_p10_p90']:.4f} | {w['mean_width_p10_p90']:.4f} |"
        )
    lines += ["", "## Caveats", "", res["caveat"]]
    out_md = Path(args.out)
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({"status": "RENDERED", "out": str(out_md)}, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="Separate one-time unseen evaluation runner (Phase 4-V)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_prep = sub.add_parser("prepare")
    p_prep.add_argument("--repo-root", default=".")
    p_prep.add_argument("--guard-script", required=True)
    p_prep.add_argument("--train-parquet", required=True)
    p_prep.add_argument("--out-dir", required=True)
    p_prep.add_argument("--split", type=int, default=90)
    p_prep.add_argument("--cal-split", type=int, default=83)

    p_val = sub.add_parser("validate-schema")
    p_val.add_argument("--repo-root", default=".")
    p_val.add_argument("--guard-script", required=True)
    p_val.add_argument("--eval-parquet", required=True)
    p_val.add_argument("--out", default=None)

    p_score = sub.add_parser("score")
    p_score.add_argument("--repo-root", default=".")
    p_score.add_argument("--guard-script", required=True)
    p_score.add_argument("--pred-dir", required=True)
    p_score.add_argument("--expected-manifest-sha256", required=True)
    p_score.add_argument("--eval-parquet", required=True)
    p_score.add_argument("--claim-file", required=True)
    p_score.add_argument("--authorization-phrase", required=True)
    p_score.add_argument("--classification", default="ONE_TIME_UNSEEN_EVALUATION")
    p_score.add_argument("--out", required=True)

    p_ren = sub.add_parser("render")
    p_ren.add_argument("--result-json", required=True)
    p_ren.add_argument("--out", required=True)

    args = parser.parse_args()
    {"prepare": cmd_prepare, "validate-schema": cmd_validate_schema, "score": cmd_score, "render": cmd_render}[args.cmd](args)


if __name__ == "__main__":
    main()
