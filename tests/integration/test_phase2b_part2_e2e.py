"""Phase 2B Part II end-to-end acceptance, business producer wiring, and consumer coverage tests."""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import threading
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from agents.competitive.graph import run as run_competitive
from contracts.events import DeliveryStatus, InvalidLeaseError, UnsupportedEventError
from contracts.inventory import (
    EvidenceOrigin,
    InboundShipment,
    InboundStatus,
    InventoryLocation,
    LocationType,
    MovementType,
    StockReservation,
    ReservationStatus,
    StockMovement,
)
from db import migrate as migrate_mod
from engines.inventory import build_snapshot
from infra.db import get_engine
from infra.events import (
    RetryPolicy,
    claim_deliveries,
    process_claimed_delivery,
    recover_expired_leases,
    run_worker_once,
)
from infra.events.consumer import PermanentConsumerError, RetryableConsumerError
from infra.events.reference_consumers import (
    COMMERCIAL_PROJECTION_CONSUMER,
    INVENTORY_PROJECTION_CONSUMER,
    REFERENCE_HANDLERS,
    register_reference_subscriptions,
)
from infra.inventory_store import (
    insert_reservations,
    insert_shipments,
    persist_snapshot,
    record_inbound_receipt,
    transition_reservation,
    upsert_locations,
)
from mockworld.load import load
from scripts.event_diagnostics import collect_diagnostics


@pytest.fixture()
def e2e_db(test_db_url):
    migrate_mod.migrate(test_db_url, reset=True)
    load(test_db_url)
    return test_db_url


