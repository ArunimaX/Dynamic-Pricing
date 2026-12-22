"""Phase 2A-BV PostgreSQL 16 integration tests for BV-01, BV-02, and BV-03."""
import threading
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text

from contracts.inventory import (
    DataQualityStatus,
    EvidenceOrigin,
    InboundEtaRevision,
    InboundReceiptLink,
    InboundShipment,
    InboundStatus,
    MovementType,
    StockMovement,
)
from db.migrate import migrate
from engines.inventory import build_snapshot, deterministic_uuid
from infra import inventory_store as istore
from infra.db import get_engine
from mockworld.inventory_scenarios import baseline_locations, baseline_transfer_lanes
from mockworld.load import load

pytestmark = pytest.mark.integration

DEC1 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
DEC2 = datetime(2026, 12, 2, 0, 0, tzinfo=UTC)
DEC3 = datetime(2026, 12, 3, 0, 0, tzinfo=UTC)
DEC5 = datetime(2026, 12, 5, 0, 0, tzinfo=UTC)
DEC6 = datetime(2026, 12, 6, 0, 0, tzinfo=UTC)
DEC7 = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
DEC10 = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
DEC20 = datetime(2026, 12, 20, 0, 0, tzinfo=UTC)


def _setup(db_url: str) -> None:
    migrate(db_url, reset=True)
    load(db_url)
    with get_engine(db_url).begin() as conn:
        istore.upsert_locations(conn, baseline_locations())
        istore.upsert_transfer_lanes(conn, baseline_transfer_lanes())


def _mv(key: str, qty: int, ev: datetime, *, avail=None, sc="bv", wv="W") -> StockMovement:
    return StockMovement(
        movement_id=deterministic_uuid("mv", key),
        idempotency_key=key, sku="OIL-001", location_id="ST-N01",
        business_date=ev.date(), event_time=ev, available_at=avail or ev,
        movement_type=MovementType.SUPPLIER_RECEIPT, quantity=qty, source_ref=f"src:{key}",
        evidence_origin=EvidenceOrigin.OBSERVED,
        source_system="bv-it", world_version=wv, scenario_id=sc,
    )


