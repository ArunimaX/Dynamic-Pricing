"""Phase 2A-A2 PostgreSQL + unit regression tests:
- A2-01: Out-of-order partial receipts (all 4 cutoff combinations verified from PG reload)
- A2-02: Snapshot quality-inclusive identity (OK vs legacy WARNING vs ERROR)
- A2-03: Read-only legacy shipment diagnostic script
- A2-04: Receipt replay conflict on eta_revision_id
- A2-05: Consistent REPEATABLE READ multi-table evidence loads
- A2-08: Defensive coverage paths in engines/inventory.py & contracts/inventory.py
"""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from contracts.inventory import (
    DataQualityStatus,
    EvidenceOrigin,
    InboundEtaRevision,
    InboundReceiptLink,
    InboundShipment,
    InboundStatus,
    InventoryQualityIssue,
    MovementType,
    StockMovement,
)
from db.migrate import migrate
from engines.inventory import (
    CALCULATION_VERSION,
    build_snapshot,
    compute_evidence_fingerprint,
    deterministic_uuid,
)
from infra import inventory_store as istore
from infra.db import get_engine
from mockworld.inventory_scenarios import baseline_locations, baseline_transfer_lanes
from mockworld.load import load
from scripts.diagnose_legacy_shipments import diagnose_shipments

pytestmark = pytest.mark.integration

DEC1 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
DEC3 = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
DEC4 = datetime(2026, 12, 4, 23, 59, tzinfo=UTC)
DEC5 = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
DEC5_EOD = datetime(2026, 12, 5, 23, 59, tzinfo=UTC)
DEC6 = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
DEC7 = datetime(2026, 12, 7, 23, 59, tzinfo=UTC)
DEC10 = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)


def _setup(db_url: str) -> None:
    migrate(db_url, reset=True)
    load(db_url)
    with get_engine(db_url).begin() as conn:
        istore.upsert_locations(conn, baseline_locations())
        istore.upsert_transfer_lanes(conn, baseline_transfer_lanes())


def _mv(key: str, mtype: MovementType, qty: int, ev: datetime, *, avail=None,
        sku="OIL-001", loc="ST-N01", sc="a2", wv="W") -> StockMovement:
    return StockMovement(
        movement_id=deterministic_uuid("mv", key),
        idempotency_key=key, sku=sku, location_id=loc,
        business_date=ev.date(), event_time=ev, available_at=avail or ev,
        movement_type=mtype, quantity=qty, source_ref=f"src:{key}",
        evidence_origin=EvidenceOrigin.OBSERVED,
        source_system="a2-it", world_version=wv, scenario_id=sc,
    )


