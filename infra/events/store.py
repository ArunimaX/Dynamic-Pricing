"""Transactional outbox publication and controlled administrative dead-letter requeue.

`publish_event(conn, envelope)` NEVER commits independently — it participates strictly
in the caller's database transaction so business writes, immutable event rows, and
per-consumer delivery rows commit or roll back atomically.
"""
import json
from uuid import UUID, uuid4

from sqlalchemy import Connection, text

from contracts.events import (
    DeliveryStatus,
    EventConflictError,
    EventEnvelope,
    PublishOutcome,
    PublishResult,
    RequeueError,
)


def publish_event(conn: Connection, envelope: EventEnvelope) -> PublishResult:
    """Persist an immutable event and create delivery rows for all currently active subscribers."""
    payload_json = json.dumps(envelope.payload_json_dict(), sort_keys=True, separators=(",", ":"))
    existing = conn.execute(text("""
        SELECT event_id, payload_fingerprint FROM events.outbox
        WHERE producer = :producer AND idempotency_key = :ikey
    """), {"producer": envelope.producer, "ikey": envelope.idempotency_key}).fetchone()

    if existing is not None:
        existing_id, existing_fp = existing
        if existing_fp != envelope.payload_fingerprint:
            raise EventConflictError(
                f"conflicting replay for producer={envelope.producer} "
                f"idempotency_key={envelope.idempotency_key}: "
                f"existing={existing_fp[:12]} vs incoming={envelope.payload_fingerprint[:12]}"
            )
        cnt = conn.execute(text(
            "SELECT COUNT(*) FROM events.delivery WHERE event_id = :eid"
        ), {"eid": existing_id}).scalar_one()
        return PublishResult(
            outcome=PublishOutcome.EXACT_REPLAY,
            event_id=existing_id,
            delivery_count=int(cnt),
            payload_fingerprint=existing_fp,
        )

    inserted = conn.execute(text("""
        INSERT INTO events.outbox (
            event_id, event_type, schema_version, producer,
            aggregate_type, aggregate_id, aggregate_version,
            occurred_at, available_at, correlation_id, causation_id,
            idempotency_key, world_version, scenario_id, scope_key,
            payload, payload_fingerprint, evidence_fingerprint
        ) VALUES (
            :event_id, :event_type, :schema_version, :producer,
            :aggregate_type, :aggregate_id, :aggregate_version,
            :occurred_at, :available_at, :correlation_id, :causation_id,
            :idempotency_key, :world_version, :scenario_id, :scope_key,
            CAST(:payload AS jsonb), :payload_fingerprint, :evidence_fingerprint
        )
        ON CONFLICT (producer, idempotency_key) DO NOTHING
        RETURNING event_id
    """), {
        "event_id": envelope.event_id,
        "event_type": envelope.event_type,
        "schema_version": envelope.schema_version,
        "producer": envelope.producer,
        "aggregate_type": envelope.aggregate_type,
        "aggregate_id": envelope.aggregate_id,
        "aggregate_version": envelope.aggregate_version,
        "occurred_at": envelope.occurred_at,
        "available_at": envelope.available_at,
        "correlation_id": envelope.correlation_id,
        "causation_id": envelope.causation_id,
        "idempotency_key": envelope.idempotency_key,
        "world_version": envelope.world_version,
        "scenario_id": envelope.scenario_id,
        "scope_key": envelope.scope_key,
        "payload": payload_json,
        "payload_fingerprint": envelope.payload_fingerprint,
        "evidence_fingerprint": envelope.evidence_fingerprint,
    }).scalar()

    if inserted is None:
        # Lost a concurrent race on (producer, idempotency_key): re-read and verify exact vs conflict
        row = conn.execute(text("""
            SELECT event_id, payload_fingerprint FROM events.outbox
            WHERE producer = :producer AND idempotency_key = :ikey
        """), {"producer": envelope.producer, "ikey": envelope.idempotency_key}).fetchone()
        assert row is not None
        if row[1] != envelope.payload_fingerprint:
            raise EventConflictError(
                f"concurrent conflicting replay for producer={envelope.producer} "
                f"idempotency_key={envelope.idempotency_key}"
            )
        cnt = conn.execute(text(
            "SELECT COUNT(*) FROM events.delivery WHERE event_id = :eid"
        ), {"eid": row[0]}).scalar_one()
        return PublishResult(
            outcome=PublishOutcome.EXACT_REPLAY,
            event_id=row[0],
            delivery_count=int(cnt),
            payload_fingerprint=row[1],
        )

    # Create independent delivery rows for every active subscription matching type + version
    subs = conn.execute(text("""
        SELECT consumer_id FROM events.subscription
        WHERE event_type = :et AND schema_version = :sv AND is_active = true
        ORDER BY consumer_id
    """), {"et": envelope.event_type, "sv": envelope.schema_version}).scalars().all()

    for consumer_id in subs:
        conn.execute(text("""
            INSERT INTO events.delivery (
                delivery_id, event_id, consumer_id, status, next_attempt_at
            ) VALUES (:did, :eid, :cid, 'PENDING', now())
            ON CONFLICT (event_id, consumer_id) DO NOTHING
        """), {"did": uuid4(), "eid": envelope.event_id, "cid": consumer_id})

    return PublishResult(
        outcome=PublishOutcome.CREATED,
        event_id=envelope.event_id,
        delivery_count=len(subs),
        payload_fingerprint=envelope.payload_fingerprint,
    )


