"""Generic typed, idempotent consumer runner bound to fenced PostgreSQL transactions."""
from collections.abc import Callable

from sqlalchemy import Connection, Engine, text

from contracts.events import (
    ClaimedDelivery,
    DeliveryStatus,
    EventEnvelope,
    FailureCategory,
    InvalidLeaseError,
    UnsupportedEventError,
)
from infra.events.dispatcher import (
    DEFAULT_LEASE_SECONDS,
    ack_delivery,
    claim_deliveries,
    fail_delivery,
    recover_expired_leases,
)
from infra.events.retry import DEFAULT_RETRY_POLICY, RetryPolicy

# Callback signature: (conn, envelope) -> optional effect_ref string
ConsumerFn = Callable[[Connection, EventEnvelope], str | None]


class PermanentConsumerError(Exception):
    """Raise from a consumer for non-retryable business/contract errors."""

    def __init__(self, message: str, category: FailureCategory = FailureCategory.INVALID_EVIDENCE):
        super().__init__(message)
        self.category = category


class RetryableConsumerError(Exception):
    """Raise from a consumer for transient retryable errors."""

    def __init__(self, message: str, category: FailureCategory = FailureCategory.RETRYABLE_CONSUMER):
        super().__init__(message)
        self.category = category


def process_claimed_delivery(
    engine: Engine,
    claimed: ClaimedDelivery,
    handler: ConsumerFn,
    *,
    consumer_version: str = "1.0.0",
    retry_policy: RetryPolicy = DEFAULT_RETRY_POLICY,
) -> str:
    """Execute one claimed delivery atomically with receipt check, side effect, and fenced ack."""
    try:
        with engine.begin() as conn:
            # Skip side effect if a durable receipt already exists for (consumer_id, event_id)
            already = conn.execute(text("""
                SELECT effect_ref FROM events.consumer_receipt
                WHERE consumer_id = :cid AND event_id = :eid
            """), {"cid": claimed.consumer_id, "eid": claimed.event_id}).fetchone()
            if already is not None:
                ack_delivery(
                    conn,
                    delivery_id=claimed.delivery_id,
                    lease_token=claimed.lease_token,
                    lease_generation=claimed.lease_generation,
                    worker_id=claimed.lease_owner,
                    consumer_version=consumer_version,
                    effect_ref=already[0],
                )
                return DeliveryStatus.SUCCEEDED.value

            effect_ref = handler(conn, claimed.envelope)
            ack_delivery(
                conn,
                delivery_id=claimed.delivery_id,
                lease_token=claimed.lease_token,
                lease_generation=claimed.lease_generation,
                worker_id=claimed.lease_owner,
                consumer_version=consumer_version,
                effect_ref=effect_ref,
            )
            return DeliveryStatus.SUCCEEDED.value
    except InvalidLeaseError:
        return "STALE_REJECTED"
    except UnsupportedEventError as exc:
        return _record_failure(
            engine, claimed, FailureCategory.UNSUPPORTED_VERSION, str(exc), retry_policy
        )
    except PermanentConsumerError as exc:
        return _record_failure(engine, claimed, exc.category, str(exc), retry_policy)
    except RetryableConsumerError as exc:
        return _record_failure(engine, claimed, exc.category, str(exc), retry_policy)
    except Exception as exc:
        return _record_failure(engine, claimed, FailureCategory.UNEXPECTED, str(exc), retry_policy)


def _record_failure(
    engine: Engine,
    claimed: ClaimedDelivery,
    category: FailureCategory,
    message: str,
    retry_policy: RetryPolicy,
) -> str:
    try:
        with engine.begin() as conn:
            status = fail_delivery(
                conn,
                delivery_id=claimed.delivery_id,
                lease_token=claimed.lease_token,
                lease_generation=claimed.lease_generation,
                worker_id=claimed.lease_owner,
                category=category,
                error_message=message,
                retry_policy=retry_policy,
            )
            return status.value
    except InvalidLeaseError:
        return "STALE_REJECTED"


def run_worker_once(
    engine: Engine,
    *,
    worker_id: str,
    handlers: dict[str, ConsumerFn],
    batch_size: int = 10,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    retry_policy: RetryPolicy = DEFAULT_RETRY_POLICY,
) -> dict[str, int]:
    """Recover expired leases, claim due deliveries across registered consumers, and process once."""
    counts = {"recovered": 0, "claimed": 0, "succeeded": 0, "retry_wait": 0, "dead_letter": 0, "stale_rejected": 0}
    with engine.begin() as conn:
        counts["recovered"] = recover_expired_leases(
            conn, worker_id=worker_id, retry_policy=retry_policy, batch_size=batch_size
        )

    all_claimed: list[ClaimedDelivery] = []
    with engine.begin() as conn:
        for consumer_id in sorted(handlers):
            all_claimed.extend(claim_deliveries(
                conn,
                worker_id=worker_id,
                consumer_id=consumer_id,
                batch_size=batch_size,
                lease_seconds=lease_seconds,
            ))

    counts["claimed"] = len(all_claimed)
    for item in all_claimed:
        outcome = process_claimed_delivery(
            engine, item, handlers[item.consumer_id], retry_policy=retry_policy
        )
        key = outcome.lower()
        if key in counts:
            counts[key] += 1
    return counts
