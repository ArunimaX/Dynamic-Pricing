"""Integration tests for Phase 2B transactional event outbox, routing, ordering, retry, and diagnostics."""
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text

from contracts.events import (
    CompetitiveRecommendationCreatedPayload,
    DeliveryStatus,
    EventConflictError,
    EventEnvelope,
    FailureCategory,
    PublishOutcome,
    RequeueError,
)
from db import migrate as migrate_mod
from infra.db import get_engine
from infra.events import (
    RetryPolicy,
    claim_deliveries,
    list_subscriptions,
    process_claimed_delivery,
    publish_event,
    register_subscription,
    requeue_dead_letter,
    set_subscription_active,
)
from infra.events.consumer import PermanentConsumerError, RetryableConsumerError
from scripts.event_diagnostics import collect_diagnostics

SHA = "a" * 64


def _make_event(
    *,
    ikey: str,
    agg_id: str = "sku=SNK-004|competitor=DISC",
    agg_ver: int | None = None,
    price: str = "0.89",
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
        world_version="w1-test",
        scenario_id=scenario_id,
        scope_key=agg_id,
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
def fresh_events_db(test_db_url):
    migrate_mod.migrate(test_db_url, reset=True)
    return test_db_url


def test_atomic_rollback_and_immutability_triggers(fresh_events_db):
    eng = get_engine(fresh_events_db)
    with eng.begin() as conn:
        register_subscription(conn, consumer_id="c1", event_type="competitive.recommendation.created.v1")

    ev = _make_event(ikey="rollback-1")
    # F01 / F02: exception after publish_event rolls back event and deliveries completely
    with pytest.raises(RuntimeError, match="biz failure"):
        with eng.begin() as conn:
            res = publish_event(conn, ev)
            assert res.outcome == PublishOutcome.CREATED
            raise RuntimeError("biz failure")

    with eng.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM events.outbox")).scalar_one() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM events.delivery")).scalar_one() == 0

    # Commit once, then verify exact replay and conflicting replay
    with eng.begin() as conn:
        r1 = publish_event(conn, ev)
        assert r1.outcome == PublishOutcome.CREATED
        assert r1.delivery_count == 1
        r2 = publish_event(conn, ev)
        assert r2.outcome == PublishOutcome.EXACT_REPLAY
        assert r2.event_id == r1.event_id

    conflict = _make_event(ikey="rollback-1", price="0.79")
    with pytest.raises(EventConflictError):
        with eng.begin() as conn:
            publish_event(conn, conflict)

    # Append-only trigger blocks UPDATE and DELETE on events.outbox
    with pytest.raises(Exception, match="append-only/immutable"):
        with eng.begin() as conn:
            conn.execute(text("UPDATE events.outbox SET scope_key = 'x' WHERE event_id = :eid"), {"eid": ev.event_id})
    with pytest.raises(Exception, match="append-only/immutable"):
        with eng.begin() as conn:
            conn.execute(text("DELETE FROM events.outbox WHERE event_id = :eid"), {"eid": ev.event_id})


def test_subscription_non_retroactive_and_multi_consumer_independence(fresh_events_db):
    eng = get_engine(fresh_events_db)
    ev = _make_event(ikey="multi-1")
    with eng.begin() as conn:
        register_subscription(conn, consumer_id="c-ok", event_type="competitive.recommendation.created.v1")
        register_subscription(conn, consumer_id="c-fail", event_type="competitive.recommendation.created.v1")
        publish_event(conn, ev)
        # Late subscriber must NOT retroactively receive ev
        register_subscription(conn, consumer_id="c-late", event_type="competitive.recommendation.created.v1")
        set_subscription_active(conn, consumer_id="c-late", event_type="competitive.recommendation.created.v1", is_active=False)
        assert len(list_subscriptions(conn, active_only=True)) == 2

    with eng.begin() as conn:
        c_ok = claim_deliveries(conn, worker_id="w1", consumer_id="c-ok")
        c_fail = claim_deliveries(conn, worker_id="w1", consumer_id="c-fail")
        c_late = claim_deliveries(conn, worker_id="w1", consumer_id="c-late")
        assert len(c_ok) == 1
        assert len(c_fail) == 1
        assert len(c_late) == 0

    assert process_claimed_delivery(eng, c_ok[0], lambda c, e: "eff-ok") == DeliveryStatus.SUCCEEDED.value
    assert process_claimed_delivery(
        eng, c_fail[0], lambda c, e: (_ for _ in ()).throw(PermanentConsumerError("bad data")),
    ) == DeliveryStatus.DEAD_LETTER.value

    with eng.connect() as conn:
        diag = collect_diagnostics(conn, correlation_id=ev.correlation_id)
        assert diag["succeeded_deliveries"] == 1
        assert diag["dead_letter_deliveries"] == 1
        assert diag["inconsistencies"]["succeeded_without_receipt"] == 0
        assert len(diag["trace"]) == 2
        # Read-only check: calling diagnostics again returns identical counts
        assert collect_diagnostics(conn, correlation_id=ev.correlation_id) == diag


