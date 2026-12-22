"""PostgreSQL integration tests for Phase 2A inventory foundation, migration 005,
loader safety, immutability triggers, concurrency, partial receipts, and recovery."""
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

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
from engines.inventory import build_snapshot, deterministic_uuid
from infra import audit, inventory_store as istore
from infra.db import get_engine
from mockworld.generate import generate
from mockworld.inventory_scenarios import (
    INVENTORY_PACK_VERSION,
    baseline_locations,
    baseline_transfer_lanes,
    build_baseline_reconstruction,
    build_scenario_packs,
)
from mockworld.load import EvidencePreservationError, WorldVersionConflict, load

pytestmark = pytest.mark.integration

T0 = datetime(2026, 11, 29, 0, 0, 0, tzinfo=UTC)
BC = datetime(2026, 11, 29, 23, 59, 0, tzinfo=UTC)


def _setup_inv_baseline(db_url: str) -> None:
    eng = get_engine(db_url)
    with eng.begin() as conn:
        istore.upsert_locations(conn, baseline_locations())
        istore.upsert_transfer_lanes(conn, baseline_transfer_lanes())


def _mk_mv(key: str, mtype: MovementType, qty: int, *, sku="OIL-001", loc="ST-N01",
           sc="it-test", ev=T0, avail=None, transfer_ref=None, rev_id=None) -> StockMovement:
    return StockMovement(
        movement_id=deterministic_uuid("mv", key),
        idempotency_key=key,
        sku=sku,
        location_id=loc,
        business_date=ev.date(),
        event_time=ev,
        available_at=avail or ev,
        movement_type=mtype,
        quantity=qty,
        source_ref=f"it:{key}",
        evidence_origin=EvidenceOrigin.SCENARIO_FIXTURE,
        transfer_ref=transfer_ref,
        reverses_movement_id=rev_id,
        source_system="it-suite",
        world_version=INVENTORY_PACK_VERSION,
        scenario_id=sc,
    )


def test_migration_upgrade_from_004_preserves_phase1e_evidence_and_is_idempotent(test_db_url):
    """Test upgrade from populated 001..004 DB to 005 preserves recs/approvals/conflicts/audit."""
    eng = get_engine(test_db_url)
    # Reset cleanly and apply ONLY 001..004 first
    migrate(test_db_url, reset=True)
    with eng.begin() as conn:
        conn.execute(text("DROP SCHEMA IF EXISTS inventory CASCADE"))
        conn.execute(text(
            "DELETE FROM public.schema_migrations WHERE filename IN "
            "('005_inventory_foundation.sql', '006_inventory_hardening.sql', "
            "'007_inventory_temporal_integrity.sql', '008_inventory_receipt_evidence.sql', "
            "'009_inventory_planning_separation.sql')"
        ))

    load(test_db_url)
    out = graph.run(datetime(2026, 11, 29, tzinfo=UTC).date(), db_url=test_db_url, llm=None)
    assert len(out["emitted"]) == 10
    with eng.connect() as conn:
        rec_id = conn.execute(text(
            "SELECT id FROM recs.recommendation WHERE scope->>'sku' = 'OIL-001' LIMIT 1"
        )).scalar()
        det = repo.get_recommendation(eng, rec_id) if False else None
    det = repo.get_recommendation(eng, rec_id)
    ap = repo.decide(
        eng, rec_id, "APPROVED", "simulated:demo.pricing.manager",
        "Pre-005 approval preserved across migration.",
        det["shown_checksum"],
        acknowledge_unvalidated_assumptions=True,
    )
    assert ap["status"] == "APPROVED"

    # Now upgrade 004 -> 005..009
    applied = migrate(test_db_url, reset=False)
    assert applied == [
        "005_inventory_foundation.sql",
        "006_inventory_hardening.sql",
        "007_inventory_temporal_integrity.sql",
        "008_inventory_receipt_evidence.sql",
        "009_inventory_planning_separation.sql",
    ]
    # Repeated migration is a no-op
    assert migrate(test_db_url, reset=False) == []

    with eng.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM recs.recommendation")).scalar() == 10
        assert conn.execute(text("SELECT count(*) FROM decisions.approval")).scalar() == 1
        assert conn.execute(text("SELECT status FROM recs.recommendation WHERE id = :id"), {"id": rec_id}).scalar() == "APPROVED"
        assert audit.verify_chain(conn)["valid"] is True


