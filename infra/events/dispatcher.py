"""Atomic worker claiming (`FOR UPDATE SKIP LOCKED`), lease recovery, ordering, and fencing."""
from uuid import UUID, uuid4

from sqlalchemy import Connection, text

from contracts.events import (
    ClaimedDelivery,
    DeliveryStatus,
    EventEnvelope,
    FailureCategory,
    InvalidLeaseError,
    deserialize_payload,
)
from infra.events.retry import (
    DEFAULT_RETRY_POLICY,
    RetryPolicy,
    compute_backoff_seconds,
    sanitize_error_summary,
    should_dead_letter,
)

DEFAULT_LEASE_SECONDS = 30


def _envelope_from_row(row) -> EventEnvelope:
    payload = deserialize_payload(row["event_type"], row["schema_version"], row["payload"])
    return EventEnvelope(
        event_id=row["event_id"],
        event_type=row["event_type"],
        schema_version=row["schema_version"],
        producer=row["producer"],
        aggregate_type=row["aggregate_type"],
        aggregate_id=row["aggregate_id"],
        aggregate_version=row["aggregate_version"],
        occurred_at=row["occurred_at"],
        available_at=row["available_at"],
        recorded_at=row["recorded_at"],
        correlation_id=row["correlation_id"],
        causation_id=row["causation_id"],
        idempotency_key=row["idempotency_key"],
        world_version=row["world_version"],
        scenario_id=row["scenario_id"],
        scope_key=row["scope_key"],
        payload=payload,
        payload_fingerprint=row["payload_fingerprint"],
        evidence_fingerprint=row["evidence_fingerprint"],
    )


def recover_expired_leases(
    conn: Connection,
    *,
    worker_id: str,
    retry_policy: RetryPolicy = DEFAULT_RETRY_POLICY,
    batch_size: int = 50,
) -> int:
    """Reclaim PROCESSING deliveries whose PostgreSQL lease expired.

    Expired leases count against `attempt_count` so crash-only loops eventually dead-letter.
    """
    rows = conn.execute(text("""
        SELECT delivery_id, event_id, consumer_id, attempt_count, lease_generation
        FROM events.delivery
        WHERE status = 'PROCESSING' AND lease_expires_at <= clock_timestamp()
        ORDER BY lease_expires_at, delivery_id
        LIMIT :lim
        FOR UPDATE SKIP LOCKED
    """), {"lim": batch_size}).fetchall()

    recovered = 0
    for did, eid, cid, attempts, gen in rows:
        dead = should_dead_letter(attempts, FailureCategory.LEASE_EXPIRED, retry_policy)
        new_status = DeliveryStatus.DEAD_LETTER if dead else DeliveryStatus.RETRY_WAIT
        delay = 0 if dead else compute_backoff_seconds(attempts, retry_policy)
        conn.execute(text("""
            UPDATE events.delivery
            SET status = :st,
                next_attempt_at = clock_timestamp() + make_interval(secs => :delay),
                lease_owner = NULL,
                lease_token = NULL,
                lease_expires_at = NULL,
                last_error_code = 'LEASE_EXPIRED',
                last_error_summary = 'worker lease expired before acknowledgement'
            WHERE delivery_id = :did
        """), {"st": new_status, "delay": delay, "did": did})
        conn.execute(text("""
            INSERT INTO events.delivery_attempt (
                attempt_id, delivery_id, event_id, consumer_id,
                attempt_number, worker_id, lease_generation,
                outcome, error_category, error_summary, retryable
            ) VALUES (
                :aid, :did, :eid, :cid,
                :anum, :wid, :gen,
                :outcome, 'LEASE_EXPIRED', 'worker lease expired before acknowledgement', :retryable
            )
        """), {
            "aid": uuid4(), "did": did, "eid": eid, "cid": cid,
            "anum": attempts, "wid": worker_id, "gen": max(1, gen),
            "outcome": "DEAD_LETTERED" if dead else "LEASE_RECOVERED",
            "retryable": not dead,
        })
        recovered += 1
    return recovered


