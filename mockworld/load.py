"""Generate the mock world and load it safely into PostgreSQL.

    python -m mockworld.load
    python -m mockworld.load --mode replay

Phase 2A-R loader safety guarantees:
- Ordinary loads NEVER execute `TRUNCATE ... CASCADE` across core/facts, so immutable
  Phase 2A inventory history, snapshots, reconciliations, and Phase 1E decisions/audit
  records cannot be silently wiped.
- Distinguishes:
  - initial world load (empty DB -> bulk COPY inside one transaction)
  - exact replay (`mode="replay"` or same `world_version` with immutable inventory present):
    verifies **stored row counts AND canonical dataset SHA-256 hashes** for every core/facts
    table, raising `DatasetIntegrityError` if any stored row was modified, deleted, or injected!
  - changed `world_version` (raises `WorldVersionConflict` instead of overwriting history)
  - non-cascading fact refresh (only when no immutable inventory evidence exists yet)
  - explicit disposable test reset (`mode="reset"`, requires `allow_destructive_reset=True`)
- Acquires sorted per-SKU advisory locks (`national_price_sku:<sku>`) matching
  `api/repo.decide()`, `agents/competitive/store.save()`, and `infra/inventory_store.py`.
"""
import argparse
import hashlib
import json
import time
from decimal import Decimal
from typing import Any, Literal

import pandas as pd
from sqlalchemy import Connection, text

from infra.db import get_engine
from infra.settings import get_settings
from mockworld.generate import generate

LOAD_ORDER = ["core.product", "core.store", "core.competitor", "facts.our_price",
              "facts.competitor_price", "facts.sales_daily", "facts.stock_snapshot"]

PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    "core.product": ("sku",),
    "core.store": ("store_id",),
    "core.competitor": ("competitor_id",),
    "facts.our_price": ("sku", "price_date"),
    "facts.competitor_price": ("competitor_id", "sku", "price_date"),
    "facts.sales_daily": ("sku", "store_id", "sales_date"),
    "facts.stock_snapshot": ("sku", "store_id", "snapshot_date"),
}

LoadMode = Literal["auto", "replay", "reset"]


class WorldVersionConflict(RuntimeError):
    """Raised when attempting to overwrite a database holding a different world_version."""


class EvidencePreservationError(RuntimeError):
    """Raised when an unsafe operation would erase immutable inventory or decision evidence."""


class DatasetIntegrityError(RuntimeError):
    """Raised when stored core/facts rows drift from the expected canonical world despite matching world_version."""


def _table_exists(conn: Connection, schema: str, table: str) -> bool:
    return bool(conn.execute(
        text(
            "SELECT EXISTS (SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = :s AND table_name = :t)"
        ),
        {"s": schema, "t": table},
    ).scalar())


def _has_immutable_inventory_evidence(conn: Connection) -> bool:
    for tbl in ("stock_movement", "snapshot", "reconciliation", "inbound_eta_revision", "reservation"):
        if _table_exists(conn, "inventory", tbl):
            if int(conn.execute(text(f"SELECT count(*) FROM inventory.{tbl}")).scalar() or 0) > 0:
                return True
    return False


def _existing_world_versions(conn: Connection) -> set[str]:
    versions: set[str] = set()
    for tbl in ("core.product", "core.store", "core.competitor"):
        schema, name = tbl.split(".")
        if _table_exists(conn, schema, name):
            rows = conn.execute(text(f"SELECT DISTINCT world_version FROM {tbl}")).scalars().all()
            versions.update(str(v) for v in rows)
    return versions


def _norm_cell(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int,)):
        return str(val)
    if isinstance(val, Decimal):
        return format(val.normalize(), "f")
    if isinstance(val, float):
        return format(Decimal(str(val)).normalize(), "f")
    if hasattr(val, "isoformat"):
        return val.isoformat()
    return str(val)