def test_ledger_idempotency_immutability_reversals_and_fk_enforcement(test_db_url):
    migrate(test_db_url, reset=True)
    load(test_db_url)
    _setup_inv_baseline(test_db_url)
    eng = get_engine(test_db_url)

    m_open = _mk_mv("fk-open", MovementType.OPENING_BALANCE, 50)
    m_sale = _mk_mv("fk-sale", MovementType.SALE, -10, ev=T0 + timedelta(hours=1))
    m_rev = _mk_mv("fk-rev", MovementType.REVERSAL, 10, ev=T0 + timedelta(hours=2), rev_id=m_sale.movement_id)

    with eng.begin() as conn:
        assert istore.append_movements(conn, [m_open, m_sale]) == {"inserted": 2, "skipped": 0}
        # Exact replay skips cleanly
        assert istore.append_movements(conn, [m_open, m_sale]) == {"inserted": 0, "skipped": 2}
        # Valid reversal succeeds
        assert istore.append_movements(conn, [m_rev]) == {"inserted": 1, "skipped": 0}

    # Duplicate reversal rejected by DB UNIQUE(reverses_movement_id)
    m_rev_dup = _mk_mv("fk-rev-dup", MovementType.REVERSAL, 10, ev=T0 + timedelta(hours=3), rev_id=m_sale.movement_id)
    with pytest.raises(IntegrityError):
        with eng.begin() as conn:
            istore.append_movements(conn, [m_rev_dup])

    # UPDATE, DELETE, TRUNCATE all blocked by DB immutability triggers
    with pytest.raises(DBAPIError, match="append-only"):
        with eng.begin() as conn:
            conn.execute(text("UPDATE inventory.stock_movement SET quantity = 999 WHERE idempotency_key = 'fk-open'"))
    with pytest.raises(DBAPIError, match="append-only"):
        with eng.begin() as conn:
            conn.execute(text("DELETE FROM inventory.stock_movement WHERE idempotency_key = 'fk-open'"))
    # Plain TRUNCATE blocked by FK constraint; TRUNCATE CASCADE blocked by append-only trigger
    with pytest.raises(DBAPIError, match="foreign key|append-only"):
        with eng.begin() as conn:
            conn.execute(text("TRUNCATE inventory.stock_movement"))
    with pytest.raises(DBAPIError, match="append-only"):
        with eng.begin() as conn:
            conn.execute(text("TRUNCATE inventory.stock_movement CASCADE"))

    # Invalid FK references rejected
    m_bad_sku = _mk_mv("bad-sku", MovementType.OPENING_BALANCE, 5, sku="NO-SUCH-SKU")
    with pytest.raises(IntegrityError):
        with eng.begin() as conn:
            istore.append_movements(conn, [m_bad_sku])

    # Transaction rollback leaves no partial movement written
    with pytest.raises(RuntimeError, match="inject-rollback"):
        with eng.begin() as conn:
            istore.append_movements(conn, [_mk_mv("rb-1", MovementType.RETURN, 5)])
            raise RuntimeError("inject-rollback")
    with eng.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM inventory.stock_movement WHERE idempotency_key = 'rb-1'")).scalar() == 0


