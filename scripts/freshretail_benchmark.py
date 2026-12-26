"""Memory-bounded, truly resumable full-panel (50,000 series) FreshRetailNet-50K benchmark (Phase 4-R).

Key guarantees:
- Pure numerical functions import cleanly WITHOUT DuckDB (lazy import inside loader only).
- Zero personal absolute paths; all inputs passed via explicit CLI arguments.
- Runtime ValueError/PermissionError checks (safe even under `python -O`).
- NEVER opens, reads, profiles, or references eval.parquet.
- Exact two-pass Chan variance + Householder QR pooled direct Ridge (no explicit inversion).
- Real checkpoint/resume binding file_sha256, code_version, fold, config_hash, and feature_schema.
- Computes actual `select_champion_model` winner alongside raw error leader (`ridge_stockout_hist`).
- True equal-fold paired series-level bootstrap (aligned across all 4 folds, keeping 7 days together)
  PLUS separately labelled pooled bootstrap, comparing `ridge_stockout_hist` vs `ses` and `last_week_mean`.
- Separate past-OOS-residual P10/P50/P90 daily & weekly intervals for `last_week_mean`, `ses`, and
  `ridge_stockout_hist` (using direct 7-day totals for weekly residuals, never summed daily quantiles).
"""
from __future__ import annotations

import argparse
import os
import tempfile
import ctypes
from ctypes import wintypes
from datetime import UTC, datetime
import hashlib
import json
import math
from pathlib import Path
import time
from typing import Any

import numpy as np
import pandas as pd

from contracts.forecasting import ForecastMetricSummary
from engines.forecasting.metrics import MODEL_COMPLEXITY_RANK, pinball_loss, select_champion_model
from engines.forecasting.regression import fit_ridge, predict_ridge

BENCHMARK_CODE_VERSION = "frn-benchmark@2.0.1"
EXPECTED_SHA = "6706832db892bbae4969c19d87e07975d2543d2ba7d7d4756360654785de5a3d"
EXPECTED_BYTES = 106436287
DEFAULT_BATCH_SIZE = 5000
LAGS = (1, 2, 3, 7, 14, 21, 28)
ROLL_WINDOWS = (7, 14, 28)
BASE_FEATURES = tuple(f"lag_{k}" for k in LAGS) + tuple(f"rolling_mean_{w}" for w in ROLL_WINDOWS)
STOCKOUT_EXTRA_FEATURES = (
    "stockout_flag_lag_1",
    "stockout_hrs_lag_1",
    "stockout_hrs_mean_7",
    "stockout_freq_28d",
)
STOCKOUT_FEATURES = BASE_FEATURES + STOCKOUT_EXTRA_FEATURES
CANDIDATES = (
    "seasonal_naive",
    "last_week_mean",
    "ses",
    "sba",
    "ridge_direct",
    "ridge_stockout_hist",
    "ridge_avail_only",
)
INTERVAL_MODELS = ("last_week_mean", "ses", "ridge_stockout_hist")
FOLDS = (62, 69, 76, 83)


def peak_rss_mb() -> float | None:
    """Return peak working set memory in MB on Windows via properly typed ctypes psapi."""
    try:
        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

        pmc = PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        if psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
            return round(pmc.PeakWorkingSetSize / (1024 * 1024), 2)
    except Exception:
        pass
    return None


def _build_features_matrix(
    y: np.ndarray,
    o: np.ndarray,
    t_idx: np.ndarray,
    *,
    include_stockout: bool = False,
) -> np.ndarray:
    """Point-in-time feature matrix (ONLY indices <= t are ever read)."""
    S = y.shape[0]
    T = len(t_idx)
    n_feat = len(STOCKOUT_FEATURES) if include_stockout else len(BASE_FEATURES)
    X = np.empty((S * T, n_feat), dtype=np.float64)
    col = 0
    for k in LAGS:
        X[:, col] = y[:, t_idx - k + 1].ravel()
        col += 1
    for w in ROLL_WINDOWS:
        vals = np.column_stack([y[:, int(i) - w + 1 : int(i) + 1].mean(axis=1) for i in t_idx])
        X[:, col] = vals.ravel()
        col += 1
    if include_stockout:
        o_flag = (o > 0).astype(np.float64)
        X[:, col] = o_flag[:, t_idx].ravel()
        col += 1
        X[:, col] = o[:, t_idx].astype(np.float64).ravel()
        col += 1
        h7 = np.column_stack([o[:, int(i) - 6 : int(i) + 1].mean(axis=1) for i in t_idx])
        X[:, col] = h7.ravel()
        col += 1
        f28 = np.column_stack([o_flag[:, int(i) - 27 : int(i) + 1].mean(axis=1) for i in t_idx])
        X[:, col] = f28.ravel()
        col += 1
    return X