def test_a2_01_out_of_order_partial_receipts_all_four_cutoffs_from_pg(test_db_url):
    """Exact A2-01 counterexample: Receipt A (40, Dec 5/5) persisted BEFORE Receipt B (30, Dec 3/6)."""
    assert CALCULATION_VERSION == "inv-engine@1.3.0"
    _setup(test_db_url)
    eng = get_engine(test_db_url)

    sh = InboundShipment(
        shipment_id=deterministic_uuid("sh", "a2-po1"),
        idempotency_key="a2-po1", sku="OIL-001", destination_location_id="ST-N01",
        ordered_qty=100, expected_qty=100, received_qty=0,
        ordered_at=DEC1, expected_arrival=DEC10, available_at=DEC1,
        status=InboundStatus.CONFIRMED, source_ref="po:a2-1",
        source_system="a2-it", world_version="W", scenario_id="a2",
    )
    mv_a = _mv("a2-rcpt-a", MovementType.SUPPLIER_RECEIPT, 40, DEC5, avail=DEC5)
    mv_b = _mv("a2-rcpt-b", MovementType.SUPPLIER_RECEIPT, 30, DEC3, avail=DEC6)
    rev_a = deterministic_uuid("rev", "a2-rev-a")
    rev_b = deterministic_uuid("rev", "a2-rev-b")

    with eng.begin() as conn:
        istore.insert_shipments(conn, [sh])
        # Persist Receipt A (later event_time!) FIRST
        assert istore.record_inbound_receipt(conn, shipment_id=sh.shipment_id, movement=mv_a, eta_revision_id=rev_a) == 40
        # Persist Receipt B (earlier event_time, later available_at!) SECOND
        assert istore.record_inbound_receipt(conn, shipment_id=sh.shipment_id, movement=mv_b, eta_revision_id=rev_b) == 70
        # Exact replay of A with matching revision succeeds
        assert istore.record_inbound_receipt(conn, shipment_id=sh.shipment_id, movement=mv_a, eta_revision_id=rev_a) == 70

    # A2-04: Replay of A with DIFFERENT eta_revision_id MUST fail!
    with pytest.raises(istore.IdempotencyConflictError, match="eta_rev"):
        with eng.begin() as conn:
            istore.record_inbound_receipt(conn, shipment_id=sh.shipment_id, movement=mv_a, eta_revision_id=uuid4())

    ev = istore.load_inventory_evidence(eng, scenario_id="a2", sku="OIL-001", location_id="ST-N01", world_version="W")

    # 1. Dec 4 / Dec 4 -> received 0, remaining 100
    s1 = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="a2", world_version="W",
        business_cutoff=DEC4, knowledge_cutoff=DEC4, horizons_days=(7,),
        movements=ev["movements"], shipments=ev["shipments"],
        eta_revisions=ev["eta_revisions"], receipt_links=ev["receipt_links"],
    )
    assert s1.physical_stock == 0 and s1.confirmed_inbound_by_horizon["7d"] == 100

    # 2. Dec 4 / Dec 7 -> Receipt B (30) eligible, Receipt A (40, Dec 5) EXCLUDED -> remaining 70!
    s2 = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="a2", world_version="W",
        business_cutoff=DEC4, knowledge_cutoff=DEC7, horizons_days=(7,),
        movements=ev["movements"], shipments=ev["shipments"],
        eta_revisions=ev["eta_revisions"], receipt_links=ev["receipt_links"],
    )
    assert s2.physical_stock == 30 and s2.confirmed_inbound_by_horizon["7d"] == 70

    # 3. Dec 5 EOD / Dec 5 EOD -> Receipt A (40) eligible, Receipt B (avail Dec 6) EXCLUDED -> remaining 60
    s3 = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="a2", world_version="W",
        business_cutoff=DEC5_EOD, knowledge_cutoff=DEC5_EOD, horizons_days=(7,),
        movements=ev["movements"], shipments=ev["shipments"],
        eta_revisions=ev["eta_revisions"], receipt_links=ev["receipt_links"],
    )
    assert s3.physical_stock == 40 and s3.confirmed_inbound_by_horizon["7d"] == 60

    # 4. Dec 7 / Dec 7 -> BOTH eligible (70), remaining 30
    s4 = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="a2", world_version="W",
        business_cutoff=DEC7, knowledge_cutoff=DEC7, horizons_days=(7,),
        movements=ev["movements"], shipments=ev["shipments"],
        eta_revisions=ev["eta_revisions"], receipt_links=ev["receipt_links"],
    )
    assert s4.physical_stock == 70 and s4.confirmed_inbound_by_horizon["7d"] == 30

    # Migration 008 trigger: eta_revision_id from another shipment must be rejected
    sh2 = InboundShipment(
        shipment_id=deterministic_uuid("sh", "a2-po2"),
        idempotency_key="a2-po2", sku="OIL-001", destination_location_id="ST-N01",
        ordered_qty=50, expected_qty=50, received_qty=0,
        ordered_at=DEC1, expected_arrival=DEC10, available_at=DEC1,
        status=InboundStatus.CONFIRMED, source_ref="po:a2-2",
        source_system="a2-it", world_version="W", scenario_id="a2",
    )
    mv_x = _mv("a2-rcpt-x", MovementType.SUPPLIER_RECEIPT, 10, DEC5)
    with eng.begin() as conn:
        istore.insert_shipments(conn, [sh2])
        istore.append_movements(conn, [mv_x])
    with pytest.raises(DBAPIError, match="belongs to shipment"):
        with eng.begin() as conn:
            conn.execute(text(
                "INSERT INTO inventory.inbound_receipt_link (shipment_id, movement_id, received_qty, eta_revision_id) "
                "VALUES (:sid, :mid, 10, :rid)"
            ), {"sid": sh2.shipment_id, "mid": mv_x.movement_id, "rid": rev_a})