def test_reservation_lifecycle_and_partial_inbound_receipt_linking(test_db_url):
    migrate(test_db_url, reset=True)
    load(test_db_url)
    _setup_inv_baseline(test_db_url)
    eng = get_engine(test_db_url)

    res = StockReservation(
        reservation_id=deterministic_uuid("res", "it-r1"),
        idempotency_key="it-r1",
        sku="OIL-001", location_id="ST-N01", quantity=15,
        created_at=T0, available_at=T0, expires_at=BC + timedelta(days=1),
        purpose="click_and_collect", source_ref="ord:1",
        status=ReservationStatus.ACTIVE,
        source_system="it-suite", world_version=INVENTORY_PACK_VERSION, scenario_id="it-res",
    )
    sh = InboundShipment(
        shipment_id=deterministic_uuid("sh", "it-po1"),
        idempotency_key="it-po1",
        sku="OIL-001", destination_location_id="ST-N01",
        ordered_qty=100, expected_qty=100, received_qty=0,
        ordered_at=T0 - timedelta(days=2), expected_arrival=BC + timedelta(days=2),
        available_at=T0 - timedelta(days=2),
        status=InboundStatus.CONFIRMED, source_ref="po:it-1",
        source_system="it-suite", world_version=INVENTORY_PACK_VERSION, scenario_id="it-res",
    )
    with eng.begin() as conn:
        istore.insert_reservations(conn, [res])
        istore.transition_reservation(conn, res.reservation_id, ReservationStatus.RELEASED,
                                      event_at=T0 + timedelta(hours=3), available_at=T0 + timedelta(hours=4))
        istore.insert_shipments(conn, [sh])
        # Partial receipt 1: 40 of 100
        mv1 = _mk_mv("po1-rcpt-1", MovementType.SUPPLIER_RECEIPT, 40, sc="it-res", ev=T0 + timedelta(hours=5))
        rev1_id = deterministic_uuid("rev", "po1-rcpt-1")
        assert istore.record_inbound_receipt(conn, shipment_id=sh.shipment_id, movement=mv1, eta_revision_id=rev1_id) == 40
        # Replay exact same receipt (same movement + same eta_revision_id) -> no double counting!
        assert istore.record_inbound_receipt(conn, shipment_id=sh.shipment_id, movement=mv1, eta_revision_id=rev1_id) == 40
        # Partial receipt 2: remaining 60 -> RECEIVED
        mv2 = _mk_mv("po1-rcpt-2", MovementType.SUPPLIER_RECEIPT, 60, sc="it-res", ev=T0 + timedelta(hours=8))
        assert istore.record_inbound_receipt(conn, shipment_id=sh.shipment_id, movement=mv2, eta_revision_id=uuid4()) == 100

    # Invalid terminal reservation transition rejected
    with pytest.raises(DBAPIError, match="invalid reservation transition"):
        with eng.begin() as conn:
            istore.transition_reservation(conn, res.reservation_id, ReservationStatus.CONSUMED,
                                          event_at=T0 + timedelta(hours=6))

    # Over-receipt beyond ordered_qty rejected by DB trigger
    mv_over = _mk_mv("po1-rcpt-over", MovementType.SUPPLIER_RECEIPT, 10, sc="it-res", ev=T0 + timedelta(hours=9))
    with pytest.raises(DBAPIError, match="exceed ordered_qty"):
        with eng.begin() as conn:
            istore.append_movements(conn, [mv_over])
            conn.execute(text(
                "INSERT INTO inventory.inbound_receipt_link (shipment_id, movement_id, received_qty) "
                "VALUES (:sid, :mid, 10)"
            ), {"sid": sh.shipment_id, "mid": mv_over.movement_id})

    with eng.connect() as conn:
        st = conn.execute(text("SELECT status, received_qty FROM inventory.inbound_shipment WHERE shipment_id = :id"),
                          {"id": sh.shipment_id}).mappings().one()
        assert st["status"] == "RECEIVED" and st["received_qty"] == 100


