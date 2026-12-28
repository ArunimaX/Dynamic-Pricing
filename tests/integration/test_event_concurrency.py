"""Concurrency, lease expiration, stale-worker fencing, and crash-recovery tests (Phase 2B)."""
from datetime import UTC, datetime
from decimal import Decimal
import threading
from uuid import uuid4

import pytest
from sqlalchemy import text

from contracts.events import (
    CompetitiveRecommendationCreatedPayload,
    DeliveryStatus,
    EventEnvelope,
    InvalidLeaseError,
    PublishOutcome,
)
from db import migrate as migrate_mod
from infra.db import get_engine
from infra.events import (
    RetryPolicy,
    ack_delivery,
    claim_deliveries,
    process_claimed_delivery,
    publish_event,
    recover_expired_leases,
    register_subscription,
)

SHA = "b" * 64


def _ev(ikey: str, price: str = "0.89") -> EventEnvelope:
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    return EventEnvelope(
        event_id=uuid4(),
        event_type="competitive.recommendation.created.v1",
        schema_version="1.0.0",
        producer="agent:competitive",
        aggregate_type="recommendation",
        aggregate_id=f"agg-{ikey}",
        occurred_at=t0,
        available_at=t0,
        correlation_id=uuid4(),
        idempotency_key=ikey,
        world_version="w1-conc",
        scenario_id="baseline",
        scope_key=f"scope-{ikey}",
        payload=CompetitiveRecommendationCreatedPayload(
            recommendation_id=uuid4(),
            cycle_id=uuid4(),
            sku="SNK-004",
            competitor_id="DISC",
            action="MATCH",
            current_price=Decimal("0.99"),
            proposed_price=Decimal(price),
            currency="GBP",
            policy_version="policy.competitive@1.1.0",
            policy_sha256=SHA,
            recommendation_evidence_fingerprint=SHA,
            content_checksum=SHA,
        ),
        evidence_fingerprint=SHA,
    )


@pytest.fixture()
def conc_db(test_db_url):
    migrate_mod.migrate(test_db_url, reset=True)
    return test_db_url


def test_two_workers_claim_distinct_deliveries_skip_locked(conc_db):
    eng = get_engine(conc_db)
    with eng.begin() as conn:
        register_subscription(conn, consumer_id="c1", event_type="competitive.recommendation.created.v1")
        publish_event(conn, _ev("k1"))
        publish_event(conn, _ev("k2"))

    barrier = threading.Barrier(2)
    results: dict[str, list] = {}

    def _claim(wid: str) -> None:
        with eng.begin() as conn:
            barrier.wait(timeout=5)
            items = claim_deliveries(conn, worker_id=wid, consumer_id="c1", batch_size=1)
            results[wid] = [i.delivery_id for i in items]

    t1 = threading.Thread(target=_claim, args=("w1",))
    t2 = threading.Thread(target=_claim, args=("w2",))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert len(results["w1"]) == 1
    assert len(results["w2"]) == 1
    assert results["w1"][0] != results["w2"][0]


def test_concurrent_duplicate_publish_is_safe(conc_db):
    eng = get_engine(conc_db)
    with eng.begin() as conn:
        register_subscription(conn, consumer_id="c1", event_type="competitive.recommendation.created.v1")

    ev = _ev("race-1")
    barrier = threading.Barrier(2)
    outcomes: list[PublishOutcome] = []

    def _pub() -> None:
        with eng.begin() as conn:
            barrier.wait(timeout=5)
            outcomes.append(publish_event(conn, ev).outcome)

    t1 = threading.Thread(target=_pub)
    t2 = threading.Thread(target=_pub)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert sorted(o.value for o in outcomes) == ["CREATED", "EXACT_REPLAY"]
    with eng.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM events.outbox")).scalar_one() == 1
        assert conn.execute(text("SELECT COUNT(*) FROM events.delivery")).scalar_one() == 1


def test_f04_f07_lease_expiry_recovery_and_stale_worker_fencing(conc_db):
    eng = get_engine(conc_db)
    with eng.begin() as conn:
        register_subscription(conn, consumer_id="c1", event_type="competitive.recommendation.created.v1")
        publish_event(conn, _ev("lease-1"))

    # Worker A claims (gen=1)
    with eng.begin() as conn:
        wa = claim_deliveries(conn, worker_id="worker-A", consumer_id="c1", lease_seconds=30)[0]
    assert wa.lease_generation == 1

    # Simulate lease expiration deterministically using PostgreSQL clock update
    with eng.begin() as conn:
        conn.execute(text(
            "UPDATE events.delivery SET lease_expires_at = now() - interval '5 seconds' WHERE delivery_id = :did"
        ), {"did": wa.delivery_id})

    # Worker B recovers expired lease and reclaims (gen=2)
    pol = RetryPolicy(max_attempts=5, base_delay_seconds=0, max_delay_seconds=0)
    with eng.begin() as conn:
        assert recover_expired_leases(conn, worker_id="worker-B", retry_policy=pol) == 1
        wb = claim_deliveries(conn, worker_id="worker-B", consumer_id="c1", lease_seconds=30)[0]
    assert wb.lease_generation == 2

    # Stale Worker A attempts late ack -> MUST be rejected with InvalidLeaseError
    with pytest.raises(InvalidLeaseError):
        with eng.begin() as conn:
            ack_delivery(
                conn,
                delivery_id=wa.delivery_id,
                lease_token=wa.lease_token,
                lease_generation=wa.lease_generation,
                worker_id="worker-A",
            )

    # Worker B completes cleanly -> exactly 1 durable consumer receipt
    assert process_claimed_delivery(eng, wb, lambda c, e: "eff-wb") == DeliveryStatus.SUCCEEDED.value
    with eng.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM events.consumer_receipt")).scalar_one() == 1


def test_f05_consumer_exception_rolls_back_side_effect_and_receipt(conc_db):
    eng = get_engine(conc_db)
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE IF NOT EXISTS public.test_fx (id uuid PRIMARY KEY)"))
        conn.execute(text("TRUNCATE public.test_fx"))
        register_subscription(conn, consumer_id="c1", event_type="competitive.recommendation.created.v1")
        publish_event(conn, _ev("fx-1"))

    def _fail_after_write(conn, env):
        conn.execute(text("INSERT INTO public.test_fx (id) VALUES (:id)"), {"id": env.event_id})
        raise RuntimeError("boom before commit")

    with eng.begin() as conn:
        item = claim_deliveries(conn, worker_id="w1", consumer_id="c1")[0]
    assert process_claimed_delivery(eng, item, _fail_after_write) == DeliveryStatus.RETRY_WAIT.value

    with eng.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM public.test_fx")).scalar_one() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM events.consumer_receipt")).scalar_one() == 0
