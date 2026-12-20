"""Generate the mock world and load it into PostgreSQL (replacing any previous world).

    python -m mockworld.load          # demo database
    python -m mockworld.load --test   # test database

Uses PostgreSQL COPY (the fastest bulk-load path) inside ONE transaction: either the
whole world loads, or nothing changes.
"""
import argparse
import time

import pandas as pd

from infra.db import get_engine
from infra.settings import get_settings
from mockworld.generate import generate

LOAD_ORDER = ["core.product", "core.store", "core.competitor", "facts.our_price",
              "facts.competitor_price", "facts.sales_daily", "facts.stock_snapshot"]


def load(url: str) -> dict[str, int]:
    world = generate()
    counts: dict[str, int] = {}
    with get_engine(url).begin() as conn:
        raw = conn.connection.driver_connection
        # facts first (they reference core), CASCADE clears dependents
        raw.execute("TRUNCATE " + ", ".join(reversed(LOAD_ORDER)) + " CASCADE")
        for table in LOAD_ORDER:
            df: pd.DataFrame = world[table]
            cols = ", ".join(df.columns)
            with raw.cursor().copy(f"COPY {table} ({cols}) FROM STDIN") as copy:
                for row in df.itertuples(index=False, name=None):
                    copy.write_row(row)
            counts[table] = len(df)
    return counts


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--test", action="store_true", help="load into TEST_DATABASE_URL")
    args = parser.parse_args()
    s = get_settings()
    t0 = time.perf_counter()
    counts = load(s.test_database_url if args.test else s.database_url)
    for table, n in counts.items():
        print(f"{table:26s} {n:>7,d} rows")
    print(f"Loaded in {time.perf_counter() - t0:.1f}s")


if __name__ == "__main__":
    main()
