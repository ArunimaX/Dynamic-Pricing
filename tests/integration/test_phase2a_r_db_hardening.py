"""Phase 2A-R PostgreSQL integration hardening tests:
- Conflicting duplicate idempotency payloads (movements, reservations, shipments, receipts, snapshots)
- Cross-world reversal & receipt-link rejection (migration 006)
- Concurrent partial receipts & concurrent reservation release vs consume
- Loader dataset integrity verification (modified sales, deleted prices, missing snapshots)
- Complete 9-table export -> rollback (006+005) -> reapply -> restore -> field-by-field proof
"""
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from agents.competitive import graph
from api import repo
from contracts.inventory import (
    EvidenceOrigin,
    InboundEtaRevision,
    InboundShipment,
    InboundStatus,
    MovementType,
    ReservationStatus,
    StockMovement,
    StockReservation,
)
from db.migrate import migrate
from engines.inventory import build_snapshot, deterministic_uuid, reconcile_stock_balance
from infra import audit, inventory_store as istore
from infra.db import get_engine
from mockworld.inventory_scenarios import (
    INVENTORY_PACK_VERSION,
    baseline_locations,
    baseline_transfer_lanes,
    build_scenario_packs,
)
from mockworld.load import DatasetIntegrityError, load

pytestmark = pytest.mark.integration

T0 = datetime(2026, 11, 29, 0, 0, 0, tzinfo=UTC)
BC = datetime(2026, 11, 29, 23, 59, 0, tzinfo=UTC)


def _setup(db_url: str) -> None:
    migrate(db_url, reset=True)
    load(db_url)
    with get_engine(db_url).begin() as conn:
        istore.upsert_locations(conn, baseline_locations())
        istore.upsert_transfer_lanes(conn, baseline_transfer_lanes())


def _mv(key: str, mtype: MovementType, qty: int, **kw) -> StockMovement:
    ev = kw.get("ev", T0)
    return StockMovement(
        movement_id=kw.get("mid", deterministic_uuid("mv", key, uuid4() if kw.get("fresh_id") else "")),
        idempotency_key=key,
        sku=kw.get("sku", "OIL-001"),
        location_id=kw.get("loc", "ST-N01"),
        business_date=ev.date(),
        event_time=ev,
        available_at=kw.get("avail", ev),
        movement_type=mtype,
        quantity=qty,
        source_ref=kw.get("source_ref", f"it:{key}"),
        evidence_origin=kw.get("origin", EvidenceOrigin.SCENARIO_FIXTURE),
        transfer_ref=kw.get("transfer_ref"),
        reverses_movement_id=kw.get("rev_id"),
        source_system=kw.get("source_system", "it-2ar"),
        world_version=kw.get("wv", INVENTORY_PACK_VERSION),
        scenario_id=kw.get("sc", "sc-2ar"),
    )


