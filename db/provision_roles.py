"""Idempotent least-privilege PostgreSQL role provisioning & grant management (SEC-002).

Creates and manages three non-superuser PostgreSQL roles:
  - `uc4_migrator` : schema owner and migration executor (`NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION NOINHERIT`)
  - `uc4_app`      : FastAPI application runtime role (least-privilege DML only, zero DDL, cannot assume migrator)
  - `uc4_readonly` : reporting/inspection role (`SELECT` only on approved tables, zero DML/DDL)

Security rules:
  - Passwords are NEVER embedded in SQL files or source control. Supply them via environment variables
    (`UC4_MIGRATOR_PASSWORD`, `UC4_APP_PASSWORD`, `UC4_READONLY_PASSWORD`) or interactive prompt.
  - Never executes automatically during normal API startup.
  - Refuses to touch protected local demo/dev databases unless explicitly confirmed.

Usage:
    # Step 1 (as provisioning admin): create roles, assign DB/schema create rights for migrator
    python -m db.provision_roles --admin-url "$PG_ADMIN_URL" --db uc4_prod --phase roles

    # Step 2 (as uc4_migrator): apply SQL migrations 001-025
    DATABASE_URL="$UC4_MIGRATOR_URL" python -m db.migrate

    # Step 3 (as uc4_migrator or admin): lock down defaults & apply exact table/sequence grants
    python -m db.provision_roles --admin-url "$UC4_MIGRATOR_URL" --db uc4_prod --phase grants
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path
from typing import Iterable
from urllib.parse import urlsplit

import psycopg
from psycopg import sql

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from db.migrate import APP_SCHEMAS

PROTECTED_DBS = frozenset({"uc4", "uc4_demo", "uc4_provenance_demo", "uc4_collaboration_demo"})

DEFAULT_MIGRATOR_ROLE = "uc4_migrator"
DEFAULT_APP_ROLE = "uc4_app"
DEFAULT_READONLY_ROLE = "uc4_readonly"

# Explicit least-privilege table grants for `uc4_app` (FastAPI runtime).
# Every other application table receives SELECT-only for `uc4_app`; no table grants TRUNCATE/DDL to `uc4_app`.
APP_TABLE_DML: dict[str, dict[str, tuple[str, ...]]] = {
    "audit": {
        "log": ("SELECT", "INSERT"),
    },
    "collaboration": {
        "submission": ("SELECT", "INSERT", "UPDATE", "DELETE"),
        "submission_comment": ("SELECT", "INSERT"),
        "submission_transition": ("SELECT", "INSERT"),
        "team_escalation": ("SELECT", "INSERT", "UPDATE"),
        "notification": ("SELECT", "INSERT", "UPDATE"),
        "notification_receipt": ("SELECT", "INSERT"),
    },
    "commercial": {
        "agent_run": ("SELECT", "INSERT"),
        "recommendation": ("SELECT", "INSERT", "UPDATE"),
        "approval": ("SELECT", "INSERT"),
    },
    "commodity": {
        "recommendation": ("SELECT", "UPDATE"),
        "approval": ("SELECT", "INSERT"),
    },
    "decisions": {
        "approval": ("SELECT", "INSERT"),
    },
    "events": {
        "outbox": ("SELECT", "INSERT"),
        "delivery": ("SELECT", "INSERT", "UPDATE"),
        "delivery_attempt": ("SELECT", "INSERT"),
        "consumer_receipt": ("SELECT", "INSERT"),
    },
    "inventory": {
        "recommendation": ("SELECT", "UPDATE"),
        "approval": ("SELECT", "INSERT"),
        "planning_commitment": ("SELECT", "INSERT", "UPDATE"),
    },
    "promotion": {
        "recommendation": ("SELECT", "UPDATE"),
        "budget_reservation": ("SELECT", "UPDATE"),
        "decision": ("SELECT", "INSERT"),
    },
    "recs": {
        "recommendation": ("SELECT", "UPDATE"),
        "revision_conflict": ("SELECT", "UPDATE"),
    },
}

# Tables in ALL schemas remain SELECT-only for uc4_readonly (zero INSERT/UPDATE/DELETE/TRUNCATE).
ALL_SCHEMAS_WITH_PUBLIC = ("public", *APP_SCHEMAS)


def _to_psycopg_dsn(url: str) -> str:
    """Strip SQLAlchemy driver suffix (e.g. +psycopg) without mutating query params or secrets."""
    cleaned = url.strip()
    if cleaned.startswith("postgresql+psycopg://"):
        return "postgresql://" + cleaned[len("postgresql+psycopg://"):]
    if cleaned.startswith("postgresql+psycopg2://"):
        return "postgresql://" + cleaned[len("postgresql+psycopg2://"):]
    return cleaned


def _guard_target_db(db_name: str, *, allow_protected: bool) -> None:
    if not db_name or db_name in {"postgres", "template0", "template1"}:
        raise ValueError(f"Refusing to provision system database {db_name!r}")
    if db_name in PROTECTED_DBS and not allow_protected:
        raise ValueError(
            f"Refusing to modify protected database {db_name!r} without explicit --allow-protected-db"
        )


def _ensure_role(cur: psycopg.Cursor, role_name: str, password: str) -> None:
    """Create role if absent or refresh password & enforce non-superuser least-privilege flags."""
    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role_name,))
    exists = cur.fetchone() is not None
    attrs = (
        "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS "
        "NOREPLICATION NOINHERIT"
    )
    if exists:
        cur.execute(
            sql.SQL(f"ALTER ROLE {{}} WITH {attrs} PASSWORD {{}}").format(
                sql.Identifier(role_name),
                sql.Literal(password),
            )
        )
    else:
        cur.execute(
            sql.SQL(f"CREATE ROLE {{}} WITH {attrs} PASSWORD {{}}").format(
                sql.Identifier(role_name),
                sql.Literal(password),
            )
        )


def provision_roles(
    admin_url: str,
    *,
    target_db: str,
    migrator_password: str,
    app_password: str,
    readonly_password: str,
    migrator_role: str = DEFAULT_MIGRATOR_ROLE,
    app_role: str = DEFAULT_APP_ROLE,
    readonly_role: str = DEFAULT_READONLY_ROLE,
    allow_protected_db: bool = False,
) -> None:
    """Idempotently create roles and assign database-level connect/ownership rights."""
    _guard_target_db(target_db, allow_protected=allow_protected_db)
    for label, pw in (
        ("migrator_password", migrator_password),
        ("app_password", app_password),
        ("readonly_password", readonly_password),
    ):
        if not pw or len(pw) < 8:
            raise ValueError(f"{label} must be provided and at least 8 characters")
    if len({migrator_role, app_role, readonly_role}) != 3:
        raise ValueError("migrator_role, app_role, and readonly_role must be distinct")

    with psycopg.connect(_to_psycopg_dsn(admin_url), autocommit=True) as conn:
        with conn.cursor() as cur:
            _ensure_role(cur, migrator_role, migrator_password)
            _ensure_role(cur, app_role, app_password)
            _ensure_role(cur, readonly_role, readonly_password)

            # Never allow runtime or readonly roles to assume migrator privileges.
            for child, parent in (
                (app_role, migrator_role),
                (readonly_role, migrator_role),
                (readonly_role, app_role),
                (app_role, readonly_role),
            ):
                cur.execute(
                    sql.SQL("REVOKE {} FROM {}").format(
                        sql.Identifier(parent),
                        sql.Identifier(child),
                    )
                )

            # Restrict PUBLIC access on target database and grant explicit CONNECT.
            cur.execute(
                sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(target_db))
            )
            cur.execute(
                sql.SQL("GRANT CONNECT, CREATE ON DATABASE {} TO {}").format(
                    sql.Identifier(target_db), sql.Identifier(migrator_role)
                )
            )
            for r in (app_role, readonly_role):
                cur.execute(
                    sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                        sql.Identifier(target_db), sql.Identifier(r)
                    )
                )
            # Allow migrator to own & manage schemas/tables cleanly in the target DB without superuser.
            cur.execute(
                sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                    sql.Identifier(target_db), sql.Identifier(migrator_role)
                )
            )

    # Set public-schema baseline inside the target database itself.
    target_dsn = _replace_db_in_dsn(admin_url, target_db)
    with psycopg.connect(_to_psycopg_dsn(target_dsn)) as conn:
        with conn.cursor() as cur:
            cur.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
            cur.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
            cur.execute(
                sql.SQL("GRANT USAGE, CREATE ON SCHEMA public TO {}").format(
                    sql.Identifier(migrator_role)
                )
            )
            cur.execute(
                sql.SQL("GRANT USAGE ON SCHEMA public TO {}, {}").format(
                    sql.Identifier(app_role), sql.Identifier(readonly_role)
                )
            )
        conn.commit()


def _replace_db_in_dsn(url: str, db_name: str) -> str:
    parsed = urlsplit(url.strip())
    return parsed._replace(path=f"/{db_name}").geturl()


def apply_least_privilege_grants(
    migrator_or_admin_url: str,
    *,
    target_db: str,
    migrator_role: str = DEFAULT_MIGRATOR_ROLE,
    app_role: str = DEFAULT_APP_ROLE,
    readonly_role: str = DEFAULT_READONLY_ROLE,
    transfer_ownership: bool = False,
    allow_protected_db: bool = False,
) -> dict[str, int]:
    """Apply least-privilege schema, table, sequence, function, and default privileges.

    Must be run after migrations 001-025 (or any new migration) inside `target_db`.
    Safe to re-run idempotently.
    """
    _guard_target_db(target_db, allow_protected=allow_protected_db)
    with psycopg.connect(_to_psycopg_dsn(migrator_or_admin_url)) as conn:
        with conn.cursor() as cur:
            actual_db = cur.execute("SELECT current_database()").fetchone()[0]
            if actual_db != target_db:
                raise RuntimeError(f"Connected to {actual_db!r}, expected {target_db!r}")

            if transfer_ownership:
                for schema in APP_SCHEMAS:
                    cur.execute(
                        sql.SQL("ALTER SCHEMA IF EXISTS {} OWNER TO {}").format(
                            sql.Identifier(schema), sql.Identifier(migrator_role)
                        )
                    )
                cur.execute(
                    "SELECT schemaname, tablename FROM pg_tables "
                    "WHERE schemaname = ANY(%s) OR (schemaname = 'public' AND tablename = 'schema_migrations')",
                    (list(APP_SCHEMAS),),
                )
                for schema, table in cur.fetchall():
                    cur.execute(
                        sql.SQL("ALTER TABLE {}.{} OWNER TO {}").format(
                            sql.Identifier(schema),
                            sql.Identifier(table),
                            sql.Identifier(migrator_role),
                        )
                    )
                cur.execute(
                    "SELECT sequence_schema, sequence_name FROM information_schema.sequences "
                    "WHERE sequence_schema = ANY(%s)",
                    (list(APP_SCHEMAS),),
                )
                for schema, seq in cur.fetchall():
                    cur.execute(
                        sql.SQL("ALTER SEQUENCE {}.{} OWNER TO {}").format(
                            sql.Identifier(schema),
                            sql.Identifier(seq),
                            sql.Identifier(migrator_role),
                        )
                    )

            # Lock down public & application schemas + grant minimum schema USAGE.
            cur.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
            cur.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
            cur.execute(
                sql.SQL("GRANT USAGE, CREATE ON SCHEMA public TO {}").format(
                    sql.Identifier(migrator_role)
                )
            )
            cur.execute(
                sql.SQL("GRANT USAGE ON SCHEMA public TO {}, {}").format(
                    sql.Identifier(app_role), sql.Identifier(readonly_role)
                )
            )

            existing_schemas: list[str] = []
            for schema in ALL_SCHEMAS_WITH_PUBLIC:
                cur.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (schema,))
                if cur.fetchone() is None:
                    continue
                existing_schemas.append(schema)
                if schema != "public":
                    cur.execute(
                        sql.SQL("REVOKE ALL ON SCHEMA {} FROM PUBLIC").format(sql.Identifier(schema))
                    )
                    cur.execute(
                        sql.SQL("GRANT USAGE, CREATE ON SCHEMA {} TO {}").format(
                            sql.Identifier(schema), sql.Identifier(migrator_role)
                        )
                    )
                    cur.execute(
                        sql.SQL("GRANT USAGE ON SCHEMA {} TO {}, {}").format(
                            sql.Identifier(schema),
                            sql.Identifier(app_role),
                            sql.Identifier(readonly_role),
                        )
                    )

                # Reset PUBLIC/app/readonly privileges on all tables & sequences in schema.
                cur.execute(
                    sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA {} FROM PUBLIC, {}, {}").format(
                        sql.Identifier(schema),
                        sql.Identifier(app_role),
                        sql.Identifier(readonly_role),
                    )
                )
                cur.execute(
                    sql.SQL("REVOKE ALL ON ALL SEQUENCES IN SCHEMA {} FROM PUBLIC, {}, {}").format(
                        sql.Identifier(schema),
                        sql.Identifier(app_role),
                        sql.Identifier(readonly_role),
                    )
                )
                # Ensure readonly & app have SELECT on approved application tables, never TRUNCATE/DDL.
                cur.execute(
                    sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}, {}").format(
                        sql.Identifier(schema),
                        sql.Identifier(readonly_role),
                        sql.Identifier(app_role),
                    )
                )

            # Sequence grants: readonly gets metadata SELECT ONLY (cannot call nextval);
            # app gets USAGE, SELECT on audit.log_seq_seq ONLY (needed for audit.append).
            cur.execute("SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname='audit' AND c.relname='log_seq_seq'")
            seq_count = 0
            if cur.fetchone() is not None:
                cur.execute(
                    sql.SQL("GRANT SELECT ON SEQUENCE audit.log_seq_seq TO {}").format(
                        sql.Identifier(readonly_role)
                    )
                )
                cur.execute(
                    sql.SQL("GRANT USAGE, SELECT ON SEQUENCE audit.log_seq_seq TO {}").format(
                        sql.Identifier(app_role)
                    )
                )
                seq_count = 1

            # Explicit least-privilege DML table grants for `uc4_app`.
            dml_table_count = 0
            for schema, tables in APP_TABLE_DML.items():
                for table, privs in tables.items():
                    priv_sql = sql.SQL(", ").join(sql.SQL(p) for p in privs)
                    cur.execute(
                        sql.SQL("GRANT {} ON TABLE {}.{} TO {}").format(
                            priv_sql,
                            sql.Identifier(schema),
                            sql.Identifier(table),
                            sql.Identifier(app_role),
                        )
                    )
                    dml_table_count += 1

            # Function EXECUTE hygiene: revoke from PUBLIC/readonly; grant trigger/fn EXECUTE only to app & migrator.
            for schema in existing_schemas:
                cur.execute(
                    sql.SQL("REVOKE ALL ON ALL FUNCTIONS IN SCHEMA {} FROM PUBLIC, {}").format(
                        sql.Identifier(schema), sql.Identifier(readonly_role)
                    )
                )
                cur.execute(
                    sql.SQL("GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA {} TO {}, {}").format(
                        sql.Identifier(schema),
                        sql.Identifier(migrator_role),
                        sql.Identifier(app_role),
                    )
                )

            # Default privileges for ALL future objects created by `uc4_migrator` (schema-wide + DB-wide).
            cur.execute(
                sql.SQL("ALTER DEFAULT PRIVILEGES FOR ROLE {} GRANT SELECT ON TABLES TO {}, {}").format(
                    sql.Identifier(migrator_role),
                    sql.Identifier(readonly_role),
                    sql.Identifier(app_role),
                )
            )
            cur.execute(
                sql.SQL("ALTER DEFAULT PRIVILEGES FOR ROLE {} GRANT SELECT ON SEQUENCES TO {}").format(
                    sql.Identifier(migrator_role),
                    sql.Identifier(readonly_role),
                )
            )
            for schema in existing_schemas:
                cur.execute(
                    sql.SQL(
                        "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA {} "
                        "GRANT SELECT ON TABLES TO {}, {}"
                    ).format(
                        sql.Identifier(migrator_role),
                        sql.Identifier(schema),
                        sql.Identifier(readonly_role),
                        sql.Identifier(app_role),
                    )
                )
                cur.execute(
                    sql.SQL(
                        "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA {} "
                        "GRANT SELECT ON SEQUENCES TO {}"
                    ).format(
                        sql.Identifier(migrator_role),
                        sql.Identifier(schema),
                        sql.Identifier(readonly_role),
                    )
                )
        conn.commit()
    return {
        "schemas_configured": len(existing_schemas),
        "dml_tables_granted_to_app": dml_table_count,
        "sequences_configured": seq_count,
    }


def _env_or_prompt(env_name: str, prompt_label: str) -> str:
    val = os.environ.get(env_name, "")
    if val:
        return val
    if not sys.stdin.isatty():
        raise SystemExit(f"Missing required environment variable {env_name}")
    return getpass.getpass(f"{prompt_label}: ")


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--admin-url", default=os.environ.get("PG_ADMIN_URL") or os.environ.get("DATABASE_URL") or "")
    parser.add_argument("--db", required=True, help="Target database name (e.g. uc4_prod)")
    parser.add_argument("--phase", choices=["roles", "grants", "all"], default="all")
    parser.add_argument("--migrator-role", default=DEFAULT_MIGRATOR_ROLE)
    parser.add_argument("--app-role", default=DEFAULT_APP_ROLE)
    parser.add_argument("--readonly-role", default=DEFAULT_READONLY_ROLE)
    parser.add_argument("--transfer-ownership", action="store_true")
    parser.add_argument("--allow-protected-db", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if not args.admin_url:
        raise SystemExit("--admin-url or PG_ADMIN_URL/DATABASE_URL is required")

    out: dict[str, object] = {"target_db": args.db, "phase": args.phase}
    if args.phase in ("roles", "all"):
        provision_roles(
            args.admin_url,
            target_db=args.db,
            migrator_password=_env_or_prompt("UC4_MIGRATOR_PASSWORD", f"Password for {args.migrator_role}"),
            app_password=_env_or_prompt("UC4_APP_PASSWORD", f"Password for {args.app_role}"),
            readonly_password=_env_or_prompt("UC4_READONLY_PASSWORD", f"Password for {args.readonly_role}"),
            migrator_role=args.migrator_role,
            app_role=args.app_role,
            readonly_role=args.readonly_role,
            allow_protected_db=args.allow_protected_db,
        )
        out["roles_provisioned"] = [args.migrator_role, args.app_role, args.readonly_role]

    if args.phase in ("grants", "all"):
        target_url = _replace_db_in_dsn(args.admin_url, args.db)
        out["grants"] = apply_least_privilege_grants(
            target_url,
            target_db=args.db,
            migrator_role=args.migrator_role,
            app_role=args.app_role,
            readonly_role=args.readonly_role,
            transfer_ownership=args.transfer_ownership,
            allow_protected_db=args.allow_protected_db,
        )

    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
