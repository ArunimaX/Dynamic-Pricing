"""Phase 2A-R unit hardening tests: reversals, exact transfer conservation fixture,
dual-time 2026-12-10/11/12 leakage check, independent ground-truth discrepancy detection,
reservation double-subtraction check, and full contract/engine branch coverage."""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from contracts.inventory import (
    EvidenceOrigin,
    InboundEtaRevision,
    InboundShipment,
    InboundStatus,
    MovementType,
    ReconciliationStatus,
    ReservationStatus,
    StockMovement,
    StockReservation,
)
from engines.inventory import (
    active_reserved_qty,
    build_snapshot,
    compute_atp,
    compute_closing_stock,
    compute_transfer_conservation,
    deterministic_uuid,
    evaluate_transfer_feasibility,
    project_inbound_by_horizon,
    reconcile_stock_balance,
    reconstruct_baseline_series,
)
from mockworld.generate import generate
from mockworld.inventory_scenarios import build_baseline_reconstruction

T0 = datetime(2026, 12, 10, 0, 0, 0, tzinfo=UTC)
BC = datetime(2026, 12, 11, 23, 59, 0, tzinfo=UTC)


def _mv(key: str, mtype: MovementType, qty: int, ev: datetime, *, avail: datetime | None = None,
        sku="OIL-001", loc="ST-N01", sc="r", wv="w1", transfer_ref=None, rev_id=None) -> StockMovement:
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
        source_ref=f"ref:{key}",
        evidence_origin=EvidenceOrigin.OBSERVED,
        transfer_ref=transfer_ref,
        reverses_movement_id=rev_id,
        source_system="unit-2ar",
        world_version=wv,
        scenario_id=sc,
    )


def _res(key: str, qty: int, created: datetime, **kw) -> StockReservation:
    return StockReservation(
        reservation_id=deterministic_uuid("res", key),
        idempotency_key=key,
        sku=kw.get("sku", "OIL-001"),
        location_id=kw.get("loc", "ST-N01"),
        quantity=qty,
        created_at=created,
        available_at=kw.get("avail", created),
        expires_at=kw.get("expires"),
        released_at=kw.get("released"),
        released_available_at=kw.get("rel_avail"),
        consumed_at=kw.get("consumed"),
        consumed_available_at=kw.get("con_avail"),
        purpose="click_and_collect",
        source_ref=f"r:{key}",
        status=kw.get("status", ReservationStatus.ACTIVE),
        source_system="unit-2ar",
        world_version="w1",
        scenario_id=kw.get("sc", "r"),
    )


def _sh(key: str, ordered: int, expected: int, eta: datetime, status: InboundStatus, **kw) -> InboundShipment:
    oa = kw.get("ordered_at", T0 - timedelta(days=2))
    return InboundShipment(
        shipment_id=deterministic_uuid("sh", key),
        idempotency_key=key,
        sku=kw.get("sku", "OIL-001"),
        destination_location_id=kw.get("dest", "ST-N01"),
        origin_location_id=kw.get("origin"),
        ordered_qty=ordered,
        expected_qty=expected,
        received_qty=kw.get("received", 0),
        ordered_at=oa,
        expected_arrival=eta,
        actual_arrival=kw.get("actual"),
        available_at=kw.get("avail", oa),
        status=status,
        source_ref=f"po:{key}",
        source_system="unit-2ar",
        world_version="w1",
        scenario_id=kw.get("sc", "r"),
    )


