"""Read-only diagnostics and trace inspection for the PostgreSQL event outbox (Phase 2B Part I).

Usage:
    python -m scripts.event_diagnostics
    python -m scripts.event_diagnostics --json
    python -m scripts.event_diagnostics --correlation-id <uuid>
"""
import argparse
import json
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, text

from infra.db import get_engine
from infra.settings import get_settings


def collect_diagnostics(
    conn: Connection,
    *,
    event_id: UUID | None = None,
    correlation_id: UUID | None = None,
    aggregate_id: str | None = None,
    consumer_id: str | None = None,
) -> dict[str, Any]:
    """Return read-only summary metrics and optional trace rows without secrets or full payloads."""
    total_events = int(conn.execute(text("SELECT COUNT(*) FROM events.outbox")).scalar_one())
    active_subs = int(conn.execute(text("SELECT COUNT(*) FROM events.subscription WHERE is_active = true")).scalar_one())

    status_rows = conn.execute(text("""
        SELECT status, COUNT(*) FROM events.delivery GROUP BY status
    """)).fetchall()
    by_status = {r[0]: int(r[1]) for r in status_rows}

    expired_leases = int(conn.execute(text("""
        SELECT COUNT(*) FROM events.delivery
        WHERE status = 'PROCESSING' AND lease_expires_at <= now()
    """)).scalar_one())

    oldest_pending_age_sec = conn.execute(text("""
        SELECT EXTRACT(EPOCH FROM (now() - MIN(created_at)))
        FROM events.delivery WHERE status IN ('PENDING', 'RETRY_WAIT')
    """)).scalar()

    consumer_rows = conn.execute(text("""
        SELECT consumer_id, status, COUNT(*)
        FROM events.delivery
        GROUP BY consumer_id, status
        ORDER BY consumer_id, status
    """)).fetchall()
    per_consumer: dict[str, dict[str, int]] = {}
    for cid, st, cnt in consumer_rows:
        per_consumer.setdefault(cid, {})[st] = int(cnt)

    recent_failures = [
        {
            "delivery_id": str(r["delivery_id"]),
            "event_id": str(r["event_id"]),
            "consumer_id": r["consumer_id"],
            "status": r["status"],
            "attempt_count": int(r["attempt_count"]),
            "error_code": r["last_error_code"],
            "error_summary": r["last_error_summary"],
        }
        for r in conn.execute(text("""
            SELECT delivery_id, event_id, consumer_id, status, attempt_count,
                   last_error_code, last_error_summary
            FROM events.delivery
            WHERE last_error_code IS NOT NULL
            ORDER BY created_at DESC, delivery_id
            LIMIT 20
        """)).mappings().all()
    ]

    # Orphan / consistency checks
    succeeded_without_receipt = int(conn.execute(text("""
        SELECT COUNT(*) FROM events.delivery d
        WHERE d.status = 'SUCCEEDED'
          AND NOT EXISTS (
              SELECT 1 FROM events.consumer_receipt r
              WHERE r.consumer_id = d.consumer_id AND r.event_id = d.event_id
          )
    """)).scalar_one())

    result: dict[str, Any] = {
        "total_events": total_events,
        "active_subscriptions": active_subs,
        "total_deliveries": sum(by_status.values()),
        "pending_deliveries": by_status.get("PENDING", 0),
        "processing_deliveries": by_status.get("PROCESSING", 0),
        "retry_wait_deliveries": by_status.get("RETRY_WAIT", 0),
        "succeeded_deliveries": by_status.get("SUCCEEDED", 0),
        "dead_letter_deliveries": by_status.get("DEAD_LETTER", 0),
        "expired_leases": expired_leases,
        "oldest_pending_age_seconds": (
            round(float(oldest_pending_age_sec), 2) if oldest_pending_age_sec is not None else None
        ),
        "per_consumer_backlog": per_consumer,
        "recent_sanitized_failures": recent_failures,
        "inconsistencies": {
            "succeeded_without_receipt": succeeded_without_receipt,
        },
    }

    if any(x is not None for x in (event_id, correlation_id, aggregate_id, consumer_id)):
        clauses = []
        params: dict[str, Any] = {}
        if event_id is not None:
            clauses.append("o.event_id = :eid")
            params["eid"] = event_id
        if correlation_id is not None:
            clauses.append("o.correlation_id = :corr")
            params["corr"] = correlation_id
        if aggregate_id is not None:
            clauses.append("o.aggregate_id = :agg")
            params["agg"] = aggregate_id
        if consumer_id is not None:
            clauses.append("d.consumer_id = :cid")
            params["cid"] = consumer_id
        where = "WHERE " + " AND ".join(clauses)
        trace_rows = conn.execute(text(f"""
            SELECT o.event_id, o.event_type, o.aggregate_id, o.aggregate_version,
                   o.correlation_id, d.consumer_id, d.status, d.attempt_count
            FROM events.outbox o
            LEFT JOIN events.delivery d ON d.event_id = o.event_id
            {where}
            ORDER BY o.occurred_at, o.event_id, d.consumer_id
            LIMIT 100
        """), params).mappings().all()
        result["trace"] = [
            {
                "event_id": str(r["event_id"]),
                "event_type": r["event_type"],
                "aggregate_id": r["aggregate_id"],
                "aggregate_version": r["aggregate_version"],
                "correlation_id": str(r["correlation_id"]),
                "consumer_id": r["consumer_id"],
                "status": r["status"],
                "attempt_count": int(r["attempt_count"]) if r["attempt_count"] is not None else 0,
            }
            for r in trace_rows
        ]
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description="Read-only event outbox diagnostics.")
    ap.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    ap.add_argument("--event-id", type=UUID)
    ap.add_argument("--correlation-id", type=UUID)
    ap.add_argument("--aggregate-id")
    ap.add_argument("--consumer-id")
    args = ap.parse_args()

    with get_engine(get_settings().database_url).connect() as conn:
        diag = collect_diagnostics(
            conn,
            event_id=args.event_id,
            correlation_id=args.correlation_id,
            aggregate_id=args.aggregate_id,
            consumer_id=args.consumer_id,
        )
    if args.json:
        print(json.dumps(diag, indent=2, sort_keys=True))
        return
    print(
        f"events={diag['total_events']} subs={diag['active_subscriptions']} "
        f"deliveries={diag['total_deliveries']} "
        f"(pending={diag['pending_deliveries']}, processing={diag['processing_deliveries']}, "
        f"retry_wait={diag['retry_wait_deliveries']}, succeeded={diag['succeeded_deliveries']}, "
        f"dead_letter={diag['dead_letter_deliveries']}, expired_leases={diag['expired_leases']})"
    )


if __name__ == "__main__":
    main()
