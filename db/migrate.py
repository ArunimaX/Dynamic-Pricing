"""Apply SQL migrations in db/migrations/ in filename order, each exactly once.

    python -m db.migrate            # apply pending migrations
    python -m db.migrate --reset    # DROP all app schemas, then apply everything (dev only!)

Applied files are recorded in public.schema_migrations, so re-running is safe.
"""
import argparse
from pathlib import Path

from sqlalchemy import text

from infra.db import get_engine
from infra.settings import get_settings

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
APP_SCHEMAS = ["collaboration", "promotion", "forecasting", "commodity", "commercial", "events", "inventory", "llm", "audit", "decisions", "recs", "facts", "core"]


def _apply_009_with_append_only_compat(conn, sql_text: str) -> None:
    """Apply migration 009 safely on populated 008 databases without disabling protections permanently.

    Migration 005 installed `trg_inv_eta_rev_append_only` on `inventory.inbound_eta_revision`.
    Migration 009 adds `revision_kind` and backfills existing receipt-linked rows.
    Inside this single transaction (so any error rolls back schema + trigger state atomically):
      1. Acquire ACCESS EXCLUSIVE locks to prevent concurrent writes during conversion.
      2. Only if the append-only trigger exists and is enabled while `revision_kind` is absent,
         temporarily disable ONLY `trg_inv_eta_rev_append_only`.
      3. Execute the unmodified `009_inventory_planning_separation.sql` text verbatim.
      4. Immediately re-enable `trg_inv_eta_rev_append_only` and verify `tgenabled = 'O'`.
    Never uses `session_replication_role` and never modifies historical migration files.
    """
    raw = conn.connection.driver_connection
    has_table = conn.execute(text(
        "SELECT to_regclass('inventory.inbound_eta_revision') IS NOT NULL"
    )).scalar()
    if not has_table:
        raw.execute(sql_text)
        return

    has_col = conn.execute(text("""
        SELECT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'inventory'
              AND table_name = 'inbound_eta_revision'
              AND column_name = 'revision_kind'
        )
    """)).scalar()
    trg_enabled = conn.execute(text("""
        SELECT tgenabled FROM pg_trigger
        WHERE tgrelid = 'inventory.inbound_eta_revision'::regclass
          AND tgname = 'trg_inv_eta_rev_append_only'
          AND NOT tgisinternal
    """)).scalar()

    if has_col or trg_enabled != "O":
        raw.execute(sql_text)
        return

    conn.execute(text(
        "LOCK TABLE inventory.inbound_eta_revision, inventory.inbound_receipt_link IN ACCESS EXCLUSIVE MODE"
    ))
    conn.execute(text(
        "ALTER TABLE inventory.inbound_eta_revision DISABLE TRIGGER trg_inv_eta_rev_append_only"
    ))
    try:
        raw.execute(sql_text)
    finally:
        conn.execute(text(
            "ALTER TABLE inventory.inbound_eta_revision ENABLE TRIGGER trg_inv_eta_rev_append_only"
        ))
    rechecked = conn.execute(text("""
        SELECT tgenabled FROM pg_trigger
        WHERE tgrelid = 'inventory.inbound_eta_revision'::regclass
          AND tgname = 'trg_inv_eta_rev_append_only'
          AND NOT tgisinternal
    """)).scalar()
    if rechecked != "O":
        raise RuntimeError("trg_inv_eta_rev_append_only was not restored to enabled state ('O')")


def migrate(url: str, reset: bool = False) -> list[str]:
    engine = get_engine(url)
    applied_now: list[str] = []
    with engine.begin() as conn:
        if reset:
            for schema in APP_SCHEMAS:
                conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
            conn.execute(text("DROP TABLE IF EXISTS public.schema_migrations"))
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS public.schema_migrations ("
            " filename text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        ))
        done = {r[0] for r in conn.execute(text("SELECT filename FROM public.schema_migrations"))}
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if path.name in done:
                continue
            sql_text = path.read_text(encoding="utf-8")
            if path.name == "009_inventory_planning_separation.sql":
                _apply_009_with_append_only_compat(conn, sql_text)
            else:
                # Send the whole file to psycopg with NO parameters, so a literal '%' in
                # PL/pgSQL (e.g. RAISE '... %') is not mistaken for a query placeholder.
                raw = conn.connection.driver_connection
                raw.execute(sql_text)
            conn.execute(text("INSERT INTO public.schema_migrations (filename) VALUES (:f)"),
                         {"f": path.name})
            applied_now.append(path.name)
    return applied_now


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--reset", action="store_true", help="drop app schemas first (dev only)")
    args = parser.parse_args()
    applied = migrate(get_settings().database_url, reset=args.reset)
    print(f"Applied {len(applied)} migration(s): {applied or 'none pending'}")


if __name__ == "__main__":
    main()