def test_reversal_scope_world_and_time_guards():
    orig = _mv("orig-1", MovementType.SUPPLIER_RECEIPT, 50, T0 + timedelta(hours=2))

    # Cross-SKU
    with pytest.raises(ValueError, match="scope/world mismatch"):
        compute_closing_stock([orig, _mv("r-sku", MovementType.REVERSAL, -50, T0 + timedelta(hours=3), sku="SNK-004", rev_id=orig.movement_id)])
    # Cross-location
    with pytest.raises(ValueError, match="scope/world mismatch"):
        compute_closing_stock([orig, _mv("r-loc", MovementType.REVERSAL, -50, T0 + timedelta(hours=3), loc="ST-M01", rev_id=orig.movement_id)])
    # Cross-scenario
    with pytest.raises(ValueError, match="scope/world mismatch"):
        compute_closing_stock([orig, _mv("r-sc", MovementType.REVERSAL, -50, T0 + timedelta(hours=3), sc="other", rev_id=orig.movement_id)])
    # Cross-world
    with pytest.raises(ValueError, match="scope/world mismatch"):
        compute_closing_stock([orig, _mv("r-wv", MovementType.REVERSAL, -50, T0 + timedelta(hours=3), wv="w2", rev_id=orig.movement_id)])
    # Reversal before original
    with pytest.raises(ValueError, match="precedes original"):
        compute_closing_stock([orig, _mv("r-early", MovementType.REVERSAL, -50, T0 + timedelta(hours=1), rev_id=orig.movement_id)])
    # Duplicate movement_id / duplicate idempotency_key
    with pytest.raises(ValueError, match="duplicate movement_id"):
        compute_closing_stock([orig, orig])
    dup_ik = StockMovement(**{**orig.model_dump(), "movement_id": uuid4()})
    with pytest.raises(ValueError, match="duplicate idempotency_key"):
        compute_closing_stock([orig, dup_ik])


def test_five_step_transfer_conservation_and_edge_cases():
    """Exact fixture from Section 5: 200/30/0 -> 150/30/50 -> 150/50/30 -> 150/65/15 -> 150/80/0."""
    mvs = [
        _mv("o-wh", MovementType.OPENING_BALANCE, 200, T0, loc="WH-CENT01"),
        _mv("o-n", MovementType.OPENING_BALANCE, 30, T0, loc="ST-N01"),
    ]
    def check(step_mvs, exp_o, exp_d, exp_it):
        s_o = build_snapshot(sku="OIL-001", location_id="WH-CENT01", scenario_id="r",
                             business_cutoff=BC, knowledge_cutoff=BC, movements=step_mvs, world_version="w1")
        s_d = build_snapshot(sku="OIL-001", location_id="ST-N01", scenario_id="r",
                             business_cutoff=BC, knowledge_cutoff=BC, movements=step_mvs, world_version="w1")
        tb = compute_transfer_conservation(step_mvs, sku="OIL-001", scenario_id="r",
                                           business_cutoff=BC, knowledge_cutoff=BC)
        it = sum(x.in_transit_qty for x in tb)
        assert s_o.physical_stock == exp_o
        assert s_d.physical_stock == exp_d
        assert it == exp_it
        assert exp_o + exp_d + it == 230
        assert all(x.conserved for x in tb)

    check(mvs, 200, 30, 0)
    mvs.append(_mv("d50", MovementType.TRANSFER_OUT, -50, T0 + timedelta(hours=1), loc="WH-CENT01", transfer_ref="T-5"))
    check(mvs, 150, 30, 50)
    mvs.append(_mv("r20", MovementType.TRANSFER_IN, 20, T0 + timedelta(hours=2), loc="ST-N01", transfer_ref="T-5"))
    check(mvs, 150, 50, 30)
    mvs.append(_mv("r15a", MovementType.TRANSFER_IN, 15, T0 + timedelta(hours=3), loc="ST-N01", transfer_ref="T-5"))
    check(mvs, 150, 65, 15)
    mvs.append(_mv("r15b", MovementType.TRANSFER_IN, 15, T0 + timedelta(hours=4), loc="ST-N01", transfer_ref="T-5"))
    check(mvs, 150, 80, 0)

    # Receipt before dispatch is flagged non-conserved
    rbd = [
        _mv("rbd-in", MovementType.TRANSFER_IN, 20, T0 + timedelta(hours=1), loc="ST-N01", transfer_ref="T-BAD"),
        _mv("rbd-out", MovementType.TRANSFER_OUT, -20, T0 + timedelta(hours=2), loc="WH-CENT01", transfer_ref="T-BAD"),
    ]
    tb_bad = compute_transfer_conservation(rbd, sku="OIL-001", scenario_id="r", business_cutoff=BC, knowledge_cutoff=BC)
    assert tb_bad[0].conserved is False

    # Reversal of TRANSFER_OUT and TRANSFER_IN nets cleanly to 0
    tout = _mv("to-x", MovementType.TRANSFER_OUT, -40, T0 + timedelta(hours=1), loc="WH-CENT01", transfer_ref="T-REV")
    tin = _mv("ti-x", MovementType.TRANSFER_IN, 40, T0 + timedelta(hours=2), loc="ST-N01", transfer_ref="T-REV")
    rev_in = _mv("ri-x", MovementType.REVERSAL, -40, T0 + timedelta(hours=3), loc="ST-N01", rev_id=tin.movement_id)
    rev_out = _mv("ro-x", MovementType.REVERSAL, 40, T0 + timedelta(hours=4), loc="WH-CENT01", rev_id=tout.movement_id)
    tb_rin = compute_transfer_conservation([tout, tin, rev_in], sku="OIL-001", scenario_id="r", business_cutoff=BC, knowledge_cutoff=BC)
    assert tb_rin[0].dispatched_qty == 40 and tb_rin[0].received_qty == 0 and tb_rin[0].in_transit_qty == 40
    tb_both = compute_transfer_conservation([tout, tin, rev_in, rev_out], sku="OIL-001", scenario_id="r", business_cutoff=BC, knowledge_cutoff=BC)
    assert tb_both[0].dispatched_qty == 0 and tb_both[0].received_qty == 0 and tb_both[0].in_transit_qty == 0