def _canonical_table_hash(cols: list[str], rows: list[tuple[Any, ...]]) -> str:
    normalized = sorted(
        tuple(_norm_cell(v) for v in r)
        for r in rows
    )
    payload = json.dumps({"cols": cols, "rows": normalized}, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _verify_stored_world_matches(conn: Connection, world: dict[str, pd.DataFrame]) -> dict[str, int]:
    """Verify stored core/facts row counts and canonical contents match `world` exactly."""
    counts: dict[str, int] = {}
    for table in LOAD_ORDER:
        df = world[table]
        cols = list(df.columns)
        col_sql = ", ".join(cols)
        db_rows = list(conn.execute(text(f"SELECT {col_sql} FROM {table}")).all())
        if len(db_rows) != len(df):
            raise DatasetIntegrityError(
                f"stored table {table} row count {len(db_rows)} != expected {len(df)} "
                f"(possible missing or extra rows under matching world_version)"
            )
        expected_rows = list(df.itertuples(index=False, name=None))
        db_hash = _canonical_table_hash(cols, [tuple(r) for r in db_rows])
        exp_hash = _canonical_table_hash(cols, expected_rows)
        if db_hash != exp_hash:
            raise DatasetIntegrityError(
                f"stored table {table} content hash {db_hash[:12]} != expected {exp_hash[:12]} "
                f"(stored source rows differ from canonical world despite matching world_version)"
            )
        counts[table] = len(db_rows)
    return counts


def _copy_all(conn: Connection, world: dict[str, pd.DataFrame]) -> dict[str, int]:
    raw = conn.connection.driver_connection
    counts: dict[str, int] = {}
    for table in LOAD_ORDER:
        df = world[table]
        cols = ", ".join(df.columns)
        with raw.cursor().copy(f"COPY {table} ({cols}) FROM STDIN") as copy:
            for row in df.itertuples(index=False, name=None):
                copy.write_row(row)
        counts[table] = len(df)
    return counts


def _upsert_table(conn: Connection, table: str, df: pd.DataFrame, *, update_existing: bool) -> int:
    cols = list(df.columns)
    pk = PRIMARY_KEYS[table]
    col_sql = ", ".join(cols)
    placeholders = ", ".join(f":{c}" for c in cols)
    pk_sql = ", ".join(pk)
    if update_existing:
        non_pk = [c for c in cols if c not in pk]
        set_sql = ", ".join(f"{c} = EXCLUDED.{c}" for c in non_pk)
        conflict_clause = f"ON CONFLICT ({pk_sql}) DO UPDATE SET {set_sql}"
    else:
        conflict_clause = f"ON CONFLICT ({pk_sql}) DO NOTHING"
    stmt = text(f"INSERT INTO {table} ({col_sql}) VALUES ({placeholders}) {conflict_clause}")
    records = [{k: v for k, v in zip(cols, row)} for row in df.itertuples(index=False, name=None)]
    if records:
        conn.execute(stmt, records)
    return len(records)


def load(
    url: str,
    *,
    mode: LoadMode = "auto",
    allow_destructive_reset: bool = False,
) -> dict[str, int]:
    """Load the seeded mock world safely inside one transaction."""
    if mode not in ("auto", "replay", "reset"):
        raise ValueError(f"unsupported load mode: {mode!r}")
    if mode == "reset" and not allow_destructive_reset:
        raise EvidencePreservationError(
            "mode='reset' requires explicit allow_destructive_reset=True (disposable DB only)"
        )

    world = generate()
    target_wv = str(world["core.product"]["world_version"].iloc[0])
    skus = sorted(str(s) for s in world["core.product"]["sku"].tolist())
    counts: dict[str, int] = {}

    with get_engine(url).begin() as conn:
        # Shared lock order with api/repo.decide(), agents/competitive/store.save(), and inventory_store
        for sku in skus:
            conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                {"k": f"national_price_sku:{sku}"},
            )

        existing_versions = _existing_world_versions(conn)
        has_inv = _has_immutable_inventory_evidence(conn)

        if mode == "reset":
            if has_inv:
                raise EvidencePreservationError(
                    "refusing reset while immutable inventory evidence exists; use db.migrate --reset on disposable DB"
                )
            raw = conn.connection.driver_connection
            raw.execute("TRUNCATE " + ", ".join(reversed(LOAD_ORDER)) + " CASCADE")
            return _copy_all(conn, world)

        # Case 1: Empty database -> initial bulk COPY load
        if not existing_versions:
            product_cnt = int(conn.execute(text("SELECT count(*) FROM core.product")).scalar() or 0)
            if product_cnt == 0:
                return _copy_all(conn, world)

        # Case 2: Different world_version already stored -> never silently overwrite history
        if existing_versions and existing_versions != {target_wv}:
            raise WorldVersionConflict(
                f"database contains world_version(s) {sorted(existing_versions)}, "
                f"refusing to overwrite with {target_wv!r}"
            )

        # Case 3: Exact replay mode OR immutable inventory evidence already exists ->
        # strictly non-destructive AND verifies stored source rows match canonical world!
        if mode == "replay" or has_inv:
            return _verify_stored_world_matches(conn, world)

        # Case 4: Same world_version, no immutable inventory evidence yet ->
        # non-cascading refresh of core/facts only (preserves recs, decisions, audit, inventory schema)
        for table in ("core.product", "core.store", "core.competitor"):
            counts[table] = _upsert_table(conn, table, world[table], update_existing=True)
        for table in ("facts.our_price", "facts.competitor_price", "facts.sales_daily", "facts.stock_snapshot"):
            conn.execute(text(f"DELETE FROM {table}"))
            counts[table] = _upsert_table(conn, table, world[table], update_existing=True)
        return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--mode",
        choices=("auto", "replay"),
        default="auto",
        help="auto (safe initial/replay/refresh when no immutable inventory exists) or replay (verify exact match)",
    )
    args = parser.parse_args()
    t0 = time.perf_counter()
    counts = load(get_settings().database_url, mode=args.mode)
    for table, n in counts.items():
        print(f"{table:26s} {n:>7,d} rows")
    print(f"Loaded (mode={args.mode}) in {time.perf_counter() - t0:.1f}s")


if __name__ == "__main__":
    main()
