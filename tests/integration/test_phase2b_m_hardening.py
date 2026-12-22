"""Phase 2B-M hardening tests:
- M01: Fail-closed requeue authorization (omitted role, None, blank, wrong role all denied)
- M02: Real subprocess crash recovery immediately AFTER atomic commit (and BEFORE commit)
- M03: Explicit ordering guarantee documentation test (ORDERED_EXISTING_PREDECESSORS)
"""
from datetime import UTC, datetime
from decimal import Decimal
import subprocess
import sys
import time
from uuid import uuid4

import pytest
from sqlalchemy import text

from contracts.events import (
    CompetitiveRecommendationCreatedPayload,
    DeliveryStatus,
    EventEnvelope,
    RequeueError,
)
from db import migrate as migrate_mod
from infra.db import get_engine
from infra.events import (
    RetryPolicy,
    claim_deliveries,
    process_claimed_delivery,
    publish_event,
    recover_expired_leases,
    register_subscription,
    requeue_dead_letter,
    run_worker_once,
)
from infra.events.consumer import PermanentConsumerError

SHA = "f" * 64


def _ev(ikey: str, agg_id: str, agg_ver: int | None = None, world_version: str = "W1") -> EventEnvelope:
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
        scenario_id="baseline",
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
def m_db(test_db_url):
    migrate_mod.migrate(test_db_url, reset=True)
    return test_db_url


def test_m01_requeue_denies_omitted_or_invalid_role(m_db):
    eng = get_engine(m_db)
    with eng.begin() as conn:
        register_subscription(conn, consumer_id="c-m01", event_type="competitive.recommendation.created.v1")
        publish_event(conn, _ev("m01-1", "AGG-M01"))
        item = claim_deliveries(conn, worker_id="w1", consumer_id="c-m01")[0]
    assert process_claimed_delivery(
        eng, item, lambda c, e: (_ for _ in ()).throw(PermanentConsumerError("bad"))
    ) == DeliveryStatus.DEAD_LETTER.value

    # Omitted role -> MUST fail closed
    with pytest.raises(RequeueError, match="not authorized"):
        with eng.begin() as conn:
            requeue_dead_letter(conn, delivery_id=item.delivery_id, operator_id="promothesh", reason="fix")
    # None / blank / wrong role -> MUST fail closed
    for bad_role in (None, "", "   ", "ADMIN", "VIEWER"):
        with pytest.raises(RequeueError, match="not authorized"):
            with eng.begin() as conn:
                requeue_dead_letter(
                    conn, delivery_id=item.delivery_id, operator_id="promothesh",
                    operator_role=bad_role, reason="fix",
                )
    # Explicit EVENT_OPERATOR succeeds
    with eng.begin() as conn:
        assert requeue_dead_letter(
            conn, delivery_id=item.delivery_id, operator_id="promothesh",
            operator_role="EVENT_OPERATOR", reason="transient fixed",
        ) is True


def test_m02_real_subprocess_post_commit_and_pre_commit_crash(m_db):
    eng = get_engine(m_db)
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE IF NOT EXISTS public.test_m02_fx (id uuid PRIMARY KEY, phase text NOT NULL)"))
        conn.execute(text("TRUNCATE public.test_m02_fx"))
        register_subscription(conn, consumer_id="c-m02", event_type="competitive.recommendation.created.v1")
        ev_pre = _ev("m02-pre", "AGG-M02-PRE")
        ev_post = _ev("m02-post", "AGG-M02-POST")
        publish_event(conn, ev_pre)
        publish_event(conn, ev_post)

    # Part A: Subprocess writes effect WITHOUT committing, prints PRE_COMMIT, gets killed -> atomic rollback
    pre_code = f"""
import time
from sqlalchemy import text
from infra.db import get_engine
from infra.events import claim_deliveries
eng = get_engine({m_db!r})
with eng.begin() as conn:
    item = claim_deliveries(conn, worker_id="sub-pre", consumer_id="c-m02", lease_seconds=1)[0]
    conn.execute(text("INSERT INTO public.test_m02_fx (id, phase) VALUES (:id, 'pre')"), {{"id": item.event_id}})
    print(f"PRE_COMMIT:{{item.event_id}}", flush=True)
    time.sleep(30)
"""
    p_pre = subprocess.Popen([sys.executable, "-c", pre_code], stdout=subprocess.PIPE, text=True)
    try:
        assert p_pre.stdout is not None
        line = p_pre.stdout.readline().strip()
        assert line.startswith("PRE_COMMIT:")
        p_pre.terminate()
        p_pre.wait(timeout=10)
    finally:
        if p_pre.poll() is None:
            p_pre.kill()

    with eng.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM public.test_m02_fx")).scalar_one() == 0

    # Part B: Subprocess commits effect + receipt + SUCCEEDED atomically, prints COMMITTED, gets killed
    post_code = f"""
import time
from sqlalchemy import text
from infra.db import get_engine
from infra.events import claim_deliveries, process_claimed_delivery
eng = get_engine({m_db!r})
with eng.begin() as conn:
    item = claim_deliveries(conn, worker_id="sub-post", consumer_id="c-m02", batch_size=1, lease_seconds=30)[0]
def handler(conn, env):
    conn.execute(text("INSERT INTO public.test_m02_fx (id, phase) VALUES (:id, 'post')"), {{"id": env.event_id}})
    return f"m02:{{env.event_id}}"
res = process_claimed_delivery(eng, item, handler)
print(f"COMMITTED:{{res}}:{{item.event_id}}", flush=True)
time.sleep(30)
"""
    p_post = subprocess.Popen([sys.executable, "-c", post_code], stdout=subprocess.PIPE, text=True)
    try:
        assert p_post.stdout is not None
        line = p_post.stdout.readline().strip()
        assert line.startswith("COMMITTED:SUCCEEDED:")
        p_post.terminate()
        p_post.wait(timeout=10)
    finally:
        if p_post.poll() is None:
            p_post.kill()

    # Wait past the 1s lease of ev_pre, recover, and run replacement worker
    time.sleep(1.2)
    pol = RetryPolicy(max_attempts=5, base_delay_seconds=0, max_delay_seconds=0)
    with eng.begin() as conn:
        recover_expired_leases(conn, worker_id="parent", retry_policy=pol)

    def _parent_handler(conn, env):
        conn.execute(text("INSERT INTO public.test_m02_fx (id, phase) VALUES (:id, 'parent')"), {"id": env.event_id})
        return f"m02:{env.event_id}"

    w = run_worker_once(eng, worker_id="parent", handlers={"c-m02": _parent_handler}, retry_policy=pol)
    assert w["succeeded"] == 1  # ONLY the recovered pre-commit event; already-committed event NOT re-run!
    with eng.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM public.test_m02_fx")).scalar_one() == 2
        assert conn.execute(text("SELECT COUNT(*) FROM events.consumer_receipt")).scalar_one() == 2
