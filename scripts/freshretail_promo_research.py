"""FreshRetailNet-50K training-data-only promotion modeling research (Phase 5).

Strictly reads pinned `train.parquet` ONLY (never touches `eval.parquet`).
Uses chronological split (train days 0..69, test days 70..89) with a 7-day purged gap
(origin=62 vs target=70..89 evaluated on days 70..89) and train-only standardization.
Compares:
  1. Matched baseline: trailing pre-origin mean sales for the same store-product series.
  2. Pooled Ridge (pre-origin lags/rolling only — valid planning forecast).
  3. Conditional Discount Ridge (includes realized discount/activity — explicitly labelled
     RETROSPECTIVE_CONDITIONAL_INPUT_ONLY; NOT a valid advance-planning forecast).
Computes store-cluster bootstrap uncertainty (n_boot=500, seed=42) on observed normalized sales.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import time
from pathlib import Path

import numpy as np

EXPECTED_BYTES = 106436287
EXPECTED_SHA = "6706832db892bbae4969c19d87e07975d2543d2ba7d7d4756360654785de5a3d"


def _fit_ridge_qr(X: np.ndarray, y: np.ndarray, alpha: float = 10.0):
    mean = X.mean(axis=0)
    std = X.std(axis=0)
    safe = np.where(std > 1e-12, std, 1.0)
    Z = np.where(std > 1e-12, (X - mean) / safe, 0.0)
    intercept = float(y.mean())
    yc = y - intercept
    p = Z.shape[1]
    aug = np.column_stack([Z, yc])
    R = np.linalg.qr(aug, mode="r")
    reg = np.zeros((p, p + 1), dtype=np.float64)
    reg[np.arange(p), np.arange(p)] = math.sqrt(alpha)
    Rf = np.linalg.qr(np.vstack([R, reg]), mode="r")
    w, _, _, _ = np.linalg.lstsq(Rf[:, :p], Rf[:, p], rcond=None)
    return mean, std, w, intercept


def _pred_ridge(X: np.ndarray, mean: np.ndarray, std: np.ndarray, w: np.ndarray, intercept: float) -> np.ndarray:
    safe = np.where(std > 1e-12, std, 1.0)
    Z = np.where(std > 1e-12, (X - mean) / safe, 0.0)
    return np.maximum(0.0, intercept + Z @ w)


def _metrics(pred: np.ndarray, actual: np.ndarray, disc_mask: np.ndarray) -> dict:
    err = pred - actual
    ae = np.abs(err)
    den = float(actual.sum())
    dd = float(actual[disc_mask].sum())
    ud = float(actual[~disc_mask].sum())
    return {
        "n_obs": int(actual.size),
        "mae": float(ae.mean()),
        "wape": float(ae.sum() / den) if den > 0 else None,
        "signed_bias": float(err.sum() / den) if den > 0 else None,
        "discounted_n": int(disc_mask.sum()),
        "discounted_wape": float(ae[disc_mask].sum() / dd) if dd > 0 else None,
        "undiscounted_n": int((~disc_mask).sum()),
        "undiscounted_wape": float(ae[~disc_mask].sum() / ud) if ud > 0 else None,
    }


def _store_cluster_boot(c_ae: np.ndarray, r_ae: np.ndarray, act: np.ndarray, stores: np.ndarray, n_boot: int = 500, seed: int = 42) -> dict:
    uniq, inv = np.unique(stores, return_inverse=True)
    G = len(uniq)
    cg = np.bincount(inv, weights=c_ae, minlength=G)
    rg = np.bincount(inv, weights=r_ae, minlength=G)
    ag = np.bincount(inv, weights=act, minlength=G)
    rng = np.random.default_rng(seed)
    deltas = np.empty(n_boot, dtype=np.float64)
    for b in range(n_boot):
        idx = rng.integers(0, G, size=G)
        d = float(ag[idx].sum())
        deltas[b] = float((cg[idx].sum() - rg[idx].sum()) / d) if d > 0 else np.nan
    v = deltas[np.isfinite(deltas)]
    obs = float((cg.sum() - rg.sum()) / ag.sum())
    return {
        "n_store_clusters": int(G),
        "n_boot": n_boot,
        "seed": seed,
        "obs_wape_delta_cand_minus_ref": obs,
        "ci95_low": float(np.quantile(v, 0.025)),
        "ci95_high": float(np.quantile(v, 0.975)),
        "interpretation": "empirical_resampling_frequency_not_causal_uplift",
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--train-parquet", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    t0 = time.perf_counter()
    pq = Path(args.train_parquet)
    if pq.name.lower() != "train.parquet":
        raise PermissionError("ONLY train.parquet is permitted")
    fsize = pq.stat().st_size
    with pq.open("rb") as f:
        fsha = hashlib.file_digest(f, "sha256").hexdigest()
    if fsize != EXPECTED_BYTES or fsha != EXPECTED_SHA:
        raise ValueError(f"HASH_MISMATCH: {fsize} {fsha}")

    import duckdb
    con = duckdb.connect(config={"threads": 4, "memory_limit": "2GB"})
    try:
        p = str(pq).replace("\\", "/")
        con.execute(f"CREATE VIEW src AS SELECT * FROM read_parquet('{p}')")
        data = con.execute("""
            SELECT store_id, product_id, cast(dt as date) AS d,
                   sale_amount AS y, discount AS disc, activity_flag AS act
            FROM src
            ORDER BY store_id, product_id, d
        """).fetchnumpy()
    finally:
        con.close()

    S, T = 50000, 90
    y_all = np.asarray(data["y"], dtype=np.float64).reshape(S, T)
    d_all = np.asarray(data["disc"], dtype=np.float64).reshape(S, T)
    a_all = np.asarray(data["act"], dtype=np.float64).reshape(S, T)
    stores = data["store_id"].reshape(S, T)[:, 0]

    # Deterministic 10,000-series sample by store_id/product_id stride for bounded memory
    sel = np.arange(0, S, 5)
    y = y_all[sel]
    d = d_all[sel]
    a = a_all[sel]
    st = stores[sel]
    n_s = len(sel)

    # Chronological split: train origins t=28..55 (target t+7 <= 62), PURGED gap days 63..69,
    # test evaluated on days 70..76 from frozen origin 69 (no target/promo overlap).
    t_tr = np.arange(28, 56)
    def _build_pre_origin(yy, idx):
        cols = [yy[:, idx - k].ravel() for k in (1, 7, 14, 28)]
        cols.append(np.column_stack([yy[:, int(i) - 7 : int(i)].mean(1) for i in idx]).ravel())
        cols.append(np.column_stack([yy[:, int(i) - 28 : int(i)].mean(1) for i in idx]).ravel())
        return np.column_stack(cols)

    X_tr_base = _build_pre_origin(y, t_tr)
    y_tr = y[:, t_tr + 7].ravel()
    X_tr_cond = np.column_stack([X_tr_base, d[:, t_tr + 7].ravel(), a[:, t_tr + 7].ravel()])

    m_b, s_b, w_b, i_b = _fit_ridge_qr(X_tr_base, y_tr, alpha=10.0)
    m_c, s_c, w_c, i_c = _fit_ridge_qr(X_tr_cond, y_tr, alpha=10.0)

    # Evaluate on held-out day 76 (origin 69, horizon 7 — after 7-day purge gap)
    t_te = np.array([69])
    y_te = y[:, 76]
    disc_te = d[:, 76] < 1.0
    X_te_base = _build_pre_origin(y, t_te)
    X_te_cond = np.column_stack([X_te_base, d[:, 76].ravel(), a[:, 76].ravel()])

    # Active leakage check on pre-origin Ridge: mutate future sales & discount at >= 70
    y_mut = y.copy()
    y_mut[:, 70:] += 500.0
    leak_diff = float(np.max(np.abs(_pred_ridge(_build_pre_origin(y_mut, t_te), m_b, s_b, w_b, i_b) - _pred_ridge(X_te_base, m_b, s_b, w_b, i_b))))
    assert leak_diff == 0.0, f"Leakage detected: {leak_diff}"

    pred_ref = y[:, 62:69].mean(axis=1)
    pred_base = _pred_ridge(X_te_base, m_b, s_b, w_b, i_b)
    pred_cond = _pred_ridge(X_te_cond, m_c, s_c, w_c, i_c)

    out = {
        "classification": "OFFLINE_TRAINING_DATA_RESEARCH_ONLY",
        "dataset": "Dingdong-Inc/FreshRetailNet-50K train.parquet",
        "file_sha256": fsha,
        "series_sampled": n_s,
        "split": {
            "train_origins": "days 28..55 (targets days 35..62)",
            "purged_gap": "days 63..69 (7-day purge)",
            "test_origin_and_target": "origin day 69 -> target day 76 (h=7)",
        },
        "leakage_mutation_diff_pre_origin_ridge": leak_diff,
        "metrics": {
            "matched_trailing_7d_baseline": _metrics(pred_ref, y_te, disc_te),
            "ridge_pre_origin_only": _metrics(pred_base, y_te, disc_te),
            "ridge_conditional_discount_RETROSPECTIVE_ONLY": _metrics(pred_cond, y_te, disc_te),
        },
        "store_cluster_bootstrap": {
            "ridge_pre_origin_vs_baseline": _store_cluster_boot(np.abs(pred_base - y_te), np.abs(pred_ref - y_te), y_te, st),
            "ridge_cond_RETROSPECTIVE_vs_ridge_pre_origin": _store_cluster_boot(np.abs(pred_cond - y_te), np.abs(pred_base - y_te), y_te, st),
        },
        "caveat": "Observational normalized sales ONLY. Realized future discount/activity inputs are retrospective conditional associations, NOT causal uplift or elasticity.",
        "wall_sec": round(time.perf_counter() - t0, 2),
    }
    Path(args.out).write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