def test_bv01_planning_eta_and_delayed_preserved_across_partial_receipts(test_db_url):
    """Exact BV-01 counterexamples: ETA postponement (Dec 20) and DELAYED survive partial receipts."""
    _setup(test_db_url)
    eng = get_engine(test_db_url)

    # Case 1: ETA postponed Dec 10 -> Dec 20, then partial receipts 40 (Dec 5) and 30 (Dec 3/6)
    sh = InboundShipment(
        shipment_id=deterministic_uuid("sh", "bv01-eta"),
        idempotency_key="bv01-eta", sku="OIL-001", destination_location_id="ST-N01",
        ordered_qty=100, expected_qty=100, received_qty=0,
        ordered_at=DEC1, expected_arrival=DEC10, available_at=DEC1,
        status=InboundStatus.CONFIRMED, source_ref="po:bv01-eta",
        source_system="bv-it", world_version="W", scenario_id="bv-eta",
    )
    plan_postpone = InboundEtaRevision(
        revision_id=deterministic_uuid("rev", "bv01-postpone"),
        shipment_id=sh.shipment_id, expected_arrival=DEC20, expected_qty=100, received_qty=0,
        status=InboundStatus.CONFIRMED, effective_at=DEC2, available_at=DEC2,
        reason="supplier moved ETA to Dec 20", source_ref="plan:1",
        is_initial=False, revision_kind="PLANNING",
    )
    with eng.begin() as conn:
        istore.insert_shipments(conn, [sh])
        istore.append_eta_revision(conn, plan_postpone)
        istore.record_inbound_receipt(conn, shipment_id=sh.shipment_id,
                                      movement=_mv("bv01-a", 40, DEC5, avail=DEC5, sc="bv-eta"),
                                      eta_revision_id=deterministic_uuid("rev", "bv01-ra"))
        istore.record_inbound_receipt(conn, shipment_id=sh.shipment_id,
                                      movement=_mv("bv01-b", 30, DEC3, avail=DEC6, sc="bv-eta"),
                                      eta_revision_id=deterministic_uuid("rev", "bv01-rb"))

    ev = istore.load_inventory_evidence(eng, scenario_id="bv-eta", sku="OIL-001", location_id="ST-N01", world_version="W")
    snap = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="bv-eta", world_version="W",
        business_cutoff=DEC7, knowledge_cutoff=DEC7, horizons_days=(3, 7, 14),
        movements=ev["movements"], shipments=ev["shipments"],
        eta_revisions=ev["eta_revisions"], receipt_links=ev["receipt_links"],
    )
    assert snap.physical_stock == 70
    assert snap.confirmed_inbound_by_horizon == {"3d": 0, "7d": 0, "14d": 30}

    # Case 2: DELAYED planning revision followed by partial receipts -> 3d=0, 7d=0, 14d=0!
    sh_d = InboundShipment(
        shipment_id=deterministic_uuid("sh", "bv01-del"),
        idempotency_key="bv01-del", sku="OIL-001", destination_location_id="ST-N01",
        ordered_qty=100, expected_qty=100, received_qty=0,
        ordered_at=DEC1, expected_arrival=DEC10, available_at=DEC1,
        status=InboundStatus.CONFIRMED, source_ref="po:bv01-del",
        source_system="bv-it", world_version="W", scenario_id="bv-del",
    )
    plan_delayed = InboundEtaRevision(
        revision_id=deterministic_uuid("rev", "bv01-delayed"),
        shipment_id=sh_d.shipment_id, expected_arrival=DEC20, expected_qty=100, received_qty=0,
        status=InboundStatus.DELAYED, effective_at=DEC2, available_at=DEC2,
        reason="haulage delay", source_ref="plan:delay",
        is_initial=False, revision_kind="PLANNING",
    )
    with eng.begin() as conn:
        istore.insert_shipments(conn, [sh_d])
        istore.append_eta_revision(conn, plan_delayed)
        istore.record_inbound_receipt(conn, shipment_id=sh_d.shipment_id,
                                      movement=_mv("bv01-da", 40, DEC5, avail=DEC5, sc="bv-del"),
                                      eta_revision_id=deterministic_uuid("rev", "bv01-dra"))
        istore.record_inbound_receipt(conn, shipment_id=sh_d.shipment_id,
                                      movement=_mv("bv01-db", 30, DEC3, avail=DEC6, sc="bv-del"),
                                      eta_revision_id=deterministic_uuid("rev", "bv01-drb"))

    ev_d = istore.load_inventory_evidence(eng, scenario_id="bv-del", sku="OIL-001", location_id="ST-N01", world_version="W")
    snap_d = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="bv-del", world_version="W",
        business_cutoff=DEC7, knowledge_cutoff=DEC7, horizons_days=(3, 7, 14),
        movements=ev_d["movements"], shipments=ev_d["shipments"],
        eta_revisions=ev_d["eta_revisions"], receipt_links=ev_d["receipt_links"],
    )
    assert snap_d.physical_stock == 70
    assert snap_d.confirmed_inbound_by_horizon == {"3d": 0, "7d": 0, "14d": 0}
    assert snap_d.data_quality_status == DataQualityStatus.WARNING
    assert any(i.code == "INBOUND_DELAYED" for i in snap_d.quality_issues)


