"""PostgreSQL-backed transactional event outbox, subscriptions, dispatcher, and consumer runner."""
from infra.events.consumer import ConsumerFn, process_claimed_delivery, run_worker_once
from infra.events.dispatcher import (
    DEFAULT_LEASE_SECONDS,
    ack_delivery,
    claim_deliveries,
    fail_delivery,
    recover_expired_leases,
)
from infra.events.retry import RetryPolicy, compute_backoff_seconds, sanitize_error_summary
from infra.events.store import publish_event, requeue_dead_letter
from infra.events.subscriptions import (
    list_subscriptions,
    register_subscription,
    set_subscription_active,
)

__all__ = [
    "ConsumerFn",
    "DEFAULT_LEASE_SECONDS",
    "RetryPolicy",
    "ack_delivery",
    "claim_deliveries",
    "compute_backoff_seconds",
    "fail_delivery",
    "list_subscriptions",
    "process_claimed_delivery",
    "publish_event",
    "recover_expired_leases",
    "register_subscription",
    "requeue_dead_letter",
    "run_worker_once",
    "sanitize_error_summary",
    "set_subscription_active",
]
