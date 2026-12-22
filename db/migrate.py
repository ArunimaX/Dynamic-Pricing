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
APP_SCHEMAS = ["inventory", "llm", "audit", "decisions", "recs", "facts", "core"]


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
            # Send the whole file to psycopg with NO parameters, so a literal '%' in
            # PL/pgSQL (e.g. RAISE '... %') is not mistaken for a query placeholder.
            raw = conn.connection.driver_connection
            raw.execute(path.read_text(encoding="utf-8"))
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