def test_bv02_legacy_receipt_only_shipment_quarantined():
    sh = InboundShipment(
        shipment_id=deterministic_uuid("sh", "bv02-leg"),
        idempotency_key="bv02-leg", sku="OIL-001", destination_location_id="ST-N01",
        ordered_qty=100, expected_qty=100, received_qty=70,
        ordered_at=DEC1, expected_arrival=DEC10, available_at=DEC1,
        status=InboundStatus.PARTIALLY_RECEIVED, source_ref="po:bv02-leg",
        source_system="legacy", world_version="W", scenario_id="bv",
    )
    mv = _mv("bv02-m", 70, DEC3)
    rcpt_rev = InboundEtaRevision(
        revision_id=deterministic_uuid("rev", "bv02-rr"),
        shipment_id=sh.shipment_id, expected_arrival=DEC10, expected_qty=100, received_qty=70,
        status=InboundStatus.PARTIALLY_RECEIVED, effective_at=DEC3, available_at=DEC3,
        is_initial=False, revision_kind="RECEIPT", source_ref="rcpt:1",
    )
    link = InboundReceiptLink(
        shipment_id=sh.shipment_id, movement_id=mv.movement_id,
        received_qty=70, eta_revision_id=rcpt_rev.revision_id,
    )
    snap = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="bv", world_version="W",
        business_cutoff=DEC7, knowledge_cutoff=DEC7, horizons_days=(3, 7, 14),
        movements=[mv], shipments=[sh], eta_revisions=[rcpt_rev], receipt_links=[link],
    )
    assert snap.physical_stock == 70
    assert snap.confirmed_inbound_by_horizon == {"3d": 0, "7d": 0, "14d": 0}
    assert snap.data_quality_status == DataQualityStatus.WARNING
    assert any(i.code == "LEGACY_SHIPMENT_NO_INITIAL_REVISION" for i in snap.quality_issues)


def test_bv03_repeatable_read_concurrent_snapshot_coherence(test_db_url):
    """Controlled 2-connection proof that REPEATABLE READ sees one coherent MVCC snapshot."""
    _setup(test_db_url)
    eng = get_engine(test_db_url)

    sh = InboundShipment(
        shipment_id=deterministic_uuid("sh", "bv03-sh"),
        idempotency_key="bv03-sh", sku="OIL-001", destination_location_id="ST-N01",
        ordered_qty=100, expected_qty=100, received_qty=0,
        ordered_at=DEC1, expected_arrival=DEC10, available_at=DEC1,
        status=InboundStatus.CONFIRMED, source_ref="po:bv03",
        source_system="bv-it", world_version="W", scenario_id="bv-rr",
    )
    with eng.begin() as conn:
        istore.insert_shipments(conn, [sh])

    reader_started = threading.Event()
    writer_committed = threading.Event()
    reader_result: dict[str, int] = {}

    def reader() -> None:
        with eng.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            mv_before = int(conn.execute(text(
                "SELECT count(*) FROM inventory.stock_movement WHERE scenario_id = 'bv-rr'"
            )).scalar() or 0)
            reader_started.set()
            writer_committed.wait(timeout=5)
            mv_after = int(conn.execute(text(
                "SELECT count(*) FROM inventory.stock_movement WHERE scenario_id = 'bv-rr'"
            )).scalar() or 0)
            links_after = int(conn.execute(text(
                "SELECT count(*) FROM inventory.inbound_receipt_link WHERE shipment_id = :sid"
            ), {"sid": sh.shipment_id}).scalar() or 0)
            reader_result["mv_before"] = mv_before
            reader_result["mv_after"] = mv_after
            reader_result["links_after"] = links_after

    def writer() -> None:
        reader_started.wait(timeout=5)
        with eng.begin() as conn:
            istore.record_inbound_receipt(
                conn, shipment_id=sh.shipment_id,
                movement=_mv("bv03-r1", 40, DEC3, sc="bv-rr"),
                eta_revision_id=deterministic_uuid("rev", "bv03-rr1"),
            )
        writer_committed.set()

    tr = threading.Thread(target=reader)
    tw = threading.Thread(target=writer)
    tr.start(); tw.start()
    tr.join(timeout=10); tw.join(timeout=10)

    # Reader MUST observe coherent pre-commit snapshot (0, 0, 0) throughout its transaction!
    assert reader_result == {"mv_before": 0, "mv_after": 0, "links_after": 0}
    # Fresh load AFTER commit sees the complete receipt (1 movement, 1 link)
    ev = istore.load_inventory_evidence(eng, scenario_id="bv-rr", sku="OIL-001", location_id="ST-N01", world_version="W")
    assert len(ev["movements"]) == 1 and len(ev["receipt_links"]) == 1