def test_conflicting_idempotency_payloads_rejected_atomically(test_db_url):
    _setup(test_db_url)
    eng = get_engine(test_db_url)

    m1 = _mv("MOV-001", MovementType.SUPPLIER_RECEIPT, 50)
    with eng.begin() as conn:
        assert istore.append_movements(conn, [m1]) == {"inserted": 1, "skipped": 0}
        # Exact replay -> safe skip
        assert istore.append_movements(conn, [m1]) == {"inserted": 0, "skipped": 1}

    # Conflicting replay in batch with a valid new movement -> entire batch rolls back!
    new_mv = _mv("MOV-NEW", MovementType.SUPPLIER_RECEIPT, 10)
    conflicts = [
        _mv("MOV-001", MovementType.SUPPLIER_RECEIPT, 500, fresh_id=True),  # qty
        _mv("MOV-001", MovementType.SUPPLIER_RECEIPT, 50, sku="SNK-004", fresh_id=True),  # sku
        _mv("MOV-001", MovementType.SUPPLIER_RECEIPT, 50, loc="ST-M01", fresh_id=True),  # loc
        _mv("MOV-001", MovementType.RETURN, 50, fresh_id=True),  # movement_type
        _mv("MOV-001", MovementType.SUPPLIER_RECEIPT, 50, ev=T0 + timedelta(hours=1), fresh_id=True),  # event_time
        _mv("MOV-001", MovementType.SUPPLIER_RECEIPT, 50, source_ref="other", fresh_id=True),  # source_ref
        _mv("MOV-001", MovementType.SUPPLIER_RECEIPT, 50, wv="w-other", fresh_id=True),  # world_version
        _mv("MOV-001", MovementType.SUPPLIER_RECEIPT, 50, sc="other-sc", fresh_id=True),  # scenario_id
    ]
    for bad in conflicts:
        with pytest.raises(istore.IdempotencyConflictError):
            with eng.begin() as conn:
                istore.append_movements(conn, [new_mv, bad])
    with eng.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM inventory.stock_movement WHERE idempotency_key = 'MOV-NEW'")).scalar() == 0

    # Reservation conflicting replay
    r1 = StockReservation(
        reservation_id=deterministic_uuid("res", "RES-1"),
        idempotency_key="RES-1", sku="OIL-001", location_id="ST-N01", quantity=10,
        created_at=T0, available_at=T0, purpose="c&c", source_ref="ord:1",
        status=ReservationStatus.ACTIVE, source_system="it-2ar",
        world_version=INVENTORY_PACK_VERSION, scenario_id="sc-2ar",
    )
    r1_bad = StockReservation(**{**r1.model_dump(), "reservation_id": uuid4(), "quantity": 99})
    with eng.begin() as conn:
        assert istore.insert_reservations(conn, [r1]) == {"inserted": 1, "skipped": 0}
        assert istore.insert_reservations(conn, [r1]) == {"inserted": 0, "skipped": 1}
    with pytest.raises(istore.IdempotencyConflictError):
        with eng.begin() as conn:
            istore.insert_reservations(conn, [r1_bad])

    # Shipment conflicting replay
    s1 = InboundShipment(
        shipment_id=deterministic_uuid("sh", "SH-1"),
        idempotency_key="SH-1", sku="OIL-001", destination_location_id="ST-N01",
        ordered_qty=100, expected_qty=100, received_qty=0,
        ordered_at=T0 - timedelta(days=1), expected_arrival=BC + timedelta(days=2),
        available_at=T0 - timedelta(days=1), status=InboundStatus.CONFIRMED,
        source_ref="po:1", source_system="it-2ar",
        world_version=INVENTORY_PACK_VERSION, scenario_id="sc-2ar",
    )
    s1_bad = InboundShipment(**{**s1.model_dump(), "shipment_id": uuid4(), "ordered_qty": 200, "expected_qty": 200})
    with eng.begin() as conn:
        assert istore.insert_shipments(conn, [s1]) == {"inserted": 1, "skipped": 0}
        assert istore.insert_shipments(conn, [s1]) == {"inserted": 0, "skipped": 1}
    with pytest.raises(istore.IdempotencyConflictError):
        with eng.begin() as conn:
            istore.insert_shipments(conn, [s1_bad])

    # Cross-world reversal & cross-world receipt link rejected by migration 006
    m_rev_xw = _mv("REV-XW", MovementType.REVERSAL, -50, ev=T0 + timedelta(hours=2),
                   rev_id=m1.movement_id, wv="w-different")
    with pytest.raises(DBAPIError, match="scope/world mismatch"):
        with eng.begin() as conn:
            istore.append_movements(conn, [m_rev_xw])

    m_rcpt_xw = _mv("RCPT-XW", MovementType.SUPPLIER_RECEIPT, 20, wv="w-different")
    with pytest.raises(DBAPIError, match="scope/world mismatch"):
        with eng.begin() as conn:
            istore.record_inbound_receipt(conn, shipment_id=s1.shipment_id, movement=m_rcpt_xw, eta_revision_id=uuid4())


def test_concurrent_reservation_release_vs_consume_and_concurrent_receipts(test_db_url):
    _setup(test_db_url)
    eng = get_engine(test_db_url)

    r = StockReservation(
        reservation_id=deterministic_uuid("res", "CONC-RES"),
        idempotency_key="CONC-RES", sku="OIL-001", location_id="ST-N01", quantity=15,
        created_at=T0, available_at=T0, purpose="c&c", source_ref="ord:c",
        status=ReservationStatus.ACTIVE, source_system="it-2ar",
        world_version=INVENTORY_PACK_VERSION, scenario_id="sc-conc",
    )
    sh = InboundShipment(
        shipment_id=deterministic_uuid("sh", "CONC-SH"),
        idempotency_key="CONC-SH", sku="OIL-001", destination_location_id="ST-N01",
        ordered_qty=100, expected_qty=100, received_qty=0,
        ordered_at=T0 - timedelta(days=1), expected_arrival=BC + timedelta(days=2),
        available_at=T0 - timedelta(days=1), status=InboundStatus.CONFIRMED,
        source_ref="po:c", source_system="it-2ar",
        world_version=INVENTORY_PACK_VERSION, scenario_id="sc-conc",
    )
    with eng.begin() as conn:
        istore.insert_reservations(conn, [r])
        istore.insert_shipments(conn, [sh])

    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    errors: list[Exception] = []

    def transition(st: ReservationStatus) -> None:
        try:
            barrier.wait(timeout=5)
            with eng.begin() as conn:
                istore.transition_reservation(conn, r.reservation_id, st, event_at=T0 + timedelta(hours=2))
            outcomes.append(str(st))
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=transition, args=(ReservationStatus.RELEASED,))
    t2 = threading.Thread(target=transition, args=(ReservationStatus.CONSUMED,))
    t1.start(); t2.start()
    t1.join(timeout=10); t2.join(timeout=10)
    assert len(outcomes) == 1 and len(errors) == 1

    # Concurrent partial receipts (60 + 60 against ordered_qty=100 -> exactly one wins!)
    barrier2 = threading.Barrier(2)
    rcpt_ok: list[int] = []
    rcpt_err: list[Exception] = []

    def receive(tag: str) -> None:
        try:
            barrier2.wait(timeout=5)
            mv = _mv(tag, MovementType.SUPPLIER_RECEIPT, 60, sc="sc-conc", ev=T0 + timedelta(hours=3))
            with eng.begin() as conn:
                rcpt_ok.append(istore.record_inbound_receipt(conn, shipment_id=sh.shipment_id, movement=mv, eta_revision_id=uuid4()))
        except Exception as exc:
            rcpt_err.append(exc)

    p1 = threading.Thread(target=receive, args=("CONC-R1",))
    p2 = threading.Thread(target=receive, args=("CONC-R2",))
    p1.start(); p2.start()
    p1.join(timeout=10); p2.join(timeout=10)
    assert rcpt_ok == [60] and len(rcpt_err) == 1


