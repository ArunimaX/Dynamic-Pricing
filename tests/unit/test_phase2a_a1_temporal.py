"""Phase 2A-A1 unit regression tests for Corrections A, B, C, D, E, and G."""
from datetime import UTC, datetime, timedelta, timezone

import pytest

from contracts.inventory import (
    DataQualityStatus,
    EvidenceOrigin,
    InboundEtaRevision,
    InboundShipment,
    InboundStatus,
    MovementType,
    ReservationStatus,
    StockMovement,
    StockReservation,
)
from engines.inventory import (
    CALCULATION_VERSION,
    build_snapshot,
    compute_transfer_conservation,
    deterministic_uuid,
    project_inbound_by_horizon,
)

T0 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
BC = datetime(2026, 12, 5, 0, 0, tzinfo=UTC)


def _mv(key: str, mtype: MovementType, qty: int, ev: datetime, *, avail=None,
        sku="SKU-A", loc="LOC-X", sc="baseline", wv="W", transfer_ref=None, rev_id=None) -> StockMovement:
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
        source_system="a1-test",
        world_version=wv,
        scenario_id=sc,
    )


def test_correction_a_origin_fingerprint_tracks_counterparty_transfer_evidence():
    assert CALCULATION_VERSION == "inv-engine@1.2.0"
    m_open = _mv("a-open", MovementType.OPENING_BALANCE, 100, T0)
    m_out = _mv("a-out", MovementType.TRANSFER_OUT, -10, T0 + timedelta(hours=1), transfer_ref="T")
    m_in = _mv("a-in", MovementType.TRANSFER_IN, 10, T0 + timedelta(hours=2), loc="LOC-Y", transfer_ref="T")
    m_in_rev = _mv("a-in-rev", MovementType.REVERSAL, -10, T0 + timedelta(hours=3), loc="LOC-Y", rev_id=m_in.movement_id)
    m_future_in = _mv("a-in-fut", MovementType.TRANSFER_IN, 5, BC + timedelta(hours=1), loc="LOC-Y", transfer_ref="T")
    m_unrelated_loc = _mv("a-unrel", MovementType.OPENING_BALANCE, 999, T0, loc="LOC-Z")
    m_unrelated_sku = _mv("a-unrel-sku", MovementType.OPENING_BALANCE, 999, T0, sku="SKU-B")
    m_unrelated_sc = _mv("a-unrel-sc", MovementType.OPENING_BALANCE, 999, T0, sc="other-sc")

    s_dispatched = build_snapshot(
        sku="SKU-A", location_id="LOC-X", scenario_id="baseline", world_version="W",
        business_cutoff=BC, knowledge_cutoff=BC, movements=[m_open, m_out],
    )
    s_received = build_snapshot(
        sku="SKU-A", location_id="LOC-X", scenario_id="baseline", world_version="W",
        business_cutoff=BC, knowledge_cutoff=BC, movements=[m_open, m_out, m_in],
    )
    assert s_dispatched.physical_stock == 90 and s_dispatched.in_transit_out_qty == 10
    assert s_received.physical_stock == 90 and s_received.in_transit_out_qty == 0
    assert s_dispatched.evidence_fingerprint != s_received.evidence_fingerprint
    assert s_dispatched.snapshot_id != s_received.snapshot_id

    # Relevant transfer reversal changes fingerprint
    s_reversed = build_snapshot(
        sku="SKU-A", location_id="LOC-X", scenario_id="baseline", world_version="W",
        business_cutoff=BC, knowledge_cutoff=BC, movements=[m_open, m_out, m_in, m_in_rev],
    )
    assert s_reversed.in_transit_out_qty == 10
    assert s_reversed.evidence_fingerprint != s_received.evidence_fingerprint

    # Future receipt, unrelated loc/SKU/scenario, reordering, and TZ representation do NOT change fingerprint
    s_reordered = build_snapshot(
        sku="SKU-A", location_id="LOC-X", scenario_id="baseline", world_version="W",
        business_cutoff=BC.astimezone(timezone(timedelta(hours=5, minutes=30))),
        knowledge_cutoff=BC.astimezone(timezone(timedelta(hours=-4))),
        movements=[m_unrelated_sc, m_unrelated_sku, m_unrelated_loc, m_future_in, m_in, m_out, m_open],
    )
    assert s_reordered.evidence_fingerprint == s_received.evidence_fingerprint
    assert s_reordered.snapshot_id == s_received.snapshot_id


