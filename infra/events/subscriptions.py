"""Explicit deterministic subscription routing (non-retroactive activation semantics)."""
from uuid import UUID, uuid4

from sqlalchemy import Connection, text

from contracts.events import SUPPORTED_EVENT_TYPES, UnsupportedEventError


def register_subscription(
    conn: Connection,
    *,
    consumer_id: str,
    event_type: str,
    schema_version: str = "1.0.0",
    description: str | None = None,
    is_active: bool = True,
) -> UUID:
    """Register or return an existing subscription. Does NOT retroactively create past deliveries."""
    cid = consumer_id.strip()
    if not cid:
        raise ValueError("consumer_id must not be blank")
    versions = SUPPORTED_EVENT_TYPES.get(event_type)
    if versions is None or schema_version not in versions:
        raise UnsupportedEventError(f"unsupported subscription target {event_type}@{schema_version}")

    row = conn.execute(text("""
        SELECT subscription_id FROM events.subscription
        WHERE consumer_id = :cid AND event_type = :et AND schema_version = :sv
    """), {"cid": cid, "et": event_type, "sv": schema_version}).fetchone()
    if row is not None:
        return row[0]

    sub_id = uuid4()
    conn.execute(text("""
        INSERT INTO events.subscription (
            subscription_id, consumer_id, event_type, schema_version, is_active, description
        ) VALUES (:sid, :cid, :et, :sv, :active, :desc)
        ON CONFLICT (consumer_id, event_type, schema_version) DO NOTHING
    """), {"sid": sub_id, "cid": cid, "et": event_type, "sv": schema_version, "active": is_active, "desc": description})

    actual = conn.execute(text("""
        SELECT subscription_id FROM events.subscription
        WHERE consumer_id = :cid AND event_type = :et AND schema_version = :sv
    """), {"cid": cid, "et": event_type, "sv": schema_version}).scalar_one()
    return actual


def set_subscription_active(
    conn: Connection,
    *,
    consumer_id: str,
    event_type: str,
    schema_version: str = "1.0.0",
    is_active: bool,
) -> bool:
    """Enable or disable a subscription without mutating already-created deliveries."""
    res = conn.execute(text("""
        UPDATE events.subscription
        SET is_active = :active, updated_at = now()
        WHERE consumer_id = :cid AND event_type = :et AND schema_version = :sv
    """), {"active": is_active, "cid": consumer_id.strip(), "et": event_type, "sv": schema_version})
    return res.rowcount > 0


def list_subscriptions(conn: Connection, *, active_only: bool = False) -> list[dict]:
    if active_only:
        rows = conn.execute(text("""
            SELECT subscription_id, consumer_id, event_type, schema_version, is_active, activated_at, updated_at, description
            FROM events.subscription
            WHERE is_active = true
            ORDER BY consumer_id, event_type, schema_version
        """)).mappings().all()
    else:
        rows = conn.execute(text("""
            SELECT subscription_id, consumer_id, event_type, schema_version, is_active, activated_at, updated_at, description
            FROM events.subscription
            ORDER BY consumer_id, event_type, schema_version
        """)).mappings().all()
    return [dict(r) for r in rows]
