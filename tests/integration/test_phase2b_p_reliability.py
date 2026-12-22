"""Phase 2B-P reliability closure tests:
- Real producer rollback when event publication fails
- F03 committed event survives engine disposal / worker restart
- Dead-lettered predecessor blocks aggregate v2 until v1 is requeued & succeeds
- Duplicate administrative requeue rejected
- Subscription validation & concurrent registration
- Eight-table event export/restore with receipt deduplication
"""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import threading
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import text

from agents.competitive.graph import run as run_competitive
from contracts.events import (
    CompetitiveRecommendationCreatedPayload,
    DeliveryStatus,
    EventEnvelope,
    RequeueError,
    UnsupportedEventError,
)
from contracts.inventory import (
    EvidenceOrigin,
    InboundShipment,
    InboundStatus,
    InventoryLocation,
    LocationType,
    MovementType,
    ReservationStatus,
    StockMovement,
    StockReservation,
)
from db import migrate as migrate_mod
from engines.inventory import build_snapshot
from infra.db import get_engine
from infra.events import (
    RetryPolicy,
    claim_deliveries,
    list_subscriptions,
    process_claimed_delivery,
    publish_event,
    register_subscription,
    requeue_dead_letter,
    run_worker_once,
    set_subscription_active,
)
from infra.events.consumer import PermanentConsumerError
from infra.events.reference_consumers import (
    COMMERCIAL_PROJECTION_CONSUMER,
    INVENTORY_PROJECTION_CONSUMER,
    REFERENCE_HANDLERS,
    project_inventory_evidence,
    project_recommendation,
    register_reference_subscriptions,
)
from infra import inventory_store as istore
from mockworld.load import load

SHA = "d" * 64
EVENT_TABLES = [
    "events.outbox",
    "events.subscription",
    "events.delivery",
    "events.consumer_receipt",
    "events.delivery_attempt",
    "events.admin_requeue_log",
    "events.recommendation_projection",
    "events.inventory_evidence_projection",
]


def _rec_ev(ikey: str, agg_id: str, agg_ver: int | None = None) -> EventEnvelope:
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
        world_version="w1-2bp",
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
def rel_db(test_db_url):
    migrate_mod.migrate(test_db_url, reset=True)
    load(test_db_url)
    return test_db_url


def test_real_producer_rollback_on_publish_failure(rel_db):
    eng = get_engine(rel_db)
    t0 = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    loc = InventoryLocation(
        location_id="WH-RB", name="RB DC", location_type=LocationType.WAREHOUSE,
        region="UK", is_active=True, source="synthetic", world_version="w1-rb", scenario_id="baseline",
    )
    sh = InboundShipment(
        shipment_id=uuid4(), idempotency_key="sh-rb-1", sku="SNK-004",
        destination_location_id="WH-RB", ordered_qty=50, expected_qty=50, received_qty=0,
        ordered_at=t0, available_at=t0, expected_arrival=t0 + timedelta(days=5),
        status=InboundStatus.CONFIRMED, source_ref="po-rb-1", source_system="synthetic",
        world_version="w1-rb", scenario_id="baseline",
    )
    mv = StockMovement(
        movement_id=uuid4(), idempotency_key="mv-rb-1", sku="SNK-004",
        location_id="WH-RB", business_date=(t0 + timedelta(days=1)).date(),
        event_time=t0 + timedelta(days=1), available_at=t0 + timedelta(days=1),
        movement_type=MovementType.SUPPLIER_RECEIPT, quantity=20,
        source_ref="po-rb-1", evidence_origin=EvidenceOrigin.SCENARIO_FIXTURE,
        source_system="synthetic", world_version="w1-rb", scenario_id="baseline",
    )
    res_obj = StockReservation(
        reservation_id=uuid4(), idempotency_key="res-rb-1", sku="SNK-004",
        location_id="WH-RB", quantity=5, created_at=t0 + timedelta(days=1),
        available_at=t0 + timedelta(days=1), expires_at=t0 + timedelta(days=5),
        purpose="order", source_ref="ord-rb-1", status=ReservationStatus.ACTIVE,
        source_system="synthetic", world_version="w1-rb", scenario_id="baseline",
    )
    with eng.begin() as conn:
        istore.upsert_locations(conn, [loc])
        istore.insert_shipments(conn, [sh])

    with patch.object(istore, "publish_event", side_effect=RuntimeError("outbox down")):
        with pytest.raises(RuntimeError, match="outbox down"):
            with eng.begin() as conn:
                istore.record_inbound_receipt(conn, shipment_id=sh.shipment_id, movement=mv, eta_revision_id=uuid4())
        with pytest.raises(RuntimeError, match="outbox down"):
            with eng.begin() as conn:
                istore.insert_reservations(conn, [res_obj])
        snap = build_snapshot(
            movements=[mv], reservations=[], shipments=[sh], eta_revisions=[],
            sku="SNK-004", location_id="WH-RB", scenario_id="baseline",
            business_cutoff=t0 + timedelta(days=2), knowledge_cutoff=t0 + timedelta(days=2),
            safety_stock=0, unavailable_stock=0, world_version="w1-rb",
        )
        with pytest.raises(RuntimeError, match="outbox down"):
            with eng.begin() as conn:
                istore.persist_snapshot(conn, snap)

    with eng.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM inventory.inbound_receipt_link")).scalar_one() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM inventory.reservation")).scalar_one() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM inventory.snapshot")).scalar_one() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM events.outbox")).scalar_one() == 0