def fit_streaming_qr_ridge(
    y_all: np.ndarray,
    o_all: np.ndarray,
    *,
    split: int,
    h: int,
    alpha: float = 10.0,
    include_stockout: bool = False,
    avail_only_targets: bool = False,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, float, int]:
    """Exact pooled direct Ridge via two-pass Chan variance + Householder QR reduction."""
    if split <= 28 or h < 1 or h >= split - 27:
        raise ValueError(f"Invalid split={split} or horizon h={h}")
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")
    S = y_all.shape[0]
    t_idx = np.arange(27, split - h)
    if int(t_idx.max() + h) >= split:
        raise RuntimeError("Temporal leakage guard triggered")
    p = len(STOCKOUT_FEATURES) if include_stockout else len(BASE_FEATURES)

    n_total = 0
    feat_mean = np.zeros(p, dtype=np.float64)
    feat_m2 = np.zeros(p, dtype=np.float64)
    y_sum = 0.0

    for start in range(0, S, batch_size):
        end = min(S, start + batch_size)
        yb = y_all[start:end]
        ob = o_all[start:end]
        Xb = _build_features_matrix(yb, ob, t_idx, include_stockout=include_stockout)
        tb = yb[:, t_idx + h].ravel()
        if avail_only_targets:
            mask = ob[:, t_idx + h].ravel() == 0
            Xb = Xb[mask]
            tb = tb[mask]
        nb = tb.shape[0]
        if nb == 0:
            continue
        b_mean = Xb.mean(axis=0)
        b_m2 = np.sum((Xb - b_mean) ** 2, axis=0)
        if n_total == 0:
            feat_mean = b_mean
            feat_m2 = b_m2
            n_total = nb
        else:
            delta = b_mean - feat_mean
            new_n = n_total + nb
            feat_mean = feat_mean + delta * (nb / new_n)
            feat_m2 = feat_m2 + b_m2 + (delta ** 2) * (n_total * nb / new_n)
            n_total = new_n
        y_sum += float(tb.sum())

    if n_total < 2:
        raise ValueError(f"Insufficient training rows ({n_total})")
    feat_std = np.sqrt(feat_m2 / n_total)
    safe_std = np.where(feat_std > 1e-12, feat_std, 1.0)
    intercept = y_sum / n_total

    R_acc: np.ndarray | None = None
    for start in range(0, S, batch_size):
        end = min(S, start + batch_size)
        yb = y_all[start:end]
        ob = o_all[start:end]
        Xb = _build_features_matrix(yb, ob, t_idx, include_stockout=include_stockout)
        tb = yb[:, t_idx + h].ravel()
        if avail_only_targets:
            mask = ob[:, t_idx + h].ravel() == 0
            Xb = Xb[mask]
            tb = tb[mask]
        if tb.shape[0] == 0:
            continue
        Zb = np.where(feat_std > 1e-12, (Xb - feat_mean) / safe_std, 0.0)
        ycb = tb - intercept
        aug = np.column_stack([Zb, ycb])
        Rb = np.linalg.qr(aug, mode="r")
        R_acc = Rb if R_acc is None else np.linalg.qr(np.vstack([R_acc, Rb]), mode="r")

    if R_acc is None:
        raise RuntimeError("No training batches accumulated")
    if alpha > 0.0:
        reg_rows = np.zeros((p, p + 1), dtype=np.float64)
        reg_rows[np.arange(p), np.arange(p)] = math.sqrt(alpha)
        R_final = np.linalg.qr(np.vstack([R_acc, reg_rows]), mode="r")
    else:
        R_final = R_acc

    w, _, _, _ = np.linalg.lstsq(R_final[:, :p], R_final[:, p], rcond=None)
    return feat_mean, feat_std, w, float(intercept), n_total


def predict_streaming_ridge(
    y_all: np.ndarray,
    o_all: np.ndarray,
    *,
    split: int,
    feat_mean: np.ndarray,
    feat_std: np.ndarray,
    w: np.ndarray,
    intercept: float,
    include_stockout: bool = False,
) -> np.ndarray:
    safe_std = np.where(feat_std > 1e-12, feat_std, 1.0)
    X = _build_features_matrix(y_all, o_all, np.array([split - 1]), include_stockout=include_stockout)
    Z = np.where(feat_std > 1e-12, (X - feat_mean) / safe_std, 0.0)
    return np.maximum(0.0, intercept + Z @ w)


def vectorized_ses(hist: np.ndarray, alpha: float = 0.2) -> np.ndarray:
    level = hist[:, 0].copy()
    for t in range(1, hist.shape[1]):
        level = alpha * hist[:, t] + (1.0 - alpha) * level
    return np.maximum(0.0, level)


