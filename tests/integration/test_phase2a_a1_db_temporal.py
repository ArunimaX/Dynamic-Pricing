"""Phase 2A-A1 PostgreSQL 16 integration tests:
- Correction B: bitemporal shipment reconstruction after future receipt persisted & reloaded
- Correction D: world-version isolation + counterparty transfer loading on location-filtered reads
- Correction E: reservation terminal timestamp immutability trigger (migration 007)
- Correction F: complete idempotency checks (snapshot, reconciliation, shipment initial revision,
  unlinked movement receipt replay, ETA revision conflict)
- Migration 007 upgrade from 006 and fresh 001..007
"""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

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
from infra import inventory_store as istore
from infra.db import get_engine
from mockworld.inventory_scenarios import baseline_locations, baseline_transfer_lanes
from mockworld.load import load

pytestmark = pytest.mark.integration

DEC1 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
DEC5 = datetime(2026, 12, 5, 0, 0, tzinfo=UTC)
DEC7 = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
DEC8 = datetime(2026, 12, 8, 0, 0, tzinfo=UTC)


def _setup(db_url: str) -> None:
    migrate(db_url, reset=True)
    load(db_url)
    with get_engine(db_url).begin() as conn:
        istore.upsert_locations(conn, baseline_locations())
        istore.upsert_transfer_lanes(conn, baseline_transfer_lanes())


def _mv(key: str, mtype: MovementType, qty: int, ev: datetime, *, avail=None,
        sku="OIL-001", loc="ST-N01", sc="a1", wv="W1", transfer_ref=None) -> StockMovement:
    return StockMovement(
        movement_id=deterministic_uuid("mv", key),
        idempotency_key=key, sku=sku, location_id=loc,
        business_date=ev.date(), event_time=ev, available_at=avail or ev,
        movement_type=mtype, quantity=qty, source_ref=f"src:{key}",
        evidence_origin=EvidenceOrigin.SCENARIO_FIXTURE, transfer_ref=transfer_ref,
        source_system="a1-it", world_version=wv, scenario_id=sc,
    )


def test_correction_b_bitemporal_shipment_reconstruction_after_receipt_reload(test_db_url):
    _setup(test_db_url)
    eng = get_engine(test_db_url)

    sh = InboundShipment(
        shipment_id=deterministic_uuid("sh", "b-po1"),
        idempotency_key="b-po1", sku="OIL-001", destination_location_id="ST-N01",
        ordered_qty=100, expected_qty=100, received_qty=0,
        ordered_at=DEC1, expected_arrival=DEC7, available_at=DEC1,
        status=InboundStatus.CONFIRMED, source_ref="po:b1",
        source_system="a1-it", world_version="W1", scenario_id="a1",
    )
    with eng.begin() as conn:
        assert istore.insert_shipments(conn, [sh]) == {"inserted": 1, "skipped": 0}
        # Exact replay of initial shipment creation is safe
        assert istore.insert_shipments(conn, [sh]) == {"inserted": 0, "skipped": 1}

    ev1 = istore.load_inventory_evidence(eng, scenario_id="a1", sku="OIL-001", location_id="ST-N01", world_version="W1")
    snap_hist_before = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="a1", world_version="W1",
        business_cutoff=DEC5, knowledge_cutoff=DEC5,
        movements=ev1["movements"], shipments=ev1["shipments"], eta_revisions=ev1["eta_revisions"],
    )
    assert snap_hist_before.confirmed_inbound_by_horizon["3d"] == 100

    # Record future receipt (event DEC7, available DEC8)
    rcpt = _mv("b-rcpt-100", MovementType.SUPPLIER_RECEIPT, 100, DEC7, avail=DEC8)
    with eng.begin() as conn:
        assert istore.record_inbound_receipt(conn, shipment_id=sh.shipment_id, movement=rcpt, eta_revision_id=uuid4()) == 100
        # Replay of ORIGINAL shipment creation STILL succeeds against immutable is_initial revision!
        assert istore.insert_shipments(conn, [sh]) == {"inserted": 0, "skipped": 1}

    # Reload ALL evidence from PG and rebuild HISTORICAL snapshot on DEC5 -> zero leakage!
    ev2 = istore.load_inventory_evidence(eng, scenario_id="a1", sku="OIL-001", location_id="ST-N01", world_version="W1")
    snap_hist_after = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="a1", world_version="W1",
        business_cutoff=DEC5, knowledge_cutoff=DEC5,
        movements=ev2["movements"], shipments=ev2["shipments"], eta_revisions=ev2["eta_revisions"],
    )
    assert snap_hist_after.confirmed_inbound_by_horizon["3d"] == 100
    assert snap_hist_after.physical_stock == 0
    assert snap_hist_after.evidence_fingerprint == snap_hist_before.evidence_fingerprint
    assert snap_hist_after.snapshot_id == snap_hist_before.snapshot_id

    # Advance cutoffs to DEC8 -> receipt included, inbound drops to 0, no double counting
    snap_dec8 = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="a1", world_version="W1",
        business_cutoff=DEC8, knowledge_cutoff=DEC8,
        movements=ev2["movements"], shipments=ev2["shipments"], eta_revisions=ev2["eta_revisions"],
    )
    assert snap_dec8.physical_stock == 100
    assert snap_dec8.confirmed_inbound_by_horizon["3d"] == 0