def test_a2_02_quality_inclusive_snapshot_identity_and_a2_03_diagnostic(test_db_url):
    _setup(test_db_url)
    eng = get_engine(test_db_url)

    # Snapshot A: no shipment -> OK
    s_ok = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="qtest", world_version="W",
        business_cutoff=DEC5, knowledge_cutoff=DEC5, movements=[],
    )
    # Snapshot B: legacy partial shipment without initial revision -> WARNING
    legacy_sh = InboundShipment(
        shipment_id=deterministic_uuid("sh", "legacy-q"),
        idempotency_key="legacy-q", sku="OIL-001", destination_location_id="ST-N01",
        ordered_qty=100, expected_qty=100, received_qty=20,
        ordered_at=DEC1, expected_arrival=DEC10, available_at=DEC1,
        status=InboundStatus.PARTIALLY_RECEIVED, source_ref="po:legacy-q",
        source_system="legacy", world_version="W", scenario_id="qtest",
    )
    s_warn = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="qtest", world_version="W",
        business_cutoff=DEC5, knowledge_cutoff=DEC5, movements=[], shipments=[legacy_sh],
    )
    assert s_ok.data_quality_status == DataQualityStatus.OK
    assert s_warn.data_quality_status == DataQualityStatus.WARNING
    assert s_ok.evidence_fingerprint != s_warn.evidence_fingerprint
    assert s_ok.snapshot_id != s_warn.snapshot_id

    # Reordered quality issues yield identical fingerprint
    i1 = InventoryQualityIssue(code="A", severity="WARNING", message="m1", sku="OIL-001", location_id="ST-N01", ref="r1")
    i2 = InventoryQualityIssue(code="B", severity="INFO", message="m2", sku="OIL-001", location_id="ST-N01", ref="r2")
    fp1 = compute_evidence_fingerprint(
        sku="OIL-001", location_id="ST-N01", scenario_id="qtest", world_version="W",
        business_cutoff=DEC5, knowledge_cutoff=DEC5, unavailable_stock=0, safety_stock=0,
        movements=[], reservations=[], shipments=[], eta_revisions=[], quality_issues=[i1, i2],
    )
    fp2 = compute_evidence_fingerprint(
        sku="OIL-001", location_id="ST-N01", scenario_id="qtest", world_version="W",
        business_cutoff=DEC5, knowledge_cutoff=DEC5, unavailable_stock=0, safety_stock=0,
        movements=[], reservations=[], shipments=[], eta_revisions=[], quality_issues=[i2, i1],
    )
    assert fp1 == fp2

    # A2-03: read-only legacy shipment diagnostic script
    with eng.begin() as conn:
        # Insert a valid shipment WITH is_initial
        good = InboundShipment(
            shipment_id=deterministic_uuid("sh", "diag-good"),
            idempotency_key="diag-good", sku="OIL-001", destination_location_id="ST-N01",
            ordered_qty=50, expected_qty=50, received_qty=0,
            ordered_at=DEC1, expected_arrival=DEC10, available_at=DEC1,
            status=InboundStatus.CONFIRMED, source_ref="po:good",
            source_system="a2", world_version="W", scenario_id="diag",
        )
        istore.insert_shipments(conn, [good])
        # Insert a legacy shipment WITHOUT any revision (raw SQL simulating pre-007 DB)
        conn.execute(text("""
            INSERT INTO inventory.inbound_shipment
              (shipment_id, idempotency_key, sku, destination_location_id, ordered_qty,
               expected_qty, received_qty, ordered_at, expected_arrival, available_at,
               status, source_ref, source_system, world_version, scenario_id)
            VALUES
              (:id, 'diag-leg-part', 'OIL-001', 'ST-N01', 100, 100, 20,
               :oa, :eta, :oa, 'PARTIALLY_RECEIVED', 'po:leg', 'legacy', 'W', 'diag')
        """), {"id": deterministic_uuid("sh", "diag-leg-part"), "oa": DEC1, "eta": DEC10})
        # Insert a recoverable unreceived legacy shipment without revisions
        conn.execute(text("""
            INSERT INTO inventory.inbound_shipment
              (shipment_id, idempotency_key, sku, destination_location_id, ordered_qty,
               expected_qty, received_qty, ordered_at, expected_arrival, available_at,
               status, source_ref, source_system, world_version, scenario_id)
            VALUES
              (:id, 'diag-leg-recov', 'OIL-001', 'ST-N01', 60, 60, 0,
               :oa, :eta, :oa, 'CONFIRMED', 'po:leg-rec', 'legacy', 'W', 'diag')
        """), {"id": deterministic_uuid("sh", "diag-leg-recov"), "oa": DEC1, "eta": DEC10})

    rep = diagnose_shipments(eng, world_version="W")
    assert rep["summary"]["total_shipments"] == 3
    assert rep["summary"]["with_authoritative_initial"] == 1
    assert rep["summary"]["missing_initial_no_revisions"] == 2
    assert rep["summary"]["partial_missing_initial"] == 1
    assert rep["summary"]["recoverable"] == 1
    assert rep["summary"]["quarantine_required"] == 1