def test_pit_receipt_dec10_known_dec12_excluded_on_dec11():
    """Exact Section 7 fixture: receipt occurred 2026-12-10 10:00Z, known 2026-12-12 09:00Z."""
    m_open = _mv("pit-open", MovementType.OPENING_BALANCE, 50, datetime(2026, 12, 10, 0, 0, tzinfo=UTC))
    m_late = _mv(
        "pit-late", MovementType.SUPPLIER_RECEIPT, 100,
        datetime(2026, 12, 10, 10, 0, tzinfo=UTC),
        avail=datetime(2026, 12, 12, 9, 0, tzinfo=UTC),
    )
    snap_dec11 = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="r",
        business_cutoff=datetime(2026, 12, 11, 23, 59, tzinfo=UTC),
        knowledge_cutoff=datetime(2026, 12, 11, 23, 59, tzinfo=UTC),
        movements=[m_open, m_late],
        world_version="w1",
    )
    snap_dec12 = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="r",
        business_cutoff=datetime(2026, 12, 11, 23, 59, tzinfo=UTC),
        knowledge_cutoff=datetime(2026, 12, 12, 9, 0, tzinfo=UTC),
        movements=[m_open, m_late],
        world_version="w1",
    )
    assert snap_dec11.physical_stock == 50
    assert snap_dec12.physical_stock == 150
    assert snap_dec11.evidence_fingerprint != snap_dec12.evidence_fingerprint

    # Consumed reservation paired with SALE must NOT double-subtract!
    r_con = _res("r-con", 10, T0, consumed=T0 + timedelta(hours=3), con_avail=T0 + timedelta(hours=3),
                 status=ReservationStatus.CONSUMED)
    m_sale = _mv("s-con", MovementType.SALE, -10, T0 + timedelta(hours=3))
    snap_no_dbl = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="r",
        business_cutoff=BC, knowledge_cutoff=BC,
        movements=[m_open, m_sale], reservations=[r_con],
        world_version="w1",
    )
    assert snap_no_dbl.physical_stock == 40
    assert snap_no_dbl.reserved_stock == 0
    assert snap_no_dbl.raw_atp == 40

    # Exact expiry boundary: expires_at == business_cutoff -> excluded
    r_exact_exp = _res("r-exp-exact", 8, T0, expires=BC, status=ReservationStatus.ACTIVE)
    qty, _ = active_reserved_qty([r_exact_exp], sku="OIL-001", location_id="ST-N01", scenario_id="r",
                                 business_cutoff=BC, knowledge_cutoff=BC)
    assert qty == 0