def test_correction_c_transfer_prefix_conservation_catches_intermediate_deficit():
    # Counterexample: Day 1 OUT 10, Day 2 IN 20, Day 3 OUT 10 -> final 0, intermediate -10!
    d1 = _mv("c-out1", MovementType.TRANSFER_OUT, -10, T0 + timedelta(days=1), loc="LOC-X", transfer_ref="T-DEF")
    d2 = _mv("c-in1", MovementType.TRANSFER_IN, 20, T0 + timedelta(days=2), loc="LOC-Y", transfer_ref="T-DEF")
    d3 = _mv("c-out2", MovementType.TRANSFER_OUT, -10, T0 + timedelta(days=3), loc="LOC-X", transfer_ref="T-DEF")

    tb = compute_transfer_conservation(
        [d3, d1, d2],  # shuffled
        sku="SKU-A", scenario_id="baseline", world_version="W",
        business_cutoff=BC, knowledge_cutoff=BC,
    )
    assert len(tb) == 1
    assert tb[0].dispatched_qty == 20 and tb[0].received_qty == 20 and tb[0].in_transit_qty == 0
    assert tb[0].conserved is False
    assert tb[0].min_in_transit_qty == -10
    assert tb[0].violation_time == d2.event_time

    snap = build_snapshot(
        sku="SKU-A", location_id="LOC-X", scenario_id="baseline", world_version="W",
        business_cutoff=BC, knowledge_cutoff=BC, movements=[d1, d2, d3],
    )
    assert snap.data_quality_status == DataQualityStatus.RECONCILIATION_ERROR
    assert any(i.code == "TRANSFER_CONSERVATION_VIOLATION" and "min_in_transit=-10" in i.message for i in snap.quality_issues)

    # Same timestamp simultaneous events: TRANSFER_OUT (prio 0) runs before TRANSFER_IN (prio 2) -> conserved!
    sim_out = _mv("sim-out", MovementType.TRANSFER_OUT, -15, T0, loc="LOC-X", transfer_ref="T-SIM")
    sim_in = _mv("sim-in", MovementType.TRANSFER_IN, 15, T0, loc="LOC-Y", transfer_ref="T-SIM")
    tb_sim = compute_transfer_conservation([sim_in, sim_out], sku="SKU-A", scenario_id="baseline", world_version="W",
                                           business_cutoff=BC, knowledge_cutoff=BC)
    assert tb_sim[0].conserved is True and tb_sim[0].in_transit_qty == 0

    # Same transfer_ref in different worlds must NOT collide
    w2_in = _mv("w2-in", MovementType.TRANSFER_IN, 99, T0, loc="LOC-Y", transfer_ref="T-SIM", wv="W2")
    tb_w1 = compute_transfer_conservation([sim_out, w2_in], sku="SKU-A", scenario_id="baseline", world_version="W",
                                          business_cutoff=BC, knowledge_cutoff=BC)
    assert tb_w1[0].dispatched_qty == 15 and tb_w1[0].received_qty == 0 and tb_w1[0].conserved is True


def test_correction_d_world_version_isolation_and_required_world_version():
    w1_open = _mv("d-w1", MovementType.OPENING_BALANCE, 100, T0, wv="W")
    w2_out = _mv("d-w2", MovementType.TRANSFER_OUT, -10, T0 + timedelta(hours=1), wv="W2", transfer_ref="TW2")

    s_w1 = build_snapshot(
        sku="SKU-A", location_id="LOC-X", scenario_id="baseline", world_version="W",
        business_cutoff=BC, knowledge_cutoff=BC, movements=[w1_open, w2_out],
    )
    assert s_w1.physical_stock == 100 and s_w1.world_version == "W"

    with pytest.raises(ValueError, match="explicit non-empty world_version"):
        build_snapshot(
            sku="SKU-A", location_id="LOC-X", scenario_id="baseline", world_version="unknown",
            business_cutoff=BC, knowledge_cutoff=BC, movements=[w1_open],
        )