def claim_deliveries(
    conn: Connection,
    *,
    worker_id: str,
    consumer_id: str | None = None,
    batch_size: int = 10,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> list[ClaimedDelivery]:
    """Atomically claim due deliveries with `FOR UPDATE SKIP LOCKED` and aggregate ordering.

    Per-aggregate ordering rule: if an event carries `aggregate_version > 1`, it is NOT
    eligible until all earlier versions (< N) for the same (aggregate_type, aggregate_id,
    scenario_id, consumer_id) have reached `SUCCEEDED`.
    """
    wid = worker_id.strip()
    if not wid:
        raise ValueError("worker_id must not be blank")
    if batch_size < 1 or lease_seconds < 1:
        raise ValueError("batch_size and lease_seconds must be >= 1")

    consumer_filter = "AND d.consumer_id = :cid" if consumer_id else ""
    params: dict = {"lim": batch_size}
    if consumer_id:
        params["cid"] = consumer_id

    # consumer_filter is a hardcoded literal or empty string; :lim and :cid are bound.
    rows = conn.execute(text(f"""
        SELECT d.delivery_id, d.event_id, d.consumer_id, d.attempt_count, d.lease_generation,
               o.event_type, o.schema_version, o.producer, o.aggregate_type, o.aggregate_id,
               o.aggregate_version, o.occurred_at, o.available_at, o.recorded_at,
               o.correlation_id, o.causation_id, o.idempotency_key, o.world_version,
               o.scenario_id, o.scope_key, o.payload, o.payload_fingerprint, o.evidence_fingerprint
        FROM events.delivery d
        JOIN events.outbox o ON o.event_id = d.event_id
        WHERE d.status IN ('PENDING', 'RETRY_WAIT')
          AND d.next_attempt_at <= clock_timestamp()
          {consumer_filter}
          AND (
              o.aggregate_version IS NULL
              OR NOT EXISTS (
                  SELECT 1
                  FROM events.outbox prev_o
                  JOIN events.delivery prev_d
                    ON prev_d.event_id = prev_o.event_id AND prev_d.consumer_id = d.consumer_id
                  WHERE prev_o.aggregate_type = o.aggregate_type
                    AND prev_o.aggregate_id = o.aggregate_id
                    AND prev_o.world_version IS NOT DISTINCT FROM o.world_version
                    AND prev_o.scenario_id = o.scenario_id
                    AND prev_o.aggregate_version IS NOT NULL
                    AND prev_o.aggregate_version < o.aggregate_version
                    AND prev_d.status <> 'SUCCEEDED'
              )
          )
        ORDER BY d.next_attempt_at, o.occurred_at, d.delivery_id
        LIMIT :lim
        FOR UPDATE OF d SKIP LOCKED
    """), params).mappings().all()  # nosec B608

    claimed: list[ClaimedDelivery] = []
    for r in rows:
        token = uuid4()
        new_attempt = int(r["attempt_count"]) + 1
        new_gen = int(r["lease_generation"]) + 1
        expires_at = conn.execute(text("""
            UPDATE events.delivery
            SET status = 'PROCESSING',
                attempt_count = :attempt,
                lease_owner = :wid,
                lease_token = :tok,
                lease_generation = :gen,
                lease_expires_at = clock_timestamp() + make_interval(secs => :lease_secs)
            WHERE delivery_id = :did
            RETURNING lease_expires_at
        """), {
            "attempt": new_attempt, "wid": wid, "tok": token, "gen": new_gen,
            "lease_secs": lease_seconds, "did": r["delivery_id"],
        }).scalar_one()

        conn.execute(text("""
            INSERT INTO events.delivery_attempt (
                attempt_id, delivery_id, event_id, consumer_id,
                attempt_number, worker_id, lease_generation, outcome, retryable
            ) VALUES (:aid, :did, :eid, :cid, :anum, :wid, :gen, 'CLAIMED', true)
        """), {
            "aid": uuid4(), "did": r["delivery_id"], "eid": r["event_id"], "cid": r["consumer_id"],
            "anum": new_attempt, "wid": wid, "gen": new_gen,
        })

        claimed.append(ClaimedDelivery(
            delivery_id=r["delivery_id"],
            event_id=r["event_id"],
            consumer_id=r["consumer_id"],
            attempt_count=new_attempt,
            lease_owner=wid,
            lease_token=token,
            lease_generation=new_gen,
            lease_expires_at=expires_at,
            envelope=_envelope_from_row(r),
        ))
    return claimed


def _assert_active_lease(conn: Connection, delivery_id: UUID, lease_token: UUID, lease_generation: int) -> tuple:
    row = conn.execute(text("""
        SELECT event_id, consumer_id, attempt_count, status, lease_token, lease_generation, lease_expires_at
        FROM events.delivery
        WHERE delivery_id = :did
        FOR UPDATE
    """), {"did": delivery_id}).fetchone()
    if row is None:
        raise InvalidLeaseError(f"delivery {delivery_id} not found")
    eid, cid, attempts, status, cur_tok, cur_gen, exp = row
    if status != DeliveryStatus.PROCESSING or cur_tok != lease_token or cur_gen != lease_generation:
        raise InvalidLeaseError(
            f"stale lease for delivery {delivery_id}: status={status}, gen={cur_gen} vs {lease_generation}"
        )
    expired = conn.execute(text("SELECT clock_timestamp() >= :exp"), {"exp": exp}).scalar_one()
    if expired:
        raise InvalidLeaseError(f"lease expired for delivery {delivery_id}")
    return eid, cid, attempts


def ack_delivery(
    conn: Connection,
    *,
    delivery_id: UUID,
    lease_token: UUID,
    lease_generation: int,
    worker_id: str,
    consumer_version: str = "1.0.0",
    effect_ref: str | None = None,
) -> bool:
    """Fenced acknowledgement: writes immutable consumer receipt + marks delivery SUCCEEDED."""
    eid, cid, attempts = _assert_active_lease(conn, delivery_id, lease_token, lease_generation)
    conn.execute(text("""
        INSERT INTO events.consumer_receipt (
            receipt_id, consumer_id, event_id, delivery_id, consumer_version, effect_ref
        ) VALUES (:rid, :cid, :eid, :did, :cver, :eref)
        ON CONFLICT (consumer_id, event_id) DO NOTHING
    """), {
        "rid": uuid4(), "cid": cid, "eid": eid, "did": delivery_id,
        "cver": consumer_version, "eref": effect_ref,
    })
    conn.execute(text("""
        UPDATE events.delivery
        SET status = 'SUCCEEDED',
            completed_at = clock_timestamp(),
            lease_owner = NULL,
            lease_token = NULL,
            lease_expires_at = NULL,
            last_error_code = NULL,
            last_error_summary = NULL
        WHERE delivery_id = :did
    """), {"did": delivery_id})
    conn.execute(text("""
        INSERT INTO events.delivery_attempt (
            attempt_id, delivery_id, event_id, consumer_id,
            attempt_number, worker_id, lease_generation, outcome, retryable
        ) VALUES (:aid, :did, :eid, :cid, :anum, :wid, :gen, 'SUCCEEDED', false)
    """), {
        "aid": uuid4(), "did": delivery_id, "eid": eid, "cid": cid,
        "anum": attempts, "wid": worker_id, "gen": lease_generation,
    })
    return True


def fail_delivery(
    conn: Connection,
    *,
    delivery_id: UUID,
    lease_token: UUID,
    lease_generation: int,
    worker_id: str,
    category: FailureCategory,
    error_message: str,
    retry_policy: RetryPolicy = DEFAULT_RETRY_POLICY,
) -> DeliveryStatus:
    """Fenced failure transition: schedules bounded RETRY_WAIT or moves to DEAD_LETTER."""
    eid, cid, attempts = _assert_active_lease(conn, delivery_id, lease_token, lease_generation)
    summary = sanitize_error_summary(error_message)
    dead = should_dead_letter(attempts, category, retry_policy)
    new_status = DeliveryStatus.DEAD_LETTER if dead else DeliveryStatus.RETRY_WAIT
    delay = 0 if dead else compute_backoff_seconds(attempts, retry_policy)

    conn.execute(text("""
        UPDATE events.delivery
        SET status = :st,
            next_attempt_at = clock_timestamp() + make_interval(secs => :delay),
            lease_owner = NULL,
            lease_token = NULL,
            lease_expires_at = NULL,
            last_error_code = :code,
            last_error_summary = :summary
        WHERE delivery_id = :did
    """), {"st": new_status, "delay": delay, "code": category.value, "summary": summary, "did": delivery_id})
    conn.execute(text("""
        INSERT INTO events.delivery_attempt (
            attempt_id, delivery_id, event_id, consumer_id,
            attempt_number, worker_id, lease_generation,
            outcome, error_category, error_summary, retryable
        ) VALUES (:aid, :did, :eid, :cid, :anum, :wid, :gen, :outcome, :code, :summary, :retryable)
    """), {
        "aid": uuid4(), "did": delivery_id, "eid": eid, "cid": cid,
        "anum": attempts, "wid": worker_id, "gen": lease_generation,
        "outcome": "DEAD_LETTERED" if dead else "RETRY_SCHEDULED",
        "code": category.value, "summary": summary, "retryable": not dead,
    })
    return new_status