def test_baseline_closing_balance_identity_and_validation_edge_cases():
    world = generate()
    out = build_baseline_reconstruction(world)
    assert out.stats["positive_inferred_receipts"] == 331
    assert out.stats["total_inferred_receipt_units"] == 59616
    assert out.stats["total_sales_units"] == 67745
    # Verify final closing balance: 15,544 + 59,616 - 67,745 = 7,415
    final_closing = int(
        world["facts.stock_snapshot"]
        .sort_values("snapshot_date")
        .groupby(["sku", "store_id"])["on_hand"]
        .last()
        .sum()
    )
    assert final_closing == 7415
    assert 15544 + 59616 - 67745 == 7415

    # Naive datetime normalization + error branches in engine & contracts
    naive_dt = datetime(2026, 12, 10, 12, 0)
    snap_n = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="r",
        business_cutoff=naive_dt, knowledge_cutoff=naive_dt, movements=[],
        world_version="w1",
    )
    assert snap_n.business_cutoff.tzinfo is not None

    with pytest.raises(ValueError):
        compute_atp(on_hand=10, active_reservations=-1, unavailable_stock=0)
    with pytest.raises(ValueError):
        compute_atp(on_hand=10, active_reservations=0, unavailable_stock=-1)
    with pytest.raises(ValueError):
        compute_atp(on_hand=10, active_reservations=0, unavailable_stock=0, safety_stock=-1)
    with pytest.raises(ValueError):
        project_inbound_by_horizon([], [], sku="OIL-001", location_id="ST-N01", scenario_id="r",
                                   business_cutoff=BC, knowledge_cutoff=BC, horizons_days=[0])
    with pytest.raises(ValueError):
        evaluate_transfer_feasibility(current_commercially_available=10, demand_hold=5, demand_match=15,
                                      donor_spare=20, case_pack_units=0)
    with pytest.raises(ValueError):
        evaluate_transfer_feasibility(current_commercially_available=10, demand_hold=5, demand_match=15,
                                      donor_spare=-1, case_pack_units=10)

    # MISSING_OBSERVATION reconciliation path
    miss = reconcile_stock_balance(
        sku="OIL-001", location_id="ST-N01", scenario_id="r",
        business_date=date(2026, 12, 10), knowledge_cutoff=BC,
        expected_stock=10, observed_stock=None, world_version="w1",
    )
    assert miss.status == ReconciliationStatus.MISSING_OBSERVATION

    # Zero-stock day in reconstruct_baseline_series
    zs = reconstruct_baseline_series(
        stock_rows=[{"sku": "OIL-001", "store_id": "ST-N01", "snapshot_date": date(2026, 12, 10), "on_hand": 0}],
        sales_rows=[{"sku": "OIL-001", "store_id": "ST-N01", "sales_date": date(2026, 12, 10), "units": 5}],
        world_version="w1",
    )
    assert zs.stats["zero_closing_stock_days"] == 1

    # Inbound RECEIVED / zero remaining / unrelated SKU branches
    sh_rcv = _sh("rcv", 50, 50, BC + timedelta(days=1), InboundStatus.RECEIVED, received=50, actual=T0)
    rev_rcv = InboundEtaRevision(
        revision_id=deterministic_uuid("rev", "rcv-init"),
        shipment_id=sh_rcv.shipment_id,
        expected_arrival=BC + timedelta(days=1),
        expected_qty=50,
        received_qty=50,
        status=InboundStatus.RECEIVED,
        effective_at=sh_rcv.ordered_at,
        available_at=sh_rcv.available_at,
        source_ref="po:rcv",
        is_initial=True,
    )
    sh_zero = _sh("zr", 50, 0, BC + timedelta(days=1), InboundStatus.CONFIRMED, received=0)
    sh_other = _sh("oth", 50, 50, BC + timedelta(days=1), InboundStatus.CONFIRMED, sku="SNK-004")
    h, iss = project_inbound_by_horizon(
        [sh_rcv, sh_zero, sh_other], [rev_rcv],
        sku="OIL-001", location_id="ST-N01", scenario_id="r",
        business_cutoff=BC, knowledge_cutoff=BC,
    )
    assert h == {"3d": 0, "7d": 0, "14d": 0} and iss == []

    # Contract validation branches for reservation & shipment & ETA revision
    with pytest.raises(ValidationError):
        _res("bad-av", 10, BC, avail=T0)
    with pytest.raises(ValidationError):
        _res("bad-exp", 10, BC, expires=T0)
    with pytest.raises(ValidationError):
        _res("both", 10, T0, released=T0, rel_avail=T0, consumed=T0, con_avail=T0, status=ReservationStatus.RELEASED)
    with pytest.raises(ValidationError):
        _res("rel-no-ts", 10, T0, status=ReservationStatus.RELEASED)
    with pytest.raises(ValidationError):
        _res("con-no-ts", 10, T0, status=ReservationStatus.CONSUMED)
    with pytest.raises(ValidationError):
        _res("exp-no-ts", 10, T0, status=ReservationStatus.EXPIRED)
    with pytest.raises(ValidationError):
        _res("rel-bad-t", 10, BC, released=T0, rel_avail=BC, status=ReservationStatus.RELEASED)
    with pytest.raises(ValidationError):
        _res("rel-bad-av", 10, T0, released=BC, rel_avail=T0, status=ReservationStatus.RELEASED)
    with pytest.raises(ValidationError):
        _res("con-bad-t", 10, BC, consumed=T0, con_avail=BC, status=ReservationStatus.CONSUMED)
    with pytest.raises(ValidationError):
        _res("con-bad-av", 10, T0, consumed=BC, con_avail=T0, status=ReservationStatus.CONSUMED)
    with pytest.raises(ValidationError):
        _sh("bad-orig", 10, 10, BC, InboundStatus.ORDERED, origin="ST-N01", dest="ST-N01")
    with pytest.raises(ValidationError):
        _sh("bad-eq", 10, 20, BC, InboundStatus.ORDERED)
    with pytest.raises(ValidationError):
        _sh("bad-rq", 10, 10, BC, InboundStatus.ORDERED, received=20)
    with pytest.raises(ValidationError):
        _sh("bad-av", 10, 10, BC, InboundStatus.ORDERED, avail=T0 - timedelta(days=5))
    with pytest.raises(ValidationError):
        _sh("bad-eta", 10, 10, T0 - timedelta(days=5), InboundStatus.ORDERED)
    with pytest.raises(ValidationError):
        _sh("bad-act", 10, 10, BC, InboundStatus.RECEIVED, received=10, actual=T0 - timedelta(days=5))
    with pytest.raises(ValidationError):
        _sh("bad-rcv", 10, 10, BC, InboundStatus.RECEIVED, received=0, actual=None)
    with pytest.raises(ValidationError):
        _sh("bad-part", 10, 10, BC, InboundStatus.PARTIALLY_RECEIVED, received=10)
    with pytest.raises(ValidationError):
        InboundEtaRevision(
            revision_id=uuid4(), shipment_id=uuid4(), expected_arrival=BC, expected_qty=10,
            status=InboundStatus.DELAYED, effective_at=BC, available_at=T0, source_ref="x",
        )
