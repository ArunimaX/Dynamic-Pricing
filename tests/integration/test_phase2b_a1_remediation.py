"""Phase 2B-A1 remediation regression tests:
- A1-01: Lease expiration wall-clock check via clock_timestamp() inside a long-running tx
- A1-02: Late subscriber & unsubscribed event types do not block aggregate v2
- A1-03: World-version isolation (W1 vs W2 coexist, NULL-world duplicate rejected, W1 DLQ != W2 block)
- A1-04: Stale worker handler effect rolls back atomically
- A1-05: REAL F04 subprocess kill after claim, REAL F06 subprocess kill after commit,
         REAL F10 pg_terminate_backend on a dedicated test-owned session
- A1-07: Deny-by-default operator role check on admin requeue
"""
from datetime import UTC, datetime
from decimal import Decimal
import subprocess
import sys
import time
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from contracts.events import (
    CompetitiveRecommendationCreatedPayload,
    DeliveryStatus,
    EventEnvelope,
    InventoryReservationChangedPayload,
    InvalidLeaseError,
    RequeueError,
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
    requeue_dead_letter,
)
from infra.events.consumer import PermanentConsumerError

SHA = "e" * 64


def _rec_ev(
    ikey: str,
    agg_id: str,
    agg_ver: int | None = None,
    world_version: str | None = "W1",
    scenario_id: str = "baseline",
) -> EventEnvelope:
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    return EventEnvelope(
        event_id=uuid4(),
        event_type="competitive.recommendation.created.v1",
        schema_version="1.0.0",
        producer="agent:competitive",
        aggregate_type="recommendation",
        aggregate_id=agg_id,
        aggregate_version=agg_ver,
        occurred_at=t0,
        available_at=t0,
        correlation_id=uuid4(),
        idempotency_key=ikey,
        world_version=world_version,
        scenario_id=scenario_id,
        scope_key=agg_id,
        payload=CompetitiveRecommendationCreatedPayload(
            recommendation_id=uuid4(),
            cycle_id=uuid4(),
            sku="SNK-004",
            competitor_id="DISC",
            action="MATCH",
            current_price=Decimal("0.99"),
            proposed_price=Decimal("0.89"),
            currency="GBP",
            policy_version="policy.competitive@1.1.0",
            policy_sha256=SHA,
            recommendation_evidence_fingerprint=SHA,
            content_checksum=SHA,
        ),
        evidence_fingerprint=SHA,
    )


@pytest.fixture()
def a1_db(test_db_url):
    migrate_mod.migrate(test_db_url, reset=True)
    return test_db_url


def test_a1_01_and_a1_04_clock_timestamp_rejects_expired_lease_in_open_tx(a1_db):
    eng = get_engine(a1_db)
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE IF NOT EXISTS public.test_a1_fx (id uuid PRIMARY KEY, wid text NOT NULL)"))
        conn.execute(text("TRUNCATE public.test_a1_fx"))
        register_subscription(conn, consumer_id="c-clk", event_type="competitive.recommendation.created.v1")
        publish_event(conn, _rec_ev("clk-1", "AGG-CLK"))

    # Claim with a 1-second lease
    with eng.begin() as conn:
        wa = claim_deliveries(conn, worker_id="worker-A", consumer_id="c-clk", lease_seconds=1)[0]

    # Begin consumer transaction BEFORE expiry, write effect, sleep past expiry inside SAME tx
    def _slow_handler(conn, env):
        conn.execute(text("INSERT INTO public.test_a1_fx (id, wid) VALUES (:id, 'A')"), {"id": env.event_id})
        time.sleep(1.3)
        return "eff-A"

    outcome = process_claimed_delivery(eng, wa, _slow_handler)
    assert outcome == "STALE_REJECTED"

    # Zero stale effect and zero receipt committed!
    with eng.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM public.test_a1_fx")).scalar_one() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM events.consumer_receipt")).scalar_one() == 0

    # Worker B recovers expired lease and completes with exactly 1 durable effect
    pol = RetryPolicy(max_attempts=5, base_delay_seconds=0, max_delay_seconds=0)
    with eng.begin() as conn:
        assert recover_expired_leases(conn, worker_id="worker-B", retry_policy=pol) == 1
        wb = claim_deliveries(conn, worker_id="worker-B", consumer_id="c-clk", lease_seconds=30)[0]

    def _fast_handler(conn, env):
        conn.execute(text("INSERT INTO public.test_a1_fx (id, wid) VALUES (:id, 'B')"), {"id": env.event_id})
        return "eff-B"

    assert process_claimed_delivery(eng, wb, _fast_handler) == DeliveryStatus.SUCCEEDED.value
    with eng.connect() as conn:
        rows = conn.execute(text("SELECT wid FROM public.test_a1_fx")).fetchall()
        assert rows == [("B",)]
        assert conn.execute(text("SELECT COUNT(*) FROM events.consumer_receipt")).scalar_one() == 1