def test_snapshot_immutability_reproducibility_scenario_isolation_and_loader_safety(test_db_url):
    migrate(test_db_url, reset=True)
    load(test_db_url)
    _setup_inv_baseline(test_db_url)
    eng = get_engine(test_db_url)

    # Persist INV-S5 and baseline reconstruction
    packs = build_scenario_packs()
    s5 = packs["INV-S5"]
    world = generate()
    recon = build_baseline_reconstruction(world)

    with eng.begin() as conn:
        istore.append_movements(conn, s5.movements)
        istore.insert_reservations(conn, s5.reservations)
        istore.insert_shipments(conn, s5.shipments)
        istore.append_movements(conn, recon.movements)
        istore.persist_reconciliations(conn, recon.reconciliations)

    ev = istore.load_inventory_evidence(eng, scenario_id="INV-S5", sku=s5.sku, location_id=s5.focus_location_id)
    snap = build_snapshot(
        sku=s5.sku, location_id=s5.focus_location_id, scenario_id="INV-S5",
        business_cutoff=s5.business_cutoff, knowledge_cutoff=s5.knowledge_cutoff,
        movements=ev["movements"], reservations=ev["reservations"],
        shipments=ev["shipments"], eta_revisions=ev["eta_revisions"],
        unavailable_stock=s5.unavailable_stock, safety_stock=s5.safety_stock,
        world_version=INVENTORY_PACK_VERSION,
    )
    assert snap.physical_stock == 120
    assert snap.reserved_stock == 20
    assert snap.raw_atp == 100
    assert snap.usable_atp == 100
    assert snap.commercially_available == 90
    assert snap.confirmed_inbound_by_horizon["7d"] == 0

    with eng.begin() as conn:
        assert istore.persist_snapshot(conn, snap) is True
        # Exact replay idempotent
        assert istore.persist_snapshot(conn, snap) is False

    # Snapshot immutability enforced
    with pytest.raises(DBAPIError, match="immutable"):
        with eng.begin() as conn:
            conn.execute(text("UPDATE inventory.snapshot SET physical_stock = 999 WHERE snapshot_id = :id"),
                         {"id": snap.snapshot_id})

    # Scenario isolation: INV-S5 movements do not leak into baseline
    base_ev = istore.load_inventory_evidence(eng, scenario_id="baseline", sku=s5.sku, location_id=s5.focus_location_id)
    assert all(m.scenario_id == "baseline" for m in base_ev["movements"])

    # Loader safety: ordinary load() preserves ALL immutable inventory rows and rejects reset!
    with eng.connect() as conn:
        mv_before = conn.execute(text("SELECT count(*) FROM inventory.stock_movement")).scalar()
        rec_before = conn.execute(text("SELECT count(*) FROM inventory.reconciliation")).scalar()
        snap_before = conn.execute(text("SELECT count(*) FROM inventory.snapshot")).scalar()

    load(test_db_url)  # safe auto replay
    load(test_db_url, mode="replay")
    with pytest.raises(EvidencePreservationError):
        load(test_db_url, mode="reset")
    with pytest.raises(EvidencePreservationError):
        load(test_db_url, mode="reset", allow_destructive_reset=True)

    with eng.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM inventory.stock_movement")).scalar() == mv_before
        assert conn.execute(text("SELECT count(*) FROM inventory.reconciliation")).scalar() == rec_before
        assert conn.execute(text("SELECT count(*) FROM inventory.snapshot")).scalar() == snap_before

    # Verify changed world_version raises WorldVersionConflict instead of overwriting history
    with eng.begin() as conn:
        conn.execute(text("UPDATE core.product SET world_version = 'w-old-fake' WHERE sku = 'OIL-001'"))
    with pytest.raises(WorldVersionConflict):
        load(test_db_url)

    # Restore product row world_version
    with eng.begin() as conn:
        conn.execute(text("UPDATE core.product SET world_version = :wv WHERE sku = 'OIL-001'"),
                     {"wv": str(world["core.product"]["world_version"].iloc[0])})


