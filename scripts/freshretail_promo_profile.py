"""Reproducible FreshRetailNet-50K promotion profiler (train.parquet ONLY, Phase 5-R2).

Reconciles discount domain anomalies (discount == 0.0 and discount > 1.0), contiguous episodes,
stockout exposure, and top categories. Never opens eval.parquet or writes to operational DB.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import time
from pathlib import Path

EXPECTED_BYTES = 106436287
EXPECTED_SHA = "6706832db892bbae4969c19d87e07975d2543d2ba7d7d4756360654785de5a3d"


def main() -> None:
    ap = argparse.ArgumentParser(description="Profile discounts in pinned train.parquet only")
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
        raise ValueError(f"HASH_MISMATCH: size={fsize} sha={fsha}")

    import duckdb
    con = duckdb.connect(config={"threads": 4, "memory_limit": "2GB"})
    try:
        p = str(pq).replace("\\", "/")
        con.execute(f"CREATE VIEW src AS SELECT * FROM read_parquet('{p}')")
        prof = con.execute("""
            SELECT
                count(*) AS total_rows,
                count(DISTINCT (store_id, product_id)) AS series_count,
                count(*) FILTER (WHERE discount = 0.0) AS discount_eq_0,
                count(*) FILTER (WHERE discount > 0.0 AND discount < 1.0) AS discount_in_0_1_open,
                count(*) FILTER (WHERE discount < 1.0) AS discount_lt_1,
                count(*) FILTER (WHERE discount = 1.0) AS discount_eq_1,
                count(*) FILTER (WHERE discount > 1.0) AS discount_gt_1,
                count(*) FILTER (WHERE activity_flag > 0) AS activity_rows,
                count(*) FILTER (WHERE holiday_flag > 0) AS holiday_rows,
                count(*) FILTER (WHERE discount < 1.0 AND stock_hour6_22_cnt > 0) AS disc_stockout_rows,
                count(*) FILTER (WHERE discount = 1.0 AND stock_hour6_22_cnt > 0) AS undisc_stockout_rows,
                min(discount) AS min_disc,
                max(discount) AS max_disc
            FROM src
        """).fetchone()
        episodes = con.execute("""
            WITH g AS (
                SELECT store_id, product_id, cast(dt as date) AS d, (discount < 1.0) AS is_disc,
                       lag(discount < 1.0, 1, false) OVER (PARTITION BY store_id, product_id ORDER BY cast(dt as date)) AS prev_disc
                FROM src
            )
            SELECT count(*) FILTER (WHERE is_disc AND NOT prev_disc) FROM g
        """).fetchone()[0]
    finally:
        con.close()

    out = {
        "classification": "OFFLINE_TRAINING_DATA_RESEARCH_ONLY",
        "file_bytes": fsize,
        "file_sha256": fsha,
        "total_rows": int(prof[0]),
        "series_count": int(prof[1]),
        "discount_domain_reconciliation": {
            "discount_eq_0_anomaly": int(prof[2]),
            "discount_gt_0_lt_1_valid_reduction": int(prof[3]),
            "discount_lt_1_total": int(prof[4]),
            "discount_eq_1_baseline": int(prof[5]),
            "discount_gt_1_markup_or_anomaly": int(prof[6]),
            "min_discount": float(prof[11]),
            "max_discount": float(prof[12]),
            "note": "Explicitly separates discount=0.0 and discount>1.0 anomalies from normal (0, 1] multiplier domain.",
        },
        "activity_rows": int(prof[7]),
        "holiday_rows": int(prof[8]),
        "discounted_stockout_rows": int(prof[9]),
        "undiscounted_stockout_rows": int(prof[10]),
        "contiguous_discount_episode_starts": int(episodes),
        "wall_sec": round(time.perf_counter() - t0, 2),
    }
    Path(args.out).write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