def requeue_dead_letter(
    conn: Connection,
    *,
    delivery_id: UUID,
    operator_id: str,
    reason: str,
    operator_role: str | None = None,
) -> bool:
    """Controlled internal administrative requeue of a DEAD_LETTER delivery.

    Fail-closed: callers MUST explicitly supply `operator_role='EVENT_OPERATOR'`.
    Omitting the role, passing None/blank, or passing any unknown role is denied.
    NOTE: This is a simulated internal operator context for the synthetic-data MVP;
    production IdP/RBAC integration is deferred to Phase 7.
    """
    op = (operator_id or "").strip()
    role = (operator_role or "").strip()
    rsn = (reason or "").strip()
    if not op:
        raise RequeueError("operator_id is required for administrative requeue")
    if role != "EVENT_OPERATOR":
        raise RequeueError(
            f"operator role {role!r} is not authorized for dead-letter requeue (requires explicit EVENT_OPERATOR)"
        )
    if len(rsn) < 3:
        raise RequeueError("requeue reason must be at least 3 characters")

    row = conn.execute(text("""
        SELECT delivery_id, event_id, consumer_id, status
        FROM events.delivery
        WHERE delivery_id = :did
        FOR UPDATE
    """), {"did": delivery_id}).fetchone()
    if row is None:
        raise RequeueError(f"delivery {delivery_id} not found")
    if row[3] != DeliveryStatus.DEAD_LETTER:
        raise RequeueError(
            f"delivery {delivery_id} is in status {row[3]}; only DEAD_LETTER deliveries may be requeued"
        )

    # Extra safety: refuse requeue if a successful consumer receipt already exists
    has_receipt = conn.execute(text("""
        SELECT EXISTS (
            SELECT 1 FROM events.consumer_receipt
            WHERE consumer_id = :cid AND event_id = :eid
        )
    """), {"cid": row[2], "eid": row[1]}).scalar()
    if has_receipt:
        raise RequeueError(f"delivery {delivery_id} already has a durable consumer receipt")

    conn.execute(text("""
        UPDATE events.delivery
        SET status = 'PENDING',
            attempt_count = 0,
            next_attempt_at = now(),
            lease_owner = NULL,
            lease_token = NULL,
            lease_expires_at = NULL,
            last_error_code = NULL,
            last_error_summary = NULL
        WHERE delivery_id = :did AND status = 'DEAD_LETTER'
    """), {"did": delivery_id})

    conn.execute(text("""
        INSERT INTO events.admin_requeue_log (
            requeue_id, delivery_id, event_id, consumer_id, operator_id, previous_status, reason
        ) VALUES (:rid, :did, :eid, :cid, :op, 'DEAD_LETTER', :rsn)
    """), {"rid": uuid4(), "did": delivery_id, "eid": row[1], "cid": row[2], "op": op, "rsn": rsn})
    return True