def test_aggregate_ordering_and_unrelated_sku_parallelism(fresh_events_db):
    eng = get_engine(fresh_events_db)
    with eng.begin() as conn:
        register_subscription(conn, consumer_id="ord", event_type="competitive.recommendation.created.v1")
        ev1 = _make_event(ikey="agg-v1", agg_id="AGG-A", agg_ver=1)
        ev2 = _make_event(ikey="agg-v2", agg_id="AGG-A", agg_ver=2)
        ev_other = _make_event(ikey="agg-b1", agg_id="AGG-B", agg_ver=1)
        publish_event(conn, ev2)
        publish_event(conn, ev1)
        publish_event(conn, ev_other)

    with eng.begin() as conn:
        claimed = claim_deliveries(conn, worker_id="w1", consumer_id="ord")
        claimed_ids = {c.event_id for c in claimed}
        # ev1 and unrelated ev_other are eligible; ev2 MUST wait until ev1 SUCCEEDED
        assert ev1.event_id in claimed_ids
        assert ev_other.event_id in claimed_ids
        assert ev2.event_id not in claimed_ids

    v1_item = next(c for c in claimed if c.event_id == ev1.event_id)
    assert process_claimed_delivery(eng, v1_item, lambda c, e: "eff-v1") == DeliveryStatus.SUCCEEDED.value

    with eng.begin() as conn:
        claimed2 = claim_deliveries(conn, worker_id="w1", consumer_id="ord")
        assert [c.event_id for c in claimed2] == [ev2.event_id]


def test_retry_dead_letter_and_admin_requeue(fresh_events_db):
    eng = get_engine(fresh_events_db)
    pol = RetryPolicy(max_attempts=2, base_delay_seconds=0, max_delay_seconds=0)
    ev = _make_event(ikey="retry-1")
    with eng.begin() as conn:
        register_subscription(conn, consumer_id="c-ret", event_type="competitive.recommendation.created.v1")
        publish_event(conn, ev)

    # Attempt 1: transient failure -> RETRY_WAIT
    with eng.begin() as conn:
        c1 = claim_deliveries(conn, worker_id="w1", consumer_id="c-ret")[0]
    assert process_claimed_delivery(
        eng, c1, lambda c, e: (_ for _ in ()).throw(RetryableConsumerError("temp")), retry_policy=pol
    ) == DeliveryStatus.RETRY_WAIT.value

    # Attempt 2: reaches max_attempts -> DEAD_LETTER
    with eng.begin() as conn:
        c2 = claim_deliveries(conn, worker_id="w1", consumer_id="c-ret")[0]
    assert process_claimed_delivery(
        eng, c2, lambda c, e: (_ for _ in ()).throw(RetryableConsumerError("still down")), retry_policy=pol
    ) == DeliveryStatus.DEAD_LETTER.value

    # Requeue validation rejections
    with pytest.raises(RequeueError, match="operator_id"):
        with eng.begin() as conn:
            requeue_dead_letter(conn, delivery_id=c2.delivery_id, operator_id="  ", reason="fix applied")
    with pytest.raises(RequeueError, match="reason"):
        with eng.begin() as conn:
            requeue_dead_letter(conn, delivery_id=c2.delivery_id, operator_id="ops", operator_role="EVENT_OPERATOR", reason="no")

    # Valid requeue -> PENDING -> SUCCEEDED
    with eng.begin() as conn:
        assert requeue_dead_letter(conn, delivery_id=c2.delivery_id, operator_id="ops:promothesh", operator_role="EVENT_OPERATOR", reason="transient resolved") is True
    with eng.begin() as conn:
        c3 = claim_deliveries(conn, worker_id="w2", consumer_id="c-ret")[0]
    assert process_claimed_delivery(eng, c3, lambda c, e: "eff-recovered", retry_policy=pol) == DeliveryStatus.SUCCEEDED.value

    # SUCCEEDED delivery must NOT be requeued
    with pytest.raises(RequeueError, match="only DEAD_LETTER"):
        with eng.begin() as conn:
            requeue_dead_letter(conn, delivery_id=c3.delivery_id, operator_id="ops:promothesh", operator_role="EVENT_OPERATOR", reason="replay attempt")
