"""Portable read-only profiler for FreshRetailNet-50K train.parquet.

Zero personal absolute paths. NEVER touches eval.parquet.
Usage:
    python -m scripts.profile_freshretail --input <path/to/train.parquet> --out <profile.json>
"""
import argparse
import hashlib
import json
from pathlib import Path
import time
from typing import Any

EXPECTED_SHA = "6706832db892bbae4969c19d87e07975d2543d2ba7d7d4756360654785de5a3d"
EXPECTED_BYTES = 106436287
EXPECTED_REVISION = "c374e85975c82816c495acfa904cc55ab14a47d3"


def profile_parquet(parquet_path: Path, *, verify_pinned: bool = True, threads: int = 4) -> dict[str, Any]:
    import duckdb

    if parquet_path.name.lower() == "eval.parquet":
        raise PermissionError("FORBIDDEN: eval.parquet is closed during Phase 4 / 4-R")
    t0 = time.perf_counter()
    size = parquet_path.stat().st_size
    with parquet_path.open("rb") as f:
        sha = hashlib.file_digest(f, "sha256").hexdigest()
    if verify_pinned and (size != EXPECTED_BYTES or sha != EXPECTED_SHA):
        raise ValueError(f"CONTENT_HASH_MISMATCH: size={size} sha={sha}")

    c = duckdb.connect(config={"threads": threads, "memory_limit": "2GB"})
    try:
        pq = str(parquet_path).replace("\\", "/")
        c.execute(f"CREATE VIEW src AS SELECT * FROM read_parquet('{pq}')")
        schema_rows = c.execute("DESCRIBE src").fetchall()
        schema = [{"column": r[0], "type": r[1], "null": r[2]} for r in schema_rows]
        cols = {r[0] for r in schema_rows}

        core = c.execute("""
            SELECT
                count(*) AS rows,
                count(distinct (store_id, product_id)) AS series,
                count(distinct store_id) AS stores,
                count(distinct product_id) AS products,
                count(distinct city_id) AS cities,
                min(cast(dt as date)) AS first_date,
                max(cast(dt as date)) AS last_date,
                count(*) - count(distinct (store_id, product_id, cast(dt as date))) AS duplicate_keys,
                count(*) filter (where stock_hour6_22_cnt > 0) AS stockout_days_6_22,
                count(*) filter (where stock_hour6_22_cnt = 0) AS zero_stockout_days_6_22,
                count(*) filter (where sale_amount = 0) AS zero_sales_rows,
                count(*) filter (where sale_amount = 0 and stock_hour6_22_cnt = 0) AS true_available_zero_sales,
                count(*) filter (where sale_amount = 0 and stock_hour6_22_cnt > 0) AS stockout_zero_sales,
                count(*) filter (where sale_amount > 0 and stock_hour6_22_cnt > 0) AS stockout_positive_sales,
                count(*) filter (where sale_amount <> floor(sale_amount)) AS fractional_sales_rows,
                count(*) filter (where sale_amount < 0) AS negative_sales_rows
            FROM src
        """).fetchdf().to_dict(orient="records")[0]

        cal = c.execute("""
            WITH span AS (
                SELECT date_diff('day', min(cast(dt as date)), max(cast(dt as date))) + 1 AS expected_days FROM src
            ), per_s AS (
                SELECT store_id, product_id, count(*) AS cnt FROM src GROUP BY 1, 2
            )
            SELECT
                (SELECT expected_days FROM span) AS expected_days,
                min(cnt) AS min_days,
                max(cnt) AS max_days,
                count(*) filter (where cnt = (SELECT expected_days FROM span)) AS complete_series,
                count(*) filter (where cnt < (SELECT expected_days FROM span)) AS incomplete_series
            FROM per_s
        """).fetchdf().to_dict(orient="records")[0]

        null_exprs = ", ".join([f'count(*) filter (where "{col}" IS NULL) AS "{col}"' for col in sorted(cols)])
        null_counts = c.execute(f"SELECT {null_exprs} FROM src").fetchdf().to_dict(orient="records")[0]

        hourly: dict[str, Any] = {}
        if "hours_sale" in cols and "hours_stock_status" in cols:
            hourly = c.execute("""
                SELECT
                    min(len(hours_sale)) AS sale_len_min,
                    max(len(hours_sale)) AS sale_len_max,
                    min(len(hours_stock_status)) AS stock_len_min,
                    max(len(hours_stock_status)) AS stock_len_max,
                    count(*) filter (where abs(list_sum(hours_sale) - sale_amount) > 1e-4) AS sale_mismatch_gt_1e4,
                    max(abs(list_sum(hours_sale) - sale_amount)) AS sale_max_abs_diff,
                    count(*) filter (where list_sum(list_slice(hours_stock_status, 7, 22)) <> stock_hour6_22_cnt) AS stock_6_22_1idx_mismatch
                FROM src
            """).fetchdf().to_dict(orient="records")[0]
    finally:
        c.close()

    return {
        "source": "Dingdong-Inc/FreshRetailNet-50K",
        "file": parquet_path.name,
        "revision": EXPECTED_REVISION,
        "license": "CC BY 4.0",
        "bytes": int(size),
        "sha256": sha,
        "schema": schema,
        "core_profile": {k: (str(v)[:10] if "date" in k else int(v)) for k, v in core.items()},
        "calendar_completeness": {k: int(v) for k, v in cal.items()},
        "null_counts": {k: int(v) for k, v in null_counts.items()},
        "hourly_reconciliation": {k: (float(v) if "diff" in k else int(v)) for k, v in hourly.items()},
        "profile_wall_sec": round(time.perf_counter() - t0, 2),
    }


def verify_profile_against_actual(supplied: dict[str, Any], actual: dict[str, Any]) -> None:
    """Reject valid parquet paired with an unrelated or edited profile JSON."""
    checks = (
        ("sha256", supplied.get("sha256"), actual.get("sha256")),
        ("bytes", supplied.get("bytes"), actual.get("bytes")),
        ("revision", supplied.get("revision"), actual.get("revision")),
        ("schema", supplied.get("schema"), actual.get("schema")),
        ("core_profile", supplied.get("core_profile"), actual.get("core_profile")),
        ("calendar_completeness", supplied.get("calendar_completeness"), actual.get("calendar_completeness")),
        ("null_counts", supplied.get("null_counts"), actual.get("null_counts")),
        ("hourly_reconciliation", supplied.get("hourly_reconciliation"), actual.get("hourly_reconciliation")),
    )
    for name, s_val, a_val in checks:
        if s_val != a_val:
            raise ValueError(f"PROFILE_MISMATCH on {name}: supplied != recomputed")


def main() -> None:
    parser = argparse.ArgumentParser(description="Portable FreshRetailNet-50K train.parquet profiler")
    parser.add_argument("--input", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--threads", type=int, default=4)
    args = parser.parse_args()
    prof = profile_parquet(Path(args.input), verify_pinned=True, threads=args.threads)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(prof, indent=2), encoding="utf-8")
    print(f"WROTE_PROFILE {out} rows={prof['core_profile']['rows']} wall={prof['profile_wall_sec']}s")


if __name__ == "__main__":
    main()