def vectorized_sba(hist: np.ndarray, alpha: float = 0.15) -> np.ndarray:
    S = hist.shape[0]
    out = np.zeros(S, dtype=np.float64)
    factor = 1.0 - alpha / 2.0
    for s in range(S):
        row = hist[s]
        nz = np.flatnonzero(row > 0.0)
        if nz.size == 0:
            continue
        z = float(row[nz[0]])
        p = float(nz[1] - nz[0]) if nz.size >= 2 else 1.0
        last = int(nz[0])
        for idx in nz[1:]:
            iv = float(int(idx) - last)
            z = alpha * float(row[idx]) + (1.0 - alpha) * z
            p = alpha * iv + (1.0 - alpha) * p
            last = int(idx)
        out[s] = factor * (z / max(1.0, p))
    return np.maximum(0.0, out)


def metrics_dict(pred: np.ndarray, actual: np.ndarray, stockout: np.ndarray) -> dict[str, Any]:
    err = pred - actual
    abs_err = np.abs(err)
    denom = float(actual.sum())
    wk_err = err.sum(axis=1)
    f_mask = stockout
    u_mask = ~stockout
    f_denom = float(actual[f_mask].sum())
    u_denom = float(actual[u_mask].sum())
    avail_zero_mask = u_mask & (actual == 0.0)
    return {
        "n_obs": int(actual.size),
        "actual_sum": float(denom),
        "abs_err_sum": float(abs_err.sum()),
        "sq_err_sum": float((err ** 2).sum()),
        "signed_err_sum": float(err.sum()),
        "wk_abs_err_sum": float(np.abs(wk_err).sum()),
        "mae": float(abs_err.mean()),
        "rmse": float(math.sqrt(float((err ** 2).mean()))),
        "wape": float(abs_err.sum() / denom) if denom > 0 else None,
        "signed_bias": float(err.sum() / denom) if denom > 0 else None,
        "weekly_wape": float(np.abs(wk_err).sum() / denom) if denom > 0 else None,
        "flagged_n": int(f_mask.sum()),
        "flagged_wape": float(abs_err[f_mask].sum() / f_denom) if f_denom > 0 else None,
        "unflagged_n": int(u_mask.sum()),
        "unflagged_wape": float(abs_err[u_mask].sum() / u_denom) if u_denom > 0 else None,
        "true_avail_zero_n": int(avail_zero_mask.sum()),
        "true_avail_zero_mae": float(abs_err[avail_zero_mask].mean()) if avail_zero_mask.any() else None,
    }


def _aggregate_pooled(fold_dicts: list[dict[str, Any]]) -> dict[str, Any]:
    n = sum(d["n_obs"] for d in fold_dicts)
    act = sum(d["actual_sum"] for d in fold_dicts)
    ae = sum(d["abs_err_sum"] for d in fold_dicts)
    se = sum(d["sq_err_sum"] for d in fold_dicts)
    sge = sum(d["signed_err_sum"] for d in fold_dicts)
    wae = sum(d["wk_abs_err_sum"] for d in fold_dicts)
    return {
        "n_obs": n,
        "pooled_mae": ae / n if n else None,
        "pooled_rmse": math.sqrt(se / n) if n else None,
        "pooled_wape": ae / act if act > 0 else None,
        "pooled_signed_bias": sge / act if act > 0 else None,
        "pooled_weekly_wape": wae / act if act > 0 else None,
        "equal_fold_wape": float(np.mean([d["wape"] for d in fold_dicts if d["wape"] is not None])),
        "equal_fold_weekly_wape": float(np.mean([d["weekly_wape"] for d in fold_dicts if d["weekly_wape"] is not None])),
        "equal_fold_signed_bias": float(np.mean([d["signed_bias"] for d in fold_dicts if d["signed_bias"] is not None])),
    }