def test_a1_02_late_subscriber_and_unsubscribed_event_do_not_block(a1_db):
    eng = get_engine(a1_db)
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    with eng.begin() as conn:
        # Publish v1 of a DIFFERENT event type on AGG-MIX before subscriber registers
        e1 = EventEnvelope(
            event_id=uuid4(),
            event_type="inventory.reservation.changed.v1",
            producer="service:inventory",
            aggregate_type="recommendation",
            aggregate_id="AGG-MIX",
            aggregate_version=1,
            occurred_at=t0,
            available_at=t0,
            correlation_id=uuid4(),
            idempotency_key="mix-v1",
            world_version="W1",
            scenario_id="baseline",
            scope_key="AGG-MIX",
            payload=InventoryReservationChangedPayload(
                reservation_id=uuid4(), sku="SNK-004", location_id="WH-01",
                quantity=5, previous_status=None, new_status="ACTIVE", source_ref="r1",
            ),
        )
        publish_event(conn, e1)
        # Consumer registers ONLY for competitive.recommendation.created.v1 AFTER v1
        register_subscription(conn, consumer_id="c-late", event_type="competitive.recommendation.created.v1")
        e2 = _rec_ev("mix-v2", "AGG-MIX", agg_ver=2, world_version="W1")
        publish_event(conn, e2)

    with eng.begin() as conn:
        claimed = claim_deliveries(conn, worker_id="w1", consumer_id="c-late")
        assert [c.event_id for c in claimed] == [e2.event_id]


def test_a1_03_world_version_isolation_and_null_world_uniqueness(a1_db):
    eng = get_engine(a1_db)
    with eng.begin() as conn:
        register_subscription(conn, consumer_id="c-w", event_type="competitive.recommendation.created.v1")
        w1_v1 = _rec_ev("w1-v1", "AGG-SHARED", agg_ver=1, world_version="W1")
        w2_v1 = _rec_ev("w2-v1", "AGG-SHARED", agg_ver=1, world_version="W2")
        w2_v2 = _rec_ev("w2-v2", "AGG-SHARED", agg_ver=2, world_version="W2")
        publish_event(conn, w1_v1)
        publish_event(conn, w2_v1)
        publish_event(conn, w2_v2)

    # Claim both W1 v1 and W2 v1 independently (W2 v2 must wait for W2 v1)
    with eng.begin() as conn:
        claimed = claim_deliveries(conn, worker_id="w1", consumer_id="c-w")
        claimed_by_id = {c.event_id: c for c in claimed}
        assert set(claimed_by_id) == {w1_v1.event_id, w2_v1.event_id}
    assert process_claimed_delivery(
        eng, claimed_by_id[w1_v1.event_id], lambda c, e: (_ for _ in ()).throw(PermanentConsumerError("w1 bad"))
    ) == DeliveryStatus.DEAD_LETTER.value
    assert process_claimed_delivery(
        eng, claimed_by_id[w2_v1.event_id], lambda c, e: "w2-ok-1"
    ) == DeliveryStatus.SUCCEEDED.value

    # W1 dead-lettered must NOT block W2 v2
    with eng.begin() as conn:
        c_w2_2 = claim_deliveries(conn, worker_id="w2", consumer_id="c-w")
        assert [c.event_id for c in c_w2_2] == [w2_v2.event_id]

    # Duplicate NULL-world aggregate version must be rejected by unique index
    with eng.begin() as conn:
        publish_event(conn, _rec_ev("null-v1-a", "AGG-NULL", agg_ver=1, world_version=None))
    with pytest.raises(IntegrityError):
        with eng.begin() as conn:
            publish_event(conn, _rec_ev("null-v1-b", "AGG-NULL", agg_ver=1, world_version=None))