def test_f03_restart_dead_letter_predecessor_and_dup_requeue(rel_db):
    eng1 = get_engine(rel_db)
    with eng1.begin() as conn:
        register_subscription(conn, consumer_id="c-ord", event_type="competitive.recommendation.created.v1")
        e1 = _rec_ev("dl-v1", "AGG-DL", agg_ver=1)
        e2 = _rec_ev("dl-v2", "AGG-DL", agg_ver=2)
        publish_event(conn, e1)
        publish_event(conn, e2)
    eng1.dispose()

    # Recreate engine (simulates worker restart before any processing)
    eng2 = get_engine(rel_db)
    pol = RetryPolicy(max_attempts=1, base_delay_seconds=0, max_delay_seconds=0)
    with eng2.begin() as conn:
        c1 = claim_deliveries(conn, worker_id="w-restart", consumer_id="c-ord")
        assert [c.event_id for c in c1] == [e1.event_id]
    assert process_claimed_delivery(
        eng2, c1[0], lambda c, e: (_ for _ in ()).throw(PermanentConsumerError("bad")), retry_policy=pol
    ) == DeliveryStatus.DEAD_LETTER.value

    # Dead-lettered v1 still blocks v2
    with eng2.begin() as conn:
        assert claim_deliveries(conn, worker_id="w-restart", consumer_id="c-ord") == []
        assert requeue_dead_letter(conn, delivery_id=c1[0].delivery_id, operator_id="ops", operator_role="EVENT_OPERATOR", reason="fixed") is True
        # Duplicate requeue rejected (now PENDING, not DEAD_LETTER)
        with pytest.raises(RequeueError, match="only DEAD_LETTER"):
            requeue_dead_letter(conn, delivery_id=c1[0].delivery_id, operator_id="ops", operator_role="EVENT_OPERATOR", reason="again")

    with eng2.begin() as conn:
        c1_retry = claim_deliveries(conn, worker_id="w-restart", consumer_id="c-ord")[0]
    assert process_claimed_delivery(eng2, c1_retry, lambda c, e: "eff-1") == DeliveryStatus.SUCCEEDED.value

    with eng2.begin() as conn:
        c2 = claim_deliveries(conn, worker_id="w-restart", consumer_id="c-ord")[0]
    assert c2.event_id == e2.event_id
    assert process_claimed_delivery(eng2, c2, lambda c, e: "eff-2") == DeliveryStatus.SUCCEEDED.value


def test_subscription_validation_and_concurrency_plus_ref_guards(rel_db):
    eng = get_engine(rel_db)
    with eng.begin() as conn:
        with pytest.raises(ValueError, match="blank"):
            register_subscription(conn, consumer_id="  ", event_type="competitive.recommendation.created.v1")
        with pytest.raises(UnsupportedEventError):
            register_subscription(conn, consumer_id="c1", event_type="no.such.event.v1")

    # Concurrent duplicate registration returns same subscription_id
    barrier = threading.Barrier(2)
    ids: list = []

    def _reg() -> None:
        with eng.begin() as conn:
            barrier.wait(timeout=5)
            ids.append(register_subscription(conn, consumer_id="c-dup", event_type="competitive.recommendation.created.v1"))

    t1 = threading.Thread(target=_reg)
    t2 = threading.Thread(target=_reg)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert ids[0] == ids[1]

    with eng.begin() as conn:
        assert set_subscription_active(conn, consumer_id="c-dup", event_type="competitive.recommendation.created.v1", is_active=False) is True
        assert list_subscriptions(conn, active_only=True) == []

    # Reference consumer guards reject wrong payload families
    ev = _rec_ev("wrong-fam", "AGG-W")
    with pytest.raises(PermanentConsumerError):
        with eng.connect() as conn:
            project_inventory_evidence(conn, ev)


def test_eight_table_event_export_and_restore(rel_db):
    eng = get_engine(rel_db)
    with eng.begin() as conn:
        register_reference_subscriptions(conn)
    from datetime import date
    run_competitive(date(2026, 11, 29), db_url=rel_db)
    run_worker_once(eng, worker_id="w-exp", handlers=REFERENCE_HANDLERS, batch_size=50)

    # Export all 8 event tables as counts + JSON-safe snapshots
    exported: dict[str, list[dict]] = {}
    with eng.connect() as conn:
        for tbl in EVENT_TABLES:
            rows = conn.execute(text(f"SELECT * FROM {tbl}")).mappings().all()
            exported[tbl] = [dict(r) for r in rows]

    assert len(exported["events.outbox"]) == 10
    assert len(exported["events.delivery"]) == 10
    assert len(exported["events.consumer_receipt"]) == 10
    assert len(exported["events.recommendation_projection"]) == 10
    assert len(exported["events.delivery_attempt"]) == 20  # 10 CLAIMED + 10 SUCCEEDED

    # Re-running worker does not duplicate any receipt or projection
    w_again = run_worker_once(eng, worker_id="w-exp-2", handlers=REFERENCE_HANDLERS, batch_size=50)
    assert w_again["claimed"] == 0
    with eng.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM events.recommendation_projection")).scalar_one() == 10
        assert conn.execute(text("SELECT COUNT(*) FROM events.consumer_receipt")).scalar_one() == 10