def paired_equal_fold_and_pooled_bootstrap(
    cand_ae_f: np.ndarray,  # (F, S)
    ref_ae_f: np.ndarray,   # (F, S)
    act_f: np.ndarray,      # (F, S)
    *,
    n_boot: int = 1000,
    seed: int = 42,
) -> dict[str, Any]:
    """Aligned series-level bootstrap across ALL folds (keeping all 7 days together).

    Reports SEPARATE confidence intervals for the equal-fold WAPE statistic and the pooled WAPE statistic.
    """
    if (n_boot < 1 or act_f.ndim != 2 or not act_f.size or
            any(a.shape != act_f.shape or not np.isfinite(a).all() or (a < 0).any()
                for a in (act_f, ref_ae_f, cand_ae_f))):
        raise ValueError("INVALID_BOOTSTRAP_PANEL")
    if (act_f.sum(axis=1) <= 0).any():
        raise ValueError("UNDEFINED_FOLD_WAPE")
    F, S = act_f.shape
    rng = np.random.default_rng(seed)
    eq_diff = np.empty(n_boot, dtype=np.float64)
    eq_rel_imp = np.empty(n_boot, dtype=np.float64)
    pool_diff = np.empty(n_boot, dtype=np.float64)
    undef_count = 0

    for b in range(n_boot):
        idx = rng.integers(0, S, size=S)
        d_b = act_f[:, idx].sum(axis=1)  # (F,)
        if np.any(d_b <= 0.0):
            undef_count += 1
            eq_diff[b] = np.nan
            eq_rel_imp[b] = np.nan
            pool_diff[b] = np.nan
            continue
        cw_f = cand_ae_f[:, idx].sum(axis=1) / d_b
        rw_f = ref_ae_f[:, idx].sum(axis=1) / d_b
        cw_eq = float(cw_f.mean())
        rw_eq = float(rw_f.mean())
        eq_diff[b] = cw_eq - rw_eq
        eq_rel_imp[b] = (rw_eq - cw_eq) / rw_eq if rw_eq else np.nan
        pool_diff[b] = float((cand_ae_f[:, idx].sum() - ref_ae_f[:, idx].sum()) / d_b.sum())

    valid = np.isfinite(eq_diff)
    eq_d = eq_diff[valid]
    eq_r = eq_rel_imp[np.isfinite(eq_rel_imp)]
    if not eq_d.size:
        raise ValueError("NO_DEFINED_BOOTSTRAP_REPLICATES")
    pl_d = pool_diff[valid]
    obs_cw_eq = float((cand_ae_f.sum(axis=1) / act_f.sum(axis=1)).mean())
    obs_rw_eq = float((ref_ae_f.sum(axis=1) / act_f.sum(axis=1)).mean())
    obs_pool_diff = float((cand_ae_f.sum() - ref_ae_f.sum()) / act_f.sum())
    return {
        "n_boot": n_boot,
        "seed": seed,
        "undefined_replicates": undef_count,
        "undefined_relative_replicates": int(n_boot - eq_r.size),
        "equal_fold": {
            "obs_delta_cand_minus_ref": obs_cw_eq - obs_rw_eq,
            "ci95_low": float(np.quantile(eq_d, 0.025)),
            "ci95_high": float(np.quantile(eq_d, 0.975)),
            "obs_rel_improvement": (obs_rw_eq - obs_cw_eq) / obs_rw_eq if obs_rw_eq else None,
            "rel_imp_ci95_low": float(np.quantile(eq_r, 0.025)) if eq_r.size else None,
            "rel_imp_ci95_high": float(np.quantile(eq_r, 0.975)) if eq_r.size else None,
            "prob_beats_zero": float(np.mean(eq_r > 0.0)) if eq_r.size else None,
            "prob_beats_1pct": float(np.mean(eq_r > 0.01)) if eq_r.size else None,
        },
        "pooled": {
            "obs_delta_cand_minus_ref": obs_pool_diff,
            "ci95_low": float(np.quantile(pl_d, 0.025)),
            "ci95_high": float(np.quantile(pl_d, 0.975)),
        },
        "caveat": "Shared store/calendar shocks across 4 overlapping folds limit generalization beyond this 90-day panel.",
    }


def compute_interval_metrics(
    pt: np.ndarray,
    actual: np.ndarray,
    prev_oos_resid: np.ndarray,
    low_vol_mask: np.ndarray,
) -> dict[str, Any]:
    q10, q50, q90 = np.quantile(prev_oos_resid, [0.10, 0.50, 0.90])
    lo = np.maximum(0.0, pt + q10)
    md = np.maximum(0.0, pt + q50)
    hi = np.maximum(0.0, pt + q90)
    err = pt - actual
    act_sum = float(actual.sum())
    low_act = actual[low_vol_mask]
    low_lo = lo[low_vol_mask]
    low_hi = hi[low_vol_mask]
    return {
        "status": "CALIBRATED_FROM_PREVIOUS_FOLD_OOS_RESIDUALS",
        "n_valid": int(actual.size),
        "coverage_p10_p90": float(np.mean((actual >= lo) & (actual <= hi))),
        "mean_width_p10_p90": float(np.mean(hi - lo)),
        "pinball_p10": pinball_loss(actual.ravel(), lo.ravel(), 0.10),
        "pinball_p50": pinball_loss(actual.ravel(), md.ravel(), 0.50),
        "pinball_p90": pinball_loss(actual.ravel(), hi.ravel(), 0.90),
        "signed_bias": float(err.sum() / act_sum) if act_sum > 0 else None,
        "low_vol_q0_coverage": float(np.mean((low_act >= low_lo) & (low_act <= low_hi))) if low_act.size else None,
        "low_vol_q0_mean_width": float(np.mean(low_hi - low_lo)) if low_act.size else None,
    }


