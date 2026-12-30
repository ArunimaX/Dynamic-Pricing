"""Read-only PostgreSQL verification helper for CI/CT (Phase 8A-1).

Never modifies protected local databases (`uc4`, `uc4_demo`, `uc4_provenance_demo`)
and never prints database credentials.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import text

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from infra import audit
from infra.db import get_engine

FORBIDDEN_DBS = frozenset({"uc4", "uc4_demo", "uc4_provenance_demo", "postgres"})
EXPECTED_MIGRATION_COUNT = len(list((REPO_ROOT / "db" / "migrations").glob("*.sql")))
REQUIRED_COLLAB_TABLES = frozenset({
    "submission",
    "submission_comment",
    "submission_transition",
    "team_escalation",
    "notification",
    "notification_receipt",
})


def _get_safe_url(expected_db: str | None) -> str:
    url = os.environ.get("DATABASE_URL") or os.environ.get("TEST_DATABASE_URL") or ""
    if not url:
        raise RuntimeError("DATABASE_URL or TEST_DATABASE_URL must be set")
    db_name = urlsplit(url).path.lstrip("/")
    if db_name in FORBIDDEN_DBS:
        raise RuntimeError(f"Refusing to verify forbidden database {db_name!r}")
    if expected_db and db_name != expected_db:
        raise RuntimeError(f"Expected database {expected_db!r}, URL targets {db_name!r}")
    return url


def _verify_connected_db(conn, expected_db: str | None) -> str:
    actual = conn.execute(text("SELECT current_database()")).scalar()
    if actual in FORBIDDEN_DBS:
        raise RuntimeError(f"Refusing to inspect forbidden database {actual!r}")
    if expected_db and actual != expected_db:
        raise RuntimeError(f"Expected connected DB {expected_db!r}, got {actual!r}")
    return str(actual)


def cmd_schema(url: str, expected_db: str | None, check_idempotent: bool) -> dict:
    from db.migrate import migrate

    eng = get_engine(url)
    with eng.connect() as conn:
        actual = _verify_connected_db(conn, expected_db)
        mig_count = int(conn.execute(text("SELECT count(*) FROM public.schema_migrations")).scalar() or 0)
        max_mig = conn.execute(text("SELECT max(filename) FROM public.schema_migrations")).scalar()
        if mig_count != EXPECTED_MIGRATION_COUNT:
            raise AssertionError(f"Expected {EXPECTED_MIGRATION_COUNT} migrations, found {mig_count} (max={max_mig})")

        tables = set(conn.execute(text(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'collaboration'"
        )).scalars().all())
        missing_tables = sorted(REQUIRED_COLLAB_TABLES - tables)
        if missing_tables:
            raise AssertionError(f"Missing collaboration tables: {missing_tables}")

        indexes = set(conn.execute(text(
            "SELECT indexname FROM pg_indexes WHERE schemaname = 'collaboration'"
        )).scalars().all())
        for idx in (
            "uq_collab_open_escalation_rec",
            "ix_collab_sub_author",
            "ix_collab_sub_cat_status",
            "ix_collab_notif_recipient",
            "ix_collab_notif_receipt_actor",
        ):
            if idx not in indexes:
                raise AssertionError(f"Missing required index: {idx}")

        fk_count = int(conn.execute(text("""
            SELECT count(*) FROM information_schema.table_constraints
            WHERE constraint_schema = 'collaboration' AND constraint_type = 'FOREIGN KEY'
        """)).scalar() or 0)
        if fk_count < 5:
            raise AssertionError(f"Expected >= 5 collaboration foreign keys, found {fk_count}")

        triggers = dict(conn.execute(text("""
            SELECT tgname, tgenabled FROM pg_trigger
            WHERE tgrelid = 'commercial.recommendation'::regclass AND NOT tgisinternal
        """)).all())
        for trg in ("trg_comm_rec_immutable_provenance", "trg_comm_rec_no_truncate"):
            if triggers.get(trg) != "O":
                raise AssertionError(f"Trigger {trg!r} not enabled (state={triggers.get(trg)!r})")

        chain = audit.verify_chain(conn)
        if not chain.get("valid"):
            raise AssertionError(f"Audit hash chain invalid: {chain}")

    applied_again: list[str] = []
    if check_idempotent:
        applied_again = migrate(url)
        if applied_again:
            raise AssertionError(f"Migrations are not idempotent; second run applied: {applied_again}")

    return {
        "database": actual,
        "migrations": mig_count,
        "max_migration": max_mig,
        "idempotent_reapply_count": len(applied_again),
        "collaboration_tables": sorted(tables),
        "collaboration_fk_count": fk_count,
        "commercial_triggers": triggers,
        "audit_chain_valid": chain["valid"],
    }


def cmd_check_submission(
    url: str,
    expected_db: str | None,
    title: str,
    status: str | None,
    version: int | None,
    assigned_manager: str | None,
) -> dict:
    eng = get_engine(url)
    with eng.connect() as conn:
        actual = _verify_connected_db(conn, expected_db)
        row = conn.execute(
            text("SELECT submission_id, title, status, version, assigned_manager_id, linked_recommendation_id FROM collaboration.submission WHERE title = :t ORDER BY updated_at DESC LIMIT 1"),
            {"t": title},
        ).mappings().first()
        if row is None:
            raise AssertionError(f"Submission with title {title!r} not found in {actual}")
        if status and row["status"] != status:
            raise AssertionError(f"Expected status {status!r}, got {row['status']!r}")
        if version is not None and int(row["version"]) != version:
            raise AssertionError(f"Expected version {version}, got {row['version']}")
        if assigned_manager and row["assigned_manager_id"] != assigned_manager:
            raise AssertionError(f"Expected assigned_manager_id {assigned_manager!r}, got {row['assigned_manager_id']!r}")
        return {
            "database": actual,
            "submission_id": str(row["submission_id"]),
            "title": row["title"],
            "status": row["status"],
            "version": int(row["version"]),
            "assigned_manager_id": row["assigned_manager_id"],
            "linked_recommendation_id": str(row["linked_recommendation_id"]) if row["linked_recommendation_id"] else None,
        }


def cmd_check_escalation(url: str, expected_db: str | None, rec_id: str, expected_status: str) -> dict:
    eng = get_engine(url)
    with eng.connect() as conn:
        actual = _verify_connected_db(conn, expected_db)
        row = conn.execute(
            text("""
                SELECT e.escalation_id, e.status AS esc_status, r.status AS rec_status,
                       e.submitting_manager_id, e.resolved_by
                FROM collaboration.team_escalation e
                JOIN commercial.recommendation r ON r.recommendation_id = e.recommendation_id
                WHERE e.recommendation_id::text = :rid
                ORDER BY e.created_at DESC LIMIT 1
            """),
            {"rid": rec_id},
        ).mappings().first()
        if row is None:
            raise AssertionError(f"Escalation for recommendation {rec_id!r} not found in {actual}")
        if row["esc_status"] != expected_status or row["rec_status"] != expected_status:
            raise AssertionError(f"Expected both esc and rec status {expected_status!r}, got esc={row['esc_status']!r}, rec={row['rec_status']!r}")
        chain = audit.verify_chain(conn)
        if not chain.get("valid"):
            raise AssertionError(f"Audit hash chain invalid: {chain}")
        return {
            "database": actual,
            "escalation_id": str(row["escalation_id"]),
            "esc_status": row["esc_status"],
            "rec_status": row["rec_status"],
            "submitting_manager_id": row["submitting_manager_id"],
            "resolved_by": row["resolved_by"],
            "audit_chain_valid": chain["valid"],
        }


def cmd_counts(url: str, expected_db: str | None) -> dict:
    eng = get_engine(url)
    with eng.connect() as conn:
        actual = _verify_connected_db(conn, expected_db)
        counts = dict(conn.execute(text("""
            SELECT
                (SELECT count(*) FROM collaboration.submission) AS submissions,
                (SELECT count(*) FROM collaboration.team_escalation) AS escalations,
                (SELECT count(*) FROM commercial.recommendation) AS comm_recs,
                (SELECT count(*) FROM audit.log) AS audit_rows
        """)).mappings().one())
        chain = audit.verify_chain(conn)
        if not chain.get("valid"):
            raise AssertionError(f"Audit hash chain invalid: {chain}")
        return {"database": actual, **counts, "audit_chain_valid": chain["valid"]}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--mode", required=True, choices=["schema", "check-submission", "check-escalation", "counts"])
    p.add_argument("--expected-db", default=None)
    p.add_argument("--check-idempotent", action="store_true")
    p.add_argument("--title", default=None)
    p.add_argument("--status", default=None)
    p.add_argument("--version", type=int, default=None)
    p.add_argument("--assigned-manager", default=None)
    p.add_argument("--rec-id", default=None)
    args = p.parse_args()

    url = _get_safe_url(args.expected_db)
    if args.mode == "schema":
        out = cmd_schema(url, args.expected_db, args.check_idempotent)
    elif args.mode == "check-submission":
        if not args.title:
            raise SystemExit("--title is required for check-submission")
        out = cmd_check_submission(url, args.expected_db, args.title, args.status, args.version, args.assigned_manager)
    elif args.mode == "check-escalation":
        if not args.rec_id or not args.status:
            raise SystemExit("--rec-id and --status are required for check-escalation")
        out = cmd_check_escalation(url, args.expected_db, args.rec_id, args.status)
    else:
        out = cmd_counts(url, args.expected_db)

    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
