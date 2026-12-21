"""Simulated business clock and stale-recommendation expiration.

Simulated data must never be compared against the computer's wall clock, or a fresh
demo would expire immediately. The business clock is end-of-day UTC of the latest
`facts.our_price` date, with `BUSINESS_CLOCK_OVERRIDE` reserved for tests only.
"""
from datetime import UTC, date, datetime, time

from sqlalchemy import Connection, text

from infra import audit
from infra.settings import get_settings


def parse_override(raw: str) -> datetime:
    """Parse an ISO-8601 date (end-of-day UTC) or datetime (UTC) override string."""
    s = raw.strip()
    if len(s) == 10:  # YYYY-MM-DD
        return datetime.combine(date.fromisoformat(s), time(23, 59, 59), tzinfo=UTC)
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def business_now(conn: Connection) -> datetime | None:
    """Current simulated business timestamp (UTC), or None if no price data exists."""
    override = get_settings().business_clock_override
    if override:
        return parse_override(override)
    latest = conn.execute(text("SELECT max(price_date) FROM facts.our_price")).scalar()
    if latest is None:
        return None
    return datetime.combine(latest, time(23, 59, 59), tzinfo=UTC)


def is_expired(status: str, expires_at: datetime, now: datetime | None) -> bool:
    """True if already EXPIRED, or PENDING and at/past the business clock."""
    if status == "EXPIRED":
        return True
    if status == "PENDING" and now is not None:
        return expires_at.astimezone(UTC) <= now
    return False


def expire_stale(conn: Connection, now: datetime, *, actor: str) -> list[str]:
    """Expire every PENDING recommendation with expires_at <= now inside caller's txn.

    Locks matching rows with FOR UPDATE so concurrent callers never emit duplicate
    RECOMMENDATION_EXPIRED audit rows.
    """
    rows = conn.execute(text("""
        SELECT id, scope_key, expires_at
        FROM recs.recommendation
        WHERE status = 'PENDING' AND expires_at <= :now
        ORDER BY id
        FOR UPDATE"""), {"now": now}).mappings().all()
    expired_ids: list[str] = []
    for r in rows:
        rid = r["id"]
        exp_utc = r["expires_at"].astimezone(UTC)
        conn.execute(text("UPDATE recs.recommendation SET status = 'EXPIRED' WHERE id = :id"),
                     {"id": rid})
        audit.append(conn, actor=actor, action="RECOMMENDATION_EXPIRED",
                     subject=f"recommendation:{rid}",
                     payload={"scope_key": r["scope_key"],
                              "expires_at": exp_utc.isoformat(),
                              "business_now": now.isoformat(),
                              "trigger": "agent_run"})
        expired_ids.append(str(rid))
    return expired_ids