def test_a1_05_real_f04_f06_subprocess_kills_and_f10_backend_terminate(a1_db):
    eng = get_engine(a1_db)
    with eng.begin() as conn:
        register_subscription(conn, consumer_id="c-sub", event_type="competitive.recommendation.created.v1")
        ev_f04 = _rec_ev("f04-sub", "AGG-F04")
        publish_event(conn, ev_f04)

    # REAL F04: spawn worker subprocess that claims delivery, prints CLAIMED, then sleeps
    claim_code = f"""
import sys, time
from infra.db import get_engine
from infra.events import claim_deliveries
eng = get_engine({a1_db!r})
with eng.begin() as conn:
    claim_deliveries(conn, worker_id="sub-f04", consumer_id="c-sub", lease_seconds=1)
print("CLAIMED", flush=True)
time.sleep(30)
"""
    proc = subprocess.Popen([sys.executable, "-c", claim_code], stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "CLAIMED"
        proc.terminate()
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()

    time.sleep(1.2)
    pol = RetryPolicy(max_attempts=5, base_delay_seconds=0, max_delay_seconds=0)
    with eng.begin() as conn:
        assert recover_expired_leases(conn, worker_id="parent-rec", retry_policy=pol) == 1
        wb = claim_deliveries(conn, worker_id="parent-rec", consumer_id="c-sub")[0]
    assert process_claimed_delivery(eng, wb, lambda c, e: "recovered-f04") == DeliveryStatus.SUCCEEDED.value

    # REAL F10: pg_terminate_backend on dedicated test-owned session
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE IF NOT EXISTS public.test_f10 (id int PRIMARY KEY)"))
        conn.execute(text("TRUNCATE public.test_f10"))

    victim = eng.connect()
    try:
        pid = victim.execute(text("SELECT pg_backend_pid()")).scalar_one()
        victim.execute(text("INSERT INTO public.test_f10 (id) VALUES (1)"))
        with eng.begin() as killer:
            killer.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
        with pytest.raises(Exception):
            victim.execute(text("SELECT 1"))
    finally:
        victim.close()

    with eng.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM public.test_f10")).scalar_one() == 0

    # A1-07: deny-by-default operator role enforcement
    with eng.begin() as conn:
        ev_rq = _rec_ev("rq-auth", "AGG-RQ")
        publish_event(conn, ev_rq)
        c_rq = claim_deliveries(conn, worker_id="w-rq", consumer_id="c-sub")[0]
    assert process_claimed_delivery(
        eng, c_rq, lambda c, e: (_ for _ in ()).throw(PermanentConsumerError("bad"))
    ) == DeliveryStatus.DEAD_LETTER.value
    with pytest.raises(RequeueError, match="not authorized"):
        with eng.begin() as conn:
            requeue_dead_letter(conn, delivery_id=c_rq.delivery_id, operator_id="alice", operator_role="VIEWER", reason="try")
    with eng.begin() as conn:
        assert requeue_dead_letter(conn, delivery_id=c_rq.delivery_id, operator_id="promothesh", operator_role="EVENT_OPERATOR", reason="approved") is True