def _config_hash(batch_size: int, threads: int, n_boot: int, seed: int) -> str:
    payload = {
        "code_version": BENCHMARK_CODE_VERSION,
        "folds": list(FOLDS),
        "candidates": list(CANDIDATES),
        "base_features": list(BASE_FEATURES),
        "stockout_features": list(STOCKOUT_FEATURES),
        "alpha": 10.0,
        "ses_alpha": 0.2,
        "sba_alpha": 0.15,
        "batch_size": batch_size,
        "threads": threads,
        "n_boot": n_boot,
        "seed": seed,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _write_checkpoint(meta_path, binding, entry, arrays):
    """Commit immutable arrays first, then atomically switch a single pointer."""
    def encode(obj):
        return json.dumps(obj, sort_keys=True, allow_nan=False).encode("utf-8")
    with tempfile.NamedTemporaryFile(dir=meta_path.parent, delete=False) as out:
        tmp = Path(out.name)
    try:
        with tmp.open("wb") as buf:
            np.savez(buf, **arrays)
        digest = hashlib.sha256(tmp.read_bytes()).hexdigest()
        os.replace(tmp, meta_path.parent / (digest + ".npz"))
        meta = dict(binding=binding, arrays_sha256=digest, fold_entry=entry)
        meta["summary_sha256"] = hashlib.sha256(encode(meta)).hexdigest()
        tmp.write_bytes(encode(meta))
        os.replace(tmp, meta_path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_checkpoint(meta_path, binding):
    import io
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if meta.get("binding") != binding:
        raise ValueError("INCOMPATIBLE_CHECKPOINT")
    expected = meta.pop("summary_sha256", None)
    raw = json.dumps(meta, sort_keys=True, allow_nan=False).encode("utf-8")
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("CORRUPT_CHECKPOINT: summary checksum mismatch")
    digest = meta["arrays_sha256"]
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("CORRUPT_CHECKPOINT: invalid array digest")
    data = (meta_path.parent / (digest + ".npz")).read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("CORRUPT_CHECKPOINT: array checksum mismatch")
    with np.load(io.BytesIO(data), allow_pickle=False) as loaded:
        return meta, {k: loaded[k] for k in loaded.files}


def run_benchmark(
    parquet_path: Path,
    out_dir: Path,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    threads: int = 4,
    n_boot: int = 1000,
    seed: int = 42,
    resume: bool = True,
    stop_after_fold: int | None = None,
) -> dict[str, Any]:
    if parquet_path.name.lower() == "eval.parquet":
        raise PermissionError("FORBIDDEN: eval.parquet is closed during Phase 4 / 4-R")
    t_start = time.perf_counter()
    out_dir.mkdir(parents=True, exist_ok=True)
    ckpt_dir = out_dir / "checkpoints"
    ckpt_dir.mkdir(parents=True, exist_ok=True)

    fsize = parquet_path.stat().st_size
    with parquet_path.open("rb") as f:
        fsha = hashlib.file_digest(f, "sha256").hexdigest()
    if fsize != EXPECTED_BYTES or fsha != EXPECTED_SHA:
        raise ValueError(f"CONTENT_HASH_MISMATCH: size={fsize} sha={fsha}")

    cfg_hash = _config_hash(batch_size, threads, n_boot, seed)

    import duckdb  # Lazy import so pure helpers work without DuckDB in ordinary CI!
    c = duckdb.connect(config={"threads": threads, "memory_limit": "2GB"})
    try:
        pq = str(parquet_path).replace("\\", "/")
        c.execute(f"CREATE VIEW src AS SELECT * FROM read_parquet('{pq}')")
        data = c.execute("""
            SELECT
                store_id, product_id, city_id, first_category_id,
                cast(dt as date) AS d, sale_amount AS y, stock_hour6_22_cnt AS o,
                md5(cast(store_id as varchar) || ':' || cast(product_id as varchar)) AS sample_hash
            FROM src
            ORDER BY store_id, product_id, d
        """).fetchnumpy()
    finally:
        c.close()

    n_days = 90
    if len(data["y"]) != 50000 * n_days:
        raise ValueError(f"Unexpected panel row count: {len(data['y'])}")
    S = 50000
    y_all = np.asarray(data["y"], dtype=np.float64).reshape(S, n_days)
    o_all = np.asarray(data["o"], dtype=np.int32).reshape(S, n_days)
    city_ids = data["city_id"].reshape(S, n_days)[:, 0]
    cat_ids = data["first_category_id"].reshape(S, n_days)[:, 0]
    sample_hashes = data["sample_hash"].reshape(S, n_days)[:, 0]
    dates_first_series = data["d"][:n_days]

    order_hash = np.argsort(sample_hashes)
    pilot_mask = np.zeros(S, dtype=bool)
    pilot_mask[order_hash[:1000]] = True
    rem_mask = ~pilot_mask

    # Leakage-free historical segmentation (first 62 days <= earliest origin!)
    hist_62 = y_all[:, :62]
    mean_vol_62 = hist_62.mean(axis=1)
    q_vol = np.quantile(mean_vol_62, [0.25, 0.5, 0.75])
    vol_tier = np.digitize(mean_vol_62, q_vol)
    low_vol_mask = vol_tier == 0

    # Validate streaming QR vs exact fit_ridge on pilot 1K (split=83, h=1)
    y_pilot = y_all[pilot_mask]
    o_pilot = o_all[pilot_mask]
    t_p = np.arange(27, 83 - 1)
    p_cols = {f"lag_{k}": y_pilot[:, t_p - k + 1].ravel() for k in LAGS}
    for w in ROLL_WINDOWS:
        p_cols[f"rolling_mean_{w}"] = np.column_stack([y_pilot[:, int(i) - w + 1 : int(i) + 1].mean(1) for i in t_p]).ravel()
    exact_m = fit_ridge(pd.DataFrame(p_cols), y_pilot[:, t_p + 1].ravel(), horizon_days=1, alpha=10.0, strict_columns=True)
    exact_pred, _ = predict_ridge(
        exact_m,
        pd.DataFrame({
            **{f"lag_{k}": y_pilot[:, 83 - k].ravel() for k in LAGS},
            **{f"rolling_mean_{w}": y_pilot[:, 83 - w : 83].mean(1) for w in ROLL_WINDOWS},
        }),
    )
    sm, ss, sw, si, _ = fit_streaming_qr_ridge(y_pilot, o_pilot, split=83, h=1, alpha=10.0, batch_size=250)
    stream_pred = predict_streaming_ridge(y_pilot, o_pilot, split=83, feat_mean=sm, feat_std=ss, w=sw, intercept=si)
    qr_max_diff = float(np.max(np.abs(exact_pred - stream_pred)))
    if qr_max_diff >= 1e-9:
        raise RuntimeError(f"Streaming QR Ridge diverged from exact fit_ridge: {qr_max_diff}")

    # Real resumable fold loop
    fold_results: list[dict[str, Any]] = []
    ae_daily_f = {k: np.zeros((len(FOLDS), S), dtype=np.float64) for k in CANDIDATES}
    ae_weekly_f = {k: np.zeros((len(FOLDS), S), dtype=np.float64) for k in CANDIDATES}
    act_f = np.zeros((len(FOLDS), S), dtype=np.float64)
    prev_daily_resids: dict[str, np.ndarray] = {}
    prev_weekly_resids: dict[str, np.ndarray] = {}
    calibration_by_fold: dict[str, dict[str, Any]] = {}
    resumed_folds: list[int] = []
    computed_folds: list[int] = []

    for fi, split in enumerate(FOLDS):
        meta_path = ckpt_dir / f"fold_{split}.meta.json"
        loaded_from_ckpt = False
        binding = dict(file_sha256=fsha, code_version=BENCHMARK_CODE_VERSION,
                       config_hash=cfg_hash, fold_split=split)
        if resume and meta_path.exists():
            meta, npz = _read_checkpoint(meta_path, binding)
            actual = y_all[:, split : split + 7]
            act_f[fi] = actual.sum(axis=1)
            for cand in CANDIDATES:
                ae_daily_f[cand][fi] = npz[f"ae_daily_{cand}"]
                ae_weekly_f[cand][fi] = npz[f"ae_weekly_{cand}"]
            cal_entry: dict[str, Any] = {}
            for m in INTERVAL_MODELS:
                if fi == 0:
                    cal_entry[m] = {"status": "INSUFFICIENT_PAST_OOS_RESIDUALS"}
                else:
                    pt_m = npz[f"pred_{m}"]
                    cal_entry[m] = {
                        "daily": compute_interval_metrics(pt_m, actual, prev_daily_resids[m], low_vol_mask),
                        "weekly": compute_interval_metrics(pt_m.sum(axis=1), actual.sum(axis=1), prev_weekly_resids[m], low_vol_mask),
                    }
            calibration_by_fold[str(split)] = cal_entry
            for m in INTERVAL_MODELS:
                pt_m = npz[f"pred_{m}"]
                prev_daily_resids[m] = actual - pt_m
                prev_weekly_resids[m] = actual.sum(axis=1) - pt_m.sum(axis=1)
            fold_results.append(meta["fold_entry"])
            resumed_folds.append(split)
            loaded_from_ckpt = True

        if not loaded_from_ckpt:
            t_fold = time.perf_counter()
            actual = y_all[:, split : split + 7]
            stockout = o_all[:, split : split + 7] > 0

            preds: dict[str, np.ndarray] = {
                "seasonal_naive": y_all[:, split - 7 : split],
                "last_week_mean": np.repeat(y_all[:, split - 7 : split].mean(axis=1, keepdims=True), 7, axis=1),
                "ses": np.repeat(vectorized_ses(y_all[:, :split], alpha=0.2)[:, None], 7, axis=1),
                "sba": np.repeat(vectorized_sba(y_all[:, :split], alpha=0.15)[:, None], 7, axis=1),
            }
            rg_b, rg_s, rg_a = [], [], []
            for h in range(1, 8):
                m1, s1, w1, i1, _ = fit_streaming_qr_ridge(y_all, o_all, split=split, h=h, alpha=10.0, batch_size=batch_size)
                rg_b.append(predict_streaming_ridge(y_all, o_all, split=split, feat_mean=m1, feat_std=s1, w=w1, intercept=i1))
                m2, s2, w2, i2, _ = fit_streaming_qr_ridge(y_all, o_all, split=split, h=h, alpha=10.0, include_stockout=True, batch_size=batch_size)
                rg_s.append(predict_streaming_ridge(y_all, o_all, split=split, feat_mean=m2, feat_std=s2, w=w2, intercept=i2, include_stockout=True))
                m3, s3, w3, i3, _ = fit_streaming_qr_ridge(y_all, o_all, split=split, h=h, alpha=10.0, avail_only_targets=True, batch_size=batch_size)
                rg_a.append(predict_streaming_ridge(y_all, o_all, split=split, feat_mean=m3, feat_std=s3, w=w3, intercept=i3))
            preds["ridge_direct"] = np.column_stack(rg_b)
            preds["ridge_stockout_hist"] = np.column_stack(rg_s)
            preds["ridge_avail_only"] = np.column_stack(rg_a)

            cal_entry = {}
            for m in INTERVAL_MODELS:
                if fi == 0:
                    cal_entry[m] = {"status": "INSUFFICIENT_PAST_OOS_RESIDUALS"}
                else:
                    cal_entry[m] = {
                        "daily": compute_interval_metrics(preds[m], actual, prev_daily_resids[m], low_vol_mask),
                        "weekly": compute_interval_metrics(preds[m].sum(axis=1), actual.sum(axis=1), prev_weekly_resids[m], low_vol_mask),
                    }
            calibration_by_fold[str(split)] = cal_entry
            for m in INTERVAL_MODELS:
                prev_daily_resids[m] = actual - preds[m]
                prev_weekly_resids[m] = actual.sum(axis=1) - preds[m].sum(axis=1)

            act_f[fi] = actual.sum(axis=1)
            npz_payload: dict[str, np.ndarray] = {}
            for m in INTERVAL_MODELS:
                npz_payload[f"pred_{m}"] = preds[m].astype(np.float64)

            f_entry: dict[str, Any] = {
                "train_days": split,
                "holdout_start": str(dates_first_series[split])[:10],
                "holdout_obs_total": int(actual.size),
                "holdout_stockout_rows": int(stockout.sum()),
                "all_50k": {},
                "pilot_1k": {},
                "remaining_49k": {},
                "wall_sec": round(time.perf_counter() - t_fold, 2),
            }
            for cand in CANDIDATES:
                p = preds[cand]
                f_entry["all_50k"][cand] = metrics_dict(p, actual, stockout)
                f_entry["pilot_1k"][cand] = metrics_dict(p[pilot_mask], actual[pilot_mask], stockout[pilot_mask])
                f_entry["remaining_49k"][cand] = metrics_dict(p[rem_mask], actual[rem_mask], stockout[rem_mask])
                ae_d = np.abs(p - actual).sum(axis=1)
                ae_w = np.abs((p - actual).sum(axis=1))
                ae_daily_f[cand][fi] = ae_d
                ae_weekly_f[cand][fi] = ae_w
                npz_payload[f"ae_daily_{cand}"] = ae_d
                npz_payload[f"ae_weekly_{cand}"] = ae_w

            _write_checkpoint(meta_path, binding, f_entry, npz_payload)
            fold_results.append(f_entry)
            computed_folds.append(split)

        if stop_after_fold is not None and split == stop_after_fold:
            return {"stopped_after_fold": split, "computed_folds": computed_folds, "resumed_folds": resumed_folds}

    pooled_all = {c: _aggregate_pooled([f["all_50k"][c] for f in fold_results]) for c in CANDIDATES}
    pooled_pilot = {c: _aggregate_pooled([f["pilot_1k"][c] for f in fold_results]) for c in CANDIDATES}
    pooled_rem = {c: _aggregate_pooled([f["remaining_49k"][c] for f in fold_results]) for c in CANDIDATES}

    # Actual simplicity selector using engines.forecasting.metrics.select_champion_model
    selector_results: dict[str, Any] = {}
    for metric_key in ("equal_fold_wape", "equal_fold_weekly_wape", "pooled_wape", "pooled_weekly_wape"):
        is_wk = "weekly" in metric_key
        rows = [
            ForecastMetricSummary(
                model_id=k,
                horizon_days=7,
                n_obs=v["n_obs"] // 7 if is_wk else v["n_obs"],
                wape=v[metric_key],
                mae=(
                    sum(f["all_50k"][k]["wk_abs_err_sum" if is_wk else "abs_err_sum"] for f in fold_results)
                    / (v["n_obs"] // 7 if is_wk else v["n_obs"])
                ),
                bias=v["equal_fold_signed_bias"] if "equal_fold" in metric_key else v["pooled_signed_bias"],
                availability_rate=1.0,
            )
            for k, v in pooled_all.items()
        ]
        winner, rationale = select_champion_model(rows, tie_rel_tol=0.01)
        best_val = min(r.wape for r in rows if r.wape is not None)
        selector_results[metric_key] = {
            "raw_error_leader": min(rows, key=lambda r: r.wape or math.inf).model_id,
            "best_wape": best_val,
            "simplicity_threshold_1pct": best_val * 1.01,
            "simplicity_winner": winner,
            "rationale": rationale,
            "complexity_ranks": {k: MODEL_COMPLEXITY_RANK[k] for k in CANDIDATES},
        }

    # Aligned equal-fold + pooled bootstrap comparisons
    bootstrap = {
        "daily_ridge_stockout_vs_last_week_mean": paired_equal_fold_and_pooled_bootstrap(
            ae_daily_f["ridge_stockout_hist"], ae_daily_f["last_week_mean"], act_f, n_boot=n_boot, seed=seed
        ),
        "daily_ridge_stockout_vs_ses": paired_equal_fold_and_pooled_bootstrap(
            ae_daily_f["ridge_stockout_hist"], ae_daily_f["ses"], act_f, n_boot=n_boot, seed=seed
        ),
        "weekly_ridge_stockout_vs_last_week_mean": paired_equal_fold_and_pooled_bootstrap(
            ae_weekly_f["ridge_stockout_hist"], ae_weekly_f["last_week_mean"], act_f, n_boot=n_boot, seed=seed
        ),
        "weekly_ridge_stockout_vs_ses": paired_equal_fold_and_pooled_bootstrap(
            ae_weekly_f["ridge_stockout_hist"], ae_weekly_f["ses"], act_f, n_boot=n_boot, seed=seed
        ),
    }

    # Final-fold bias descriptive slices by volume quartile & city count
    ff = fold_results[-1]
    lwm_p = y_all[:, 76:83].mean(axis=1, keepdims=True)
    lwm_p = np.repeat(lwm_p, 7, axis=1)
    y_83 = y_all[:, 83:90]
    bias_by_vol = {}
    for q in range(4):
        m = vol_tier == q
        bias_by_vol[f"Q{q}"] = {
            "n_series": int(m.sum()),
            "lwm_signed_bias": float((lwm_p[m] - y_83[m]).sum() / y_83[m].sum()),
            "mean_sale_prev_wk": float(y_all[m, 76:83].mean()),
            "mean_sale_holdout": float(y_83[m].mean()),
        }

    # Relative improvement vs last_week_mean (descriptive)
    ref_w = pooled_all["last_week_mean"]["equal_fold_wape"]
    rel_vs_lwm = {
        k: round((ref_w - pooled_all[k]["equal_fold_wape"]) / ref_w * 100.0, 4)
        for k in CANDIDATES
    }

    result = {
        "code_version": BENCHMARK_CODE_VERSION,
        "dataset": "Dingdong-Inc/FreshRetailNet-50K train.parquet",
        "sha256": fsha,
        "config_hash": cfg_hash,
        "operating_mode": "REAL_DATA_RESEARCH",
        "target": "normalized observed sales including stockout-flagged periods (NOT physical units, NOT latent demand)",
        "is_production_eligible": False,
        "promotion_status": "RESEARCH_ONLY_NOT_PROMOTED",
        "qr_ridge_vs_exact_fit_ridge_max_diff": qr_max_diff,
        "resumed_folds": resumed_folds,
        "computed_folds": computed_folds,
        "full_50k_pooled_and_equal_fold": pooled_all,
        "pilot_1k_inside_full": pooled_pilot,
        "remaining_49k_inside_full": pooled_rem,
        "relative_improvement_vs_last_week_mean_pct": rel_vs_lwm,
        "simplicity_selector_results": selector_results,
        "bootstrap_aligned_equal_fold_and_pooled": bootstrap,
        "calibration_by_model_and_fold": calibration_by_fold,
        "final_fold_83_bias_by_volume_quartile": bias_by_vol,
        "folds": fold_results,
        "resource_usage": {
            "wall_sec_total": round(time.perf_counter() - t_start, 2),
            "peak_rss_mb": peak_rss_mb(),
            "batch_size_series": batch_size,
            "duckdb_threads": threads,
        },
        "generated_at_utc": datetime.now(UTC).isoformat(),
    }
    (out_dir / "full-50k-benchmark-v2.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Resumable FreshRetailNet-50K full-panel benchmark")
    parser.add_argument("--input", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--boot-reps", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--stop-after-fold", type=int, default=None)
    args = parser.parse_args()
    res = run_benchmark(
        Path(args.input),
        Path(args.out_dir),
        batch_size=args.batch_size,
        threads=args.threads,
        n_boot=args.boot_reps,
        seed=args.seed,
        resume=args.resume,
        stop_after_fold=args.stop_after_fold,
    )
    print(json.dumps({
        k: res[k] for k in ("stopped_after_fold", "resumed_folds", "computed_folds", "resource_usage", "simplicity_selector_results")
        if k in res
    }, indent=2))


if __name__ == "__main__":
    main()