def test_full_end_to_end_producers_and_reference_consumers(e2e_db):
    eng = get_engine(e2e_db)
    with eng.begin() as conn:
        register_reference_subscriptions(conn)

    # Stage 2: Competitive Intelligence Agent run 1 -> 10 recs + 10 events + 10 deliveries
    r1 = run_competitive(date(2026, 11, 29), db_url=e2e_db)
    assert len(r1["emitted"]) == 10
    with eng.connect() as conn:
        assert conn.execute(text(
            "SELECT COUNT(*) FROM events.outbox WHERE event_type = 'competitive.recommendation.created.v1'"
        )).scalar_one() == 10

    # Stage 3: Run worker once with reference handlers -> 10 succeeded, 10 projections, 10 receipts
    w1 = run_worker_once(eng, worker_id="w-e2e-1", handlers=REFERENCE_HANDLERS, batch_size=50)
    assert w1["succeeded"] == 10
    assert w1["dead_letter"] == 0
    with eng.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM events.recommendation_projection")).scalar_one() == 10
        assert conn.execute(text(
            "SELECT COUNT(*) FROM events.consumer_receipt WHERE consumer_id = :c"
        ), {"c": COMMERCIAL_PROJECTION_CONSUMER}).scalar_one() == 10

    # Stage 4: Replay competitive cycle -> 0 new recs, 0 new events, 0 duplicate effects
    r2 = run_competitive(date(2026, 11, 29), db_url=e2e_db)
    assert r2["emitted"] == []
    assert r2["skipped_duplicates"] == 10
    with eng.connect() as conn:
        assert conn.execute(text(
            "SELECT COUNT(*) FROM events.outbox WHERE event_type = 'competitive.recommendation.created.v1'"
        )).scalar_one() == 10

    # Stage 5-7: Real inventory receipt, snapshot, and reservation lifecycle
    t0 = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    loc = InventoryLocation(
        location_id="WH-E2E", name="E2E DC", location_type=LocationType.WAREHOUSE,
        region="UK", is_active=True, source="synthetic", world_version="w1-e2e", scenario_id="baseline",
    )
    sh = InboundShipment(
        shipment_id=uuid4(), idempotency_key="sh-e2e-1", sku="SNK-004",
        destination_location_id="WH-E2E", ordered_qty=100, expected_qty=100, received_qty=0,
        ordered_at=t0, available_at=t0, expected_arrival=t0 + timedelta(days=5),
        status=InboundStatus.CONFIRMED, source_ref="po-e2e-1", source_system="synthetic",
        world_version="w1-e2e", scenario_id="baseline",
    )
    mv = StockMovement(
        movement_id=uuid4(), idempotency_key="mv-e2e-rcpt-1", sku="SNK-004",
        location_id="WH-E2E", business_date=(t0 + timedelta(days=2)).date(),
        event_time=t0 + timedelta(days=2), available_at=t0 + timedelta(days=2),
        movement_type=MovementType.SUPPLIER_RECEIPT, quantity=40,
        source_ref="po-e2e-1", evidence_origin=EvidenceOrigin.SCENARIO_FIXTURE,
        source_system="synthetic", world_version="w1-e2e", scenario_id="baseline",
    )
    res_obj = StockReservation(
        reservation_id=uuid4(), idempotency_key="res-e2e-1", sku="SNK-004",
        location_id="WH-E2E", quantity=10, created_at=t0 + timedelta(days=2),
        available_at=t0 + timedelta(days=2), expires_at=t0 + timedelta(days=6),
        purpose="order", source_ref="ord-e2e-1", status=ReservationStatus.ACTIVE,
        source_system="synthetic", world_version="w1-e2e", scenario_id="baseline",
    )
    rcpt_rev_id = uuid4()
    with eng.begin() as conn:
        upsert_locations(conn, [loc])
        insert_shipments(conn, [sh])
        total = record_inbound_receipt(conn, shipment_id=sh.shipment_id, movement=mv, eta_revision_id=rcpt_rev_id)
        assert total == 40
        # Replay receipt -> no duplicate event
        assert record_inbound_receipt(conn, shipment_id=sh.shipment_id, movement=mv, eta_revision_id=rcpt_rev_id) == 40
        snap = build_snapshot(
            movements=[mv], reservations=[res_obj], shipments=[sh], eta_revisions=[],
            sku="SNK-004", location_id="WH-E2E", scenario_id="baseline",
            business_cutoff=t0 + timedelta(days=3), knowledge_cutoff=t0 + timedelta(days=3),
            safety_stock=5, unavailable_stock=0, world_version="w1-e2e",
        )
        assert persist_snapshot(conn, snap) is True
        # Exact snapshot replay -> False, no duplicate event
        assert persist_snapshot(conn, snap) is False
        insert_reservations(conn, [res_obj])
        # Transition ACTIVE -> RELEASED
        transition_reservation(
            conn, res_obj.reservation_id, ReservationStatus.RELEASED,
            event_at=t0 + timedelta(days=3),
        )
        # Duplicate RELEASED -> no-op, no extra event
        transition_reservation(
            conn, res_obj.reservation_id, ReservationStatus.RELEASED,
            event_at=t0 + timedelta(days=3),
        )
    # Contradictory CONSUMED after RELEASED in its own transaction -> rejected by DB trigger
    with pytest.raises((ValueError, DBAPIError), match="terminal state"):
        with eng.begin() as conn:
            transition_reservation(
                conn, res_obj.reservation_id, ReservationStatus.CONSUMED,
                event_at=t0 + timedelta(days=3),
            )

    w2 = run_worker_once(eng, worker_id="w-e2e-2", handlers=REFERENCE_HANDLERS, batch_size=50)
    assert w2["succeeded"] == 4  # receipt + snapshot + res CREATE + res RELEASED
    with eng.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM events.inventory_evidence_projection")).scalar_one() == 4
        diag = collect_diagnostics(conn)
        assert diag["total_events"] == 14
        assert diag["succeeded_deliveries"] == 14
        assert diag["pending_deliveries"] == 0
        assert diag["dead_letter_deliveries"] == 0
        assert diag["inconsistencies"]["succeeded_without_receipt"] == 0