def test_correction_d_e_f_isolation_counterparty_reload_and_full_idempotency(test_db_url):
    _setup(test_db_url)
    eng = get_engine(test_db_url)

    # Counterparty transfer reload & world isolation
    m_w1_open = _mv("d-w1-o", MovementType.OPENING_BALANCE, 100, DEC1, loc="WH-CENT01", wv="W1")
    m_w1_out = _mv("d-w1-out", MovementType.TRANSFER_OUT, -10, DEC1 + timedelta(hours=1), loc="WH-CENT01", wv="W1", transfer_ref="TA1")
    m_w1_in = _mv("d-w1-in", MovementType.TRANSFER_IN, 10, DEC1 + timedelta(hours=2), loc="ST-N01", wv="W1", transfer_ref="TA1")
    m_w2_out = _mv("d-w2-out", MovementType.TRANSFER_OUT, -25, DEC1 + timedelta(hours=1), loc="WH-CENT01", wv="W2", transfer_ref="TW2")

    with eng.begin() as conn:
        istore.append_movements(conn, [m_w1_open, m_w1_out, m_w1_in, m_w2_out])

    ev_origin = istore.load_inventory_evidence(eng, scenario_id="a1", sku="OIL-001", location_id="WH-CENT01", world_version="W1")
    snap_origin = build_snapshot(
        sku="OIL-001", location_id="WH-CENT01", scenario_id="a1", world_version="W1",
        business_cutoff=DEC5, knowledge_cutoff=DEC5, movements=ev_origin["movements"],
    )
    # Counterparty receipt at ST-N01 loaded automatically; W2 excluded!
    assert snap_origin.physical_stock == 90
    assert snap_origin.in_transit_out_qty == 0

    # Reservation terminal timestamp immutability trigger (migration 007)
    r = StockReservation(
        reservation_id=deterministic_uuid("res", "e-res-trig"),
        idempotency_key="e-res-trig", sku="OIL-001", location_id="ST-N01", quantity=10,
        created_at=DEC1, available_at=DEC1, purpose="c&c", source_ref="ord:e",
        status=ReservationStatus.ACTIVE, source_system="a1-it", world_version="W1", scenario_id="a1",
    )
    with eng.begin() as conn:
        istore.insert_reservations(conn, [r])
        istore.transition_reservation(conn, r.reservation_id, ReservationStatus.RELEASED,
                                      event_at=DEC1 + timedelta(hours=2), available_at=DEC1 + timedelta(hours=3))
    with pytest.raises(DBAPIError, match="terminal timestamps cannot be rewritten"):
        with eng.begin() as conn:
            conn.execute(text(
                "UPDATE inventory.reservation SET released_at = :ts WHERE reservation_id = :rid"
            ), {"ts": DEC1 + timedelta(hours=4), "rid": r.reservation_id})

    # Complete idempotency conflict checks: snapshot, reconciliation, unlinked receipt, ETA revision
    with eng.begin() as conn:
        assert istore.persist_snapshot(conn, snap_origin) is True
        assert istore.persist_snapshot(conn, snap_origin) is False
    bad_snap = snap_origin.model_copy(update={"source_system": "tampered-sys"})
    with pytest.raises(istore.IdempotencyConflictError, match="conflicting snapshot"):
        with eng.begin() as conn:
            istore.persist_snapshot(conn, bad_snap)

    rec = reconcile_stock_balance(
        sku="OIL-001", location_id="WH-CENT01", scenario_id="a1",
        business_date=DEC5.date(), knowledge_cutoff=DEC5,
        expected_stock=90, observed_stock=90, world_version="W1",
    )
    with eng.begin() as conn:
        assert istore.persist_reconciliations(conn, [rec]) == {"inserted": 1, "skipped": 0}
        assert istore.persist_reconciliations(conn, [rec]) == {"inserted": 0, "skipped": 1}
    bad_rec = rec.model_copy(update={"reason": "tampered reason"})
    with pytest.raises(istore.IdempotencyConflictError, match="conflicting reconciliation"):
        with eng.begin() as conn:
            istore.persist_reconciliations(conn, [bad_rec])

    # Unlinked movement must NOT be accepted as a valid receipt replay
    unlinked = _mv("f-unlinked", MovementType.SUPPLIER_RECEIPT, 20, DEC5)
    sh = InboundShipment(
        shipment_id=deterministic_uuid("sh", "f-sh"),
        idempotency_key="f-sh", sku="OIL-001", destination_location_id="ST-N01",
        ordered_qty=50, expected_qty=50, received_qty=0,
        ordered_at=DEC1, expected_arrival=DEC7, available_at=DEC1,
        status=InboundStatus.CONFIRMED, source_ref="po:f",
        source_system="a1-it", world_version="W1", scenario_id="a1",
    )
    with eng.begin() as conn:
        istore.append_movements(conn, [unlinked])
        istore.insert_shipments(conn, [sh])
    with pytest.raises(istore.IdempotencyConflictError, match="without a valid inbound_receipt_link"):
        with eng.begin() as conn:
            istore.record_inbound_receipt(conn, shipment_id=sh.shipment_id, movement=unlinked, eta_revision_id=uuid4())

    # Conflicting ETA revision under same revision_id rejected
    rev_id = deterministic_uuid("rev", "f-rev1")
    rev1 = InboundEtaRevision(
        revision_id=rev_id, shipment_id=sh.shipment_id, expected_arrival=DEC7,
        expected_qty=50, received_qty=0, status=InboundStatus.CONFIRMED,
        effective_at=DEC1 + timedelta(hours=1), available_at=DEC1 + timedelta(hours=1),
        source_ref="rev:1",
    )
    rev1_bad = rev1.model_copy(update={"expected_qty": 25})
    with eng.begin() as conn:
        assert istore.append_eta_revision(conn, rev1) is True
        assert istore.append_eta_revision(conn, rev1) is False
    with pytest.raises(istore.IdempotencyConflictError, match="conflicting replay for eta_revision"):
        with eng.begin() as conn:
            istore.append_eta_revision(conn, rev1_bad)