def test_concurrent_movement_insertion_is_idempotent(test_db_url):
    migrate(test_db_url, reset=True)
    load(test_db_url)
    _setup_inv_baseline(test_db_url)
    eng = get_engine(test_db_url)

    shared_mv = _mk_mv("conc-open-1", MovementType.OPENING_BALANCE, 75, sc="conc")
    barrier = threading.Barrier(2)
    results: list[dict[str, int]] = []
    errors: list[Exception] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=5)
            with eng.begin() as conn:
                results.append(istore.append_movements(conn, [shared_mv]))
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start(); t2.start()
    t1.join(timeout=10); t2.join(timeout=10)

    assert not errors
    assert sum(r["inserted"] for r in results) == 1
    assert sum(r["skipped"] for r in results) == 1
    with eng.connect() as conn:
        assert conn.execute(text(
            "SELECT count(*) FROM inventory.stock_movement WHERE idempotency_key = 'conc-open-1'"
        )).scalar() == 1


def test_inventory_schema_recovery_export_and_restore(test_db_url):
    """Export Phase 2A inventory records, drop schema on disposable DB, reapply 005, restore & compare."""
    migrate(test_db_url, reset=True)
    load(test_db_url)
    _setup_inv_baseline(test_db_url)
    eng = get_engine(test_db_url)

    s5 = build_scenario_packs()["INV-S5"]
    snap = build_snapshot(
        sku=s5.sku, location_id=s5.focus_location_id, scenario_id="INV-S5",
        business_cutoff=s5.business_cutoff, knowledge_cutoff=s5.knowledge_cutoff,
        movements=s5.movements, reservations=s5.reservations,
        shipments=s5.shipments, eta_revisions=s5.eta_revisions,
        unavailable_stock=s5.unavailable_stock, safety_stock=s5.safety_stock,
        world_version=INVENTORY_PACK_VERSION,
    )
    with eng.begin() as conn:
        istore.append_movements(conn, s5.movements)
        istore.persist_snapshot(conn, snap)

    # Export field-by-field before disposable recovery
    with eng.connect() as conn:
        mv_export = conn.execute(text(
            "SELECT movement_id, idempotency_key, sku, location_id, quantity, evidence_origin "
            "FROM inventory.stock_movement ORDER BY idempotency_key"
        )).mappings().all()
        snap_export = conn.execute(text(
            "SELECT snapshot_id, sku, location_id, physical_stock, reserved_stock, raw_atp, "
            "commercially_available, evidence_fingerprint FROM inventory.snapshot ORDER BY snapshot_id"
        )).mappings().one()

    # Disposable rollback of 005..007 only (core/facts/recs/decisions/audit untouched)
    with eng.begin() as conn:
        conn.execute(text("DROP SCHEMA inventory CASCADE"))
        conn.execute(text(
            "DELETE FROM public.schema_migrations WHERE filename IN "
            "('005_inventory_foundation.sql', '006_inventory_hardening.sql', "
            "'007_inventory_temporal_integrity.sql', '008_inventory_receipt_evidence.sql', "
            "'009_inventory_planning_separation.sql')"
        ))

    # Reapply 005..009 and restore
    assert migrate(test_db_url, reset=False) == [
        "005_inventory_foundation.sql",
        "006_inventory_hardening.sql",
        "007_inventory_temporal_integrity.sql",
        "008_inventory_receipt_evidence.sql",
        "009_inventory_planning_separation.sql",
    ]
    _setup_inv_baseline(test_db_url)
    with eng.begin() as conn:
        istore.append_movements(conn, s5.movements)
        istore.persist_snapshot(conn, snap)

    with eng.connect() as conn:
        mv_after = conn.execute(text(
            "SELECT movement_id, idempotency_key, sku, location_id, quantity, evidence_origin "
            "FROM inventory.stock_movement ORDER BY idempotency_key"
        )).mappings().all()
        snap_after = conn.execute(text(
            "SELECT snapshot_id, sku, location_id, physical_stock, reserved_stock, raw_atp, "
            "commercially_available, evidence_fingerprint FROM inventory.snapshot ORDER BY snapshot_id"
        )).mappings().one()

    assert [dict(r) for r in mv_after] == [dict(r) for r in mv_export]
    assert dict(snap_after) == dict(snap_export)