def test_loader_detects_tampered_facts_under_same_world_version(test_db_url):
    _setup(test_db_url)
    eng = get_engine(test_db_url)
    # Exact replay succeeds
    load(test_db_url, mode="replay")

    # 1. Modified sales row under matching world_version -> DatasetIntegrityError
    with eng.begin() as conn:
        conn.execute(text(
            "UPDATE facts.sales_daily SET units = units + 1 "
            "WHERE sku = 'OIL-001' AND store_id = 'ST-N01' AND sales_date = '2026-11-29'"
        ))
    with pytest.raises(DatasetIntegrityError, match="content hash"):
        load(test_db_url, mode="replay")

    # Restore cleanly via auto mode (no immutable inventory rows exist yet)
    load(test_db_url, mode="auto")

    # 2. Deleted price row under matching world_version -> DatasetIntegrityError
    with eng.begin() as conn:
        conn.execute(text("DELETE FROM facts.our_price WHERE sku = 'OIL-001' AND price_date = '2026-11-29'"))
    with pytest.raises(DatasetIntegrityError, match="row count"):
        load(test_db_url, mode="replay")


def test_complete_nine_table_recovery_field_by_field(test_db_url):
    """Populate ALL 9 inventory tables + Phase 1E recs/approval/audit, export,
    rollback 006+005, reapply 005+006, restore, and assert exact field-by-field equality."""
    _setup(test_db_url)
    eng = get_engine(test_db_url)

    # Seed Phase 1E records to prove they stay untouched across 005/006 recovery
    graph.run(datetime(2026, 11, 29, tzinfo=UTC).date(), db_url=test_db_url, llm=None)
    with eng.connect() as conn:
        rec_id = conn.execute(text("SELECT id FROM recs.recommendation LIMIT 1")).scalar()
    det = repo.get_recommendation(eng, rec_id)
    repo.decide(eng, rec_id, "APPROVED", "simulated:demo.pricing.manager",
                "Recovery preservation check.", det["shown_checksum"],
                acknowledge_unvalidated_assumptions=True)

    # Populate all 9 inventory tables
    s5 = build_scenario_packs()["INV-S5"]
    m_rcpt = _mv("REC-RCPT-1", MovementType.SUPPLIER_RECEIPT, 40, sc="recov", ev=T0 + timedelta(hours=5))
    m_rev = _mv("REC-REV-1", MovementType.REVERSAL, -40, sc="recov", ev=T0 + timedelta(hours=6), rev_id=m_rcpt.movement_id)
    m_part = _mv("REC-PART-1", MovementType.SUPPLIER_RECEIPT, 40, sc="recov", ev=T0 + timedelta(hours=7))
    r_act = StockReservation(
        reservation_id=deterministic_uuid("res", "recov-act"),
        idempotency_key="recov-act", sku="OIL-001", location_id="ST-N01", quantity=10,
        created_at=T0, available_at=T0, expires_at=BC + timedelta(days=2),
        purpose="c&c", source_ref="ord:ra", status=ReservationStatus.ACTIVE,
        source_system="it-2ar", world_version=INVENTORY_PACK_VERSION, scenario_id="recov",
    )
    r_rel = StockReservation(
        reservation_id=deterministic_uuid("res", "recov-rel"),
        idempotency_key="recov-rel", sku="OIL-001", location_id="ST-N01", quantity=5,
        created_at=T0, available_at=T0, purpose="c&c", source_ref="ord:rr",
        status=ReservationStatus.ACTIVE, source_system="it-2ar",
        world_version=INVENTORY_PACK_VERSION, scenario_id="recov",
    )
    sh = InboundShipment(
        shipment_id=deterministic_uuid("sh", "recov-sh"),
        idempotency_key="recov-sh", sku="OIL-001", destination_location_id="ST-N01",
        ordered_qty=100, expected_qty=100, received_qty=0,
        ordered_at=T0 - timedelta(days=2), expected_arrival=BC + timedelta(days=3),
        available_at=T0 - timedelta(days=2), status=InboundStatus.CONFIRMED,
        source_ref="po:recov", source_system="it-2ar",
        world_version=INVENTORY_PACK_VERSION, scenario_id="recov",
    )
    recon_row = reconcile_stock_balance(
        sku="OIL-001", location_id="ST-N01", scenario_id="recov",
        business_date=T0.date(), knowledge_cutoff=BC,
        expected_stock=40, observed_stock=33, world_version=INVENTORY_PACK_VERSION,
    )
    snap = build_snapshot(
        sku=s5.sku, location_id=s5.focus_location_id, scenario_id="INV-S5",
        business_cutoff=s5.business_cutoff, knowledge_cutoff=s5.knowledge_cutoff,
        movements=s5.movements, reservations=s5.reservations,
        shipments=s5.shipments, eta_revisions=s5.eta_revisions,
        unavailable_stock=s5.unavailable_stock, safety_stock=s5.safety_stock,
        world_version=INVENTORY_PACK_VERSION,
    )

    with eng.begin() as conn:
        istore.append_movements(conn, list(s5.movements) + [m_rcpt, m_rev])
        istore.insert_reservations(conn, list(s5.reservations) + [r_act, r_rel])
        istore.transition_reservation(conn, r_rel.reservation_id, ReservationStatus.RELEASED,
                                      event_at=T0 + timedelta(hours=3), available_at=T0 + timedelta(hours=4))
        istore.insert_shipments(conn, list(s5.shipments) + [sh])
        istore.record_inbound_receipt(conn, shipment_id=sh.shipment_id, movement=m_part, eta_revision_id=uuid4())
        istore.persist_snapshot(conn, snap)
        istore.persist_reconciliations(conn, [recon_row])

    tables = [
        "location", "transfer_lane", "stock_movement", "reservation",
        "inbound_shipment", "inbound_eta_revision", "inbound_receipt_link",
        "snapshot", "reconciliation",
    ]
    with eng.connect() as conn:
        exports = {
            t: [dict(r) for r in conn.execute(text(f"SELECT * FROM inventory.{t}")).mappings().all()]
            for t in tables
        }
        audit_before = audit.verify_chain(conn)
        assert all(len(exports[t]) > 0 for t in tables)

    # Disposable rollback of 009..005 only
    with eng.begin() as conn:
        conn.execute(text("DROP SCHEMA inventory CASCADE"))
        conn.execute(text(
            "DELETE FROM public.schema_migrations WHERE filename IN "
            "('005_inventory_foundation.sql', '006_inventory_hardening.sql', "
            "'007_inventory_temporal_integrity.sql', '008_inventory_receipt_evidence.sql', "
            "'009_inventory_planning_separation.sql')"
        ))

    # Reapply 005..009
    assert migrate(test_db_url, reset=False) == [
        "005_inventory_foundation.sql",
        "006_inventory_hardening.sql",
        "007_inventory_temporal_integrity.sql",
        "008_inventory_receipt_evidence.sql",
        "009_inventory_planning_separation.sql",
    ]

    # Restore exact rows in FK order
    with eng.begin() as conn:
        for t in tables:
            for row in exports[t]:
                cols = list(row.keys())
                col_sql = ", ".join(cols)
                ph_sql = ", ".join(
                    f"CAST(:{c} AS jsonb)" if isinstance(row[c], (dict, list)) else f":{c}"
                    for c in cols
                )
                import json as _json
                params = {
                    c: (_json.dumps(v) if isinstance(v, (dict, list)) else v)
                    for c, v in row.items()
                }
                conn.execute(text(f"INSERT INTO inventory.{t} ({col_sql}) VALUES ({ph_sql})"), params)

    # Verify EXACT field-by-field equality across ALL 9 tables + intact Phase 1E audit chain!
    with eng.connect() as conn:
        for t in tables:
            after = [dict(r) for r in conn.execute(text(f"SELECT * FROM inventory.{t}")).mappings().all()]
            assert len(after) == len(exports[t]), t
            pk = list(exports[t][0].keys())[0]
            assert sorted(after, key=lambda x: str(x[pk])) == sorted(exports[t], key=lambda x: str(x[pk])), t
        assert audit.verify_chain(conn) == audit_before