def test_concurrent_reservation_transitions_emit_one_terminal_event(e2e_db):
    eng = get_engine(e2e_db)
    t0 = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    loc = InventoryLocation(
        location_id="WH-CRES", name="CRES DC", location_type=LocationType.WAREHOUSE,
        region="UK", is_active=True, source="synthetic", world_version="w1-cres", scenario_id="baseline",
    )
    r = StockReservation(
        reservation_id=uuid4(), idempotency_key="res-race-1", sku="SNK-004",
        location_id="WH-CRES", quantity=10, created_at=t0, available_at=t0,
        expires_at=t0 + timedelta(days=5), purpose="order", source_ref="ord-race-1",
        status=ReservationStatus.ACTIVE, source_system="synthetic", world_version="w1-cres", scenario_id="baseline",
    )
    with eng.begin() as conn:
        register_reference_subscriptions(conn)
        upsert_locations(conn, [loc])
        insert_reservations(conn, [r])

    barrier = threading.Barrier(2)
    results: list[str] = []
    lock = threading.Lock()

    def _go(status: ReservationStatus) -> None:
        try:
            with eng.begin() as conn:
                barrier.wait(timeout=5)
                transition_reservation(conn, r.reservation_id, status, event_at=t0 + timedelta(hours=2))
            with lock:
                results.append(f"OK:{status}")
        except (ValueError, DBAPIError):
            with lock:
                results.append(f"REJECTED:{status}")

    t1 = threading.Thread(target=_go, args=(ReservationStatus.RELEASED,))
    t2 = threading.Thread(target=_go, args=(ReservationStatus.CONSUMED,))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert sum(1 for x in results if x.startswith("OK:")) == 1
    assert sum(1 for x in results if x.startswith("REJECTED:")) == 1
    with eng.connect() as conn:
        assert conn.execute(text("""
            SELECT COUNT(*) FROM events.outbox
            WHERE event_type = 'inventory.reservation.changed.v1' AND aggregate_id = :rid
        """), {"rid": str(r.reservation_id)}).scalar_one() == 2  # CREATE + exactly 1 terminal


def test_consumer_preexisting_receipt_and_error_branches(e2e_db):
    eng = get_engine(e2e_db)
    with eng.begin() as conn:
        register_reference_subscriptions(conn)
    run_competitive(date(2026, 11, 29), db_url=e2e_db)

    # Empty handlers must leave deliveries untouched
    idle = run_worker_once(eng, worker_id="w-idle", handlers={})
    assert idle["claimed"] == 0

    with eng.begin() as conn:
        items = claim_deliveries(conn, worker_id="w-cov", consumer_id=COMMERCIAL_PROJECTION_CONSUMER, batch_size=3)
    assert len(items) == 3

    # UnsupportedEventError path -> DEAD_LETTER
    assert process_claimed_delivery(
        eng, items[0], lambda c, e: (_ for _ in ()).throw(UnsupportedEventError("v9")),
    ) == DeliveryStatus.DEAD_LETTER.value

    # Pre-existing durable receipt skips handler side effect and acks cleanly
    called = {"n": 0}
    with eng.begin() as conn:
        conn.execute(text("""
            INSERT INTO events.consumer_receipt (
                receipt_id, consumer_id, event_id, delivery_id, consumer_version, effect_ref
            ) VALUES (:rid, :cid, :eid, :did, '1.0.0', 'pre-existing-eff')
        """), {
            "rid": uuid4(), "cid": items[1].consumer_id,
            "eid": items[1].event_id, "did": items[1].delivery_id,
        })

    def _should_not_run(c, e):
        called["n"] += 1
        return "bad"

    assert process_claimed_delivery(eng, items[1], _should_not_run) == DeliveryStatus.SUCCEEDED.value
    assert called["n"] == 0

    # Stale lease during failure recording -> STALE_REJECTED
    with eng.begin() as conn:
        conn.execute(text(
            "UPDATE events.delivery SET lease_expires_at = now() - interval '5 seconds' WHERE delivery_id = :did"
        ), {"did": items[2].delivery_id})
    assert process_claimed_delivery(
        eng, items[2], lambda c, e: (_ for _ in ()).throw(RetryableConsumerError("late")),
    ) == "STALE_REJECTED"
    assert process_claimed_delivery(
        eng, items[2], lambda c, e: "too late",
    ) == "STALE_REJECTED"

    # Lease recovery count check
    with eng.begin() as conn:
        assert recover_expired_leases(conn, worker_id="w-rec", retry_policy=RetryPolicy(max_attempts=5)) >= 1