def test_correction_e_reservation_late_release_keeps_historical_fingerprint_identical():
    r_active = StockReservation(
        reservation_id=deterministic_uuid("res", "e-r1"),
        idempotency_key="e-r1", sku="SKU-A", location_id="LOC-X", quantity=10,
        created_at=T0, available_at=T0, purpose="c&c", source_ref="ord:1",
        status=ReservationStatus.ACTIVE, source_system="a1", world_version="W", scenario_id="baseline",
    )
    r_released_later = StockReservation(
        **{
            **r_active.model_dump(),
            "status": ReservationStatus.RELEASED,
            "released_at": datetime(2026, 12, 4, 0, 0, tzinfo=UTC),
            "released_available_at": datetime(2026, 12, 8, 0, 0, tzinfo=UTC),
        }
    )
    m_open = _mv("e-open", MovementType.OPENING_BALANCE, 50, T0)

    s_before = build_snapshot(
        sku="SKU-A", location_id="LOC-X", scenario_id="baseline", world_version="W",
        business_cutoff=BC, knowledge_cutoff=BC, movements=[m_open], reservations=[r_active],
    )
    s_with_late_rel = build_snapshot(
        sku="SKU-A", location_id="LOC-X", scenario_id="baseline", world_version="W",
        business_cutoff=BC, knowledge_cutoff=BC, movements=[m_open], reservations=[r_released_later],
    )
    assert s_before.reserved_stock == 10 and s_with_late_rel.reserved_stock == 10
    assert s_before.evidence_fingerprint == s_with_late_rel.evidence_fingerprint
    assert s_before.snapshot_id == s_with_late_rel.snapshot_id

    s_after = build_snapshot(
        sku="SKU-A", location_id="LOC-X", scenario_id="baseline", world_version="W",
        business_cutoff=BC, knowledge_cutoff=datetime(2026, 12, 8, 0, 0, tzinfo=UTC),
        movements=[m_open], reservations=[r_released_later],
    )
    assert s_after.reserved_stock == 0
    assert s_after.evidence_fingerprint != s_before.evidence_fingerprint


def test_correction_g_confirmed_inbound_policy_and_horizon_boundaries():
    def _mk_sh(tag: str, status: InboundStatus, eta: datetime, qty: int = 100, rec: int = 0) -> InboundShipment:
        return InboundShipment(
            shipment_id=deterministic_uuid("sh", tag),
            idempotency_key=tag, sku="SKU-A", destination_location_id="LOC-X",
            ordered_qty=qty, expected_qty=qty, received_qty=rec,
            ordered_at=T0, expected_arrival=eta,
            actual_arrival=(T0 + timedelta(days=1) if status == InboundStatus.RECEIVED else None),
            available_at=T0, status=status, source_ref=f"po:{tag}",
            source_system="a1", world_version="W", scenario_id="baseline",
        )

    # ORDERED must be excluded; overdue (eta <= bc) excluded; exact horizon endpoint included; beyond excluded
    shs = [
        _mk_sh("ord", InboundStatus.ORDERED, BC + timedelta(days=2), 50),
        _mk_sh("conf-edge", InboundStatus.CONFIRMED, BC + timedelta(days=3), 40),
        _mk_sh("intr-beyond", InboundStatus.IN_TRANSIT, BC + timedelta(days=3, seconds=1), 60),
        _mk_sh("overdue", InboundStatus.CONFIRMED, BC, 30),
        _mk_sh("legacy-part", InboundStatus.PARTIALLY_RECEIVED, BC + timedelta(days=2), 100, rec=20),
    ]
    h, issues = project_inbound_by_horizon(
        shs, [], sku="SKU-A", location_id="LOC-X", scenario_id="baseline", world_version="W",
        business_cutoff=BC, knowledge_cutoff=BC, horizons_days=(3, 7),
    )
    assert h == {"3d": 40, "7d": 100}
    codes = {i.code for i in issues}
    assert {"INBOUND_UNCONFIRMED_ORDERED", "INBOUND_OVERDUE", "LEGACY_SHIPMENT_NO_INITIAL_REVISION"} <= codes
