"""Unit tests for Phase 2A inventory contracts, engine accounting, scenarios,
baseline reconstruction, and point-in-time correctness (no database needed)."""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from contracts.inventory import (
    DataQualityStatus,
    EvidenceOrigin,
    InboundEtaRevision,
    InboundShipment,
    InboundStatus,
    InventoryLocation,
    InventoryReconciliationResult,
    InventorySnapshot,
    LocationType,
    MovementType,
    ReconciliationStatus,
    ReservationStatus,
    StockMovement,
    StockReservation,
    TransferLane,
)
from engines.inventory import (
    active_reserved_qty,
    build_snapshot,
    compute_atp,
    compute_closing_stock,
    compute_evidence_fingerprint,
    compute_transfer_conservation,
    deterministic_uuid,
    evaluate_transfer_feasibility,
    project_inbound_by_horizon,
    reconcile_stock_balance,
    reconstruct_baseline_series,
    transfer_cost,
)
from mockworld.generate import generate, world_version
from mockworld.inventory_scenarios import (
    baseline_locations,
    baseline_transfer_lanes,
    build_baseline_reconstruction,
    build_scenario_packs,
)

T0 = datetime(2026, 11, 29, 0, 0, 0, tzinfo=UTC)
BC = datetime(2026, 11, 29, 23, 59, 0, tzinfo=UTC)


def _mk_mv(
    key: str,
    mtype: MovementType,
    qty: int,
    ev: datetime = T0,
    *,
    avail: datetime | None = None,
    sku: str = "OIL-001",
    loc: str = "ST-N01",
    scenario: str = "test",
    transfer_ref: str | None = None,
    reverses_id=None,
) -> StockMovement:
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
        reverses_movement_id=reverses_id,
        source_system="unit-test",
        world_version="w-test",
        scenario_id=scenario,
    )


def _mk_res(
    key: str,
    qty: int,
    created: datetime = T0,
    *,
    avail: datetime | None = None,
    expires: datetime | None = None,
    released: datetime | None = None,
    rel_avail: datetime | None = None,
    consumed: datetime | None = None,
    con_avail: datetime | None = None,
    status: ReservationStatus = ReservationStatus.ACTIVE,
    sku: str = "OIL-001",
    loc: str = "ST-N01",
    scenario: str = "test",
) -> StockReservation:
    return StockReservation(
        reservation_id=deterministic_uuid("res", key),
        idempotency_key=key,
        sku=sku,
        location_id=loc,
        quantity=qty,
        created_at=created,
        available_at=avail or created,
        expires_at=expires,
        released_at=released,
        released_available_at=rel_avail,
        consumed_at=consumed,
        consumed_available_at=con_avail,
        purpose="click_and_collect",
        source_ref=f"res:{key}",
        status=status,
        source_system="unit-test",
        world_version="w-test",
        scenario_id=scenario,
    )


def _mk_sh(
    key: str,
    ordered: int,
    expected: int,
    eta: datetime,
    status: InboundStatus = InboundStatus.CONFIRMED,
    *,
    received: int = 0,
    ordered_at: datetime | None = None,
    avail: datetime | None = None,
    actual: datetime | None = None,
    sku: str = "OIL-001",
    dest: str = "ST-N01",
    scenario: str = "test",
) -> InboundShipment:
    oa = ordered_at or (T0 - timedelta(days=2))
    return InboundShipment(
        shipment_id=deterministic_uuid("sh", key),
        idempotency_key=key,
        sku=sku,
        destination_location_id=dest,
        ordered_qty=ordered,
        expected_qty=expected,
        received_qty=received,
        ordered_at=oa,
        expected_arrival=eta,
        actual_arrival=actual,
        available_at=avail or oa,
        status=status,
        source_ref=f"po:{key}",
        source_system="unit-test",
        world_version="w-test",
        scenario_id=scenario,
    )


def test_contracts_validate_location_lane_signs_and_accounting():
    # STORE must link store_id; non-STORE must not
    with pytest.raises(ValidationError):
        InventoryLocation(location_id="S1", name="Bad", location_type=LocationType.STORE,
                          region="North", store_id=None, source="s", world_version="w")
    with pytest.raises(ValidationError):
        InventoryLocation(location_id="W1", name="Bad", location_type=LocationType.WAREHOUSE,
                          region="North", store_id="ST-N01", source="s", world_version="w")
    # Self transfer / invalid cost / negative lead time rejected
    with pytest.raises(ValidationError):
        TransferLane(lane_id="L1", origin_location_id="ST-N01", destination_location_id="ST-N01",
                     lead_time_days=1, source="s", world_version="w")
    with pytest.raises(ValidationError):
        TransferLane(lane_id="L2", origin_location_id="WH-CENT01", destination_location_id="ST-N01",
                     lead_time_days=-1, source="s", world_version="w")
    with pytest.raises(ValidationError):
        TransferLane(lane_id="L3", origin_location_id="WH-CENT01", destination_location_id="ST-N01",
                     lead_time_days=1, unit_transfer_cost=Decimal("NaN"), source="s", world_version="w")
    assert transfer_cost(30, Decimal("0.1800")) == Decimal("5.40")
    with pytest.raises(ValueError):
        transfer_cost(-1, Decimal("0.10"))

    # Movement sign enforcement
    with pytest.raises(ValidationError):
        _mk_mv("bad-rcpt", MovementType.SUPPLIER_RECEIPT, -5)
    with pytest.raises(ValidationError):
        _mk_mv("bad-sale", MovementType.SALE, 5)
    with pytest.raises(ValidationError):
        _mk_mv("bad-waste", MovementType.WASTE, 2)
    with pytest.raises(ValidationError):
        _mk_mv("bad-shrink", MovementType.SHRINKAGE, 1)
    with pytest.raises(ValidationError):
        _mk_mv("bad-open", MovementType.OPENING_BALANCE, -1)
    with pytest.raises(ValidationError):
        _mk_mv("bad-adj", MovementType.ADJUSTMENT, 0)
    with pytest.raises(ValidationError):
        _mk_mv("bad-tin", MovementType.TRANSFER_IN, 5, transfer_ref=None)
    with pytest.raises(ValidationError):
        _mk_mv("bad-rev", MovementType.REVERSAL, 5, reverses_id=None)
    with pytest.raises(ValidationError):
        _mk_mv("bad-time", MovementType.RETURN, 2, ev=BC, avail=T0)

    # Snapshot & reconciliation arithmetic validators
    with pytest.raises(ValidationError):
        InventorySnapshot(
            snapshot_id=uuid4(), sku="OIL-001", location_id="ST-N01",
            business_cutoff=BC, knowledge_cutoff=BC,
            physical_stock=100, reserved_stock=20, unavailable_stock=5, safety_stock=10,
            raw_atp=999, usable_atp=75, commercially_available=65,
            data_quality_status=DataQualityStatus.OK,
            evidence_fingerprint="a" * 64, calculation_version="v1",
            source_system="t", world_version="w",
        )
    with pytest.raises(ValidationError):
        InventoryReconciliationResult(
            reconciliation_id=uuid4(), sku="OIL-001", location_id="ST-N01",
            business_date=T0.date(), knowledge_cutoff=BC,
            expected_stock=10, observed_stock=8, difference=5,
            status=ReconciliationStatus.DISCREPANCY, reason="bad",
            evidence_fingerprint="a" * 64, world_version="w",
        )


def test_full_ledger_equation_and_reversals():
    sale = _mk_mv("sale1", MovementType.SALE, -20, T0 + timedelta(hours=3))
    rev = _mk_mv("rev1", MovementType.REVERSAL, 20, T0 + timedelta(hours=4), reverses_id=sale.movement_id)
    mvs = [
        _mk_mv("open", MovementType.OPENING_BALANCE, 100, T0),
        _mk_mv("rcpt", MovementType.SUPPLIER_RECEIPT, 50, T0 + timedelta(hours=1)),
        _mk_mv("tin", MovementType.TRANSFER_IN, 15, T0 + timedelta(hours=2), transfer_ref="T1"),
        _mk_mv("ret", MovementType.RETURN, 5, T0 + timedelta(hours=2, minutes=30)),
        sale,
        rev,
        _mk_mv("tout", MovementType.TRANSFER_OUT, -10, T0 + timedelta(hours=5), transfer_ref="T2"),
        _mk_mv("waste", MovementType.WASTE, -4, T0 + timedelta(hours=6)),
        _mk_mv("shrink", MovementType.SHRINKAGE, -2, T0 + timedelta(hours=7)),
        _mk_mv("adj", MovementType.ADJUSTMENT, 3, T0 + timedelta(hours=8)),
    ]
    b = compute_closing_stock(mvs)
    # 100 + 50 + 15 + 5 - 20 + 20 - 10 - 4 - 2 + 3 = 157
    assert b.closing_stock == 157
    assert b.reversal_count == 1

    # Duplicate reversal rejected
    dup_rev = _mk_mv("rev2", MovementType.REVERSAL, 20, T0 + timedelta(hours=5), reverses_id=sale.movement_id)
    with pytest.raises(ValueError, match="duplicate reversal"):
        compute_closing_stock(mvs + [dup_rev])

    # Reversal with wrong quantity rejected
    bad_rev = _mk_mv("rev-bad", MovementType.REVERSAL, 10, T0 + timedelta(hours=5), reverses_id=sale.movement_id)
    with pytest.raises(ValueError, match="does not negate"):
        compute_closing_stock([sale, bad_rev])

    # Reversal of a reversal rejected
    rev_of_rev = _mk_mv("rev-chain", MovementType.REVERSAL, -20, T0 + timedelta(hours=6), reverses_id=rev.movement_id)
    with pytest.raises(ValueError, match="cannot reverse a REVERSAL"):
        compute_closing_stock([sale, rev, rev_of_rev])


def test_atp_overcommitment_and_negative_inventory():
    over = compute_atp(on_hand=30, active_reservations=45, unavailable_stock=5, safety_stock=10)
    assert over.raw_atp == -20
    assert over.usable_atp == 0
    assert over.commercially_available == 0
    assert over.overcommitted is True
    assert over.negative_on_hand is False

    neg = compute_atp(on_hand=-5, active_reservations=0, unavailable_stock=0, safety_stock=0)
    assert neg.negative_on_hand is True
    assert neg.raw_atp == -5
    assert neg.usable_atp == 0

    snap = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="neg",
        business_cutoff=BC, knowledge_cutoff=BC,
        movements=[
            _mk_mv("o", MovementType.OPENING_BALANCE, 5, scenario="neg"),
            _mk_mv("s", MovementType.SALE, -10, T0 + timedelta(hours=2), scenario="neg"),
        ],
        world_version="w-test",
    )
    assert snap.physical_stock == -5
    assert snap.data_quality_status == DataQualityStatus.RECONCILIATION_ERROR
    assert any(i.code == "NEGATIVE_PHYSICAL_STOCK" for i in snap.quality_issues)


def test_reservation_pit_expiry_release_consumption():
    # Released at T0+2h, known only at BC+1h -> still active at (BC, BC), released at (BC, BC+1h)
    r_late_rel = _mk_res(
        "late-rel", 10, T0,
        released=T0 + timedelta(hours=2), rel_avail=BC + timedelta(hours=1),
        status=ReservationStatus.RELEASED,
    )
    r_exp = _mk_res("exp", 7, T0, expires=T0 + timedelta(hours=5), status=ReservationStatus.EXPIRED)
    r_con = _mk_res(
        "con", 5, T0,
        consumed=T0 + timedelta(hours=4), con_avail=T0 + timedelta(hours=5),
        status=ReservationStatus.CONSUMED,
    )
    r_fut = _mk_res("fut", 99, BC + timedelta(hours=2))
    r_act = _mk_res("act", 12, T0, expires=BC + timedelta(days=1))

    qty_at_bc, _ = active_reserved_qty(
        [r_late_rel, r_exp, r_con, r_fut, r_act],
        sku="OIL-001", location_id="ST-N01", scenario_id="test",
        business_cutoff=BC, knowledge_cutoff=BC,
    )
    assert qty_at_bc == 22  # r_act (12) + r_late_rel (10 still unknown as released)

    qty_after_rel_known, _ = active_reserved_qty(
        [r_late_rel, r_exp, r_con, r_fut, r_act],
        sku="OIL-001", location_id="ST-N01", scenario_id="test",
        business_cutoff=BC, knowledge_cutoff=BC + timedelta(hours=2),
    )
    assert qty_after_rel_known == 12  # only r_act


def test_inbound_eta_revisions_delayed_partial_cancelled_and_pit():
    sh = _mk_sh("po1", 100, 100, BC + timedelta(days=2), InboundStatus.CONFIRMED)
    rev_po1_init = InboundEtaRevision(
        revision_id=deterministic_uuid("rev", "po1-init"),
        shipment_id=sh.shipment_id,
        expected_arrival=BC + timedelta(days=2),
        expected_qty=100,
        received_qty=0,
        status=InboundStatus.CONFIRMED,
        effective_at=sh.ordered_at,
        available_at=sh.available_at,
        reason="initial confirmed state",
        source_ref="po:po1",
        is_initial=True,
    )
    rev_delay = InboundEtaRevision(
        revision_id=deterministic_uuid("rev", "po1-delay"),
        shipment_id=sh.shipment_id,
        expected_arrival=BC + timedelta(days=10),
        expected_qty=100,
        received_qty=0,
        status=InboundStatus.DELAYED,
        effective_at=T0 + timedelta(hours=6),
        available_at=BC + timedelta(hours=3),  # known ONLY after BC!
        reason="truck breakdown",
        source_ref="notice:1",
    )
    sh_cancel = _mk_sh("po-can", 50, 50, BC + timedelta(days=1), InboundStatus.CANCELLED)
    sh_partial = _mk_sh("po-part", 60, 60, BC + timedelta(days=2), InboundStatus.PARTIALLY_RECEIVED, received=25)
    rev_part_init = InboundEtaRevision(
        revision_id=deterministic_uuid("rev", "po-part-init"),
        shipment_id=sh_partial.shipment_id,
        expected_arrival=BC + timedelta(days=2),
        expected_qty=60,
        received_qty=25,
        status=InboundStatus.PARTIALLY_RECEIVED,
        effective_at=sh_partial.ordered_at,
        available_at=sh_partial.available_at,
        reason="partial receipt baseline",
        source_ref="po:po-part",
        is_initial=True,
    )
    sh_future_order = _mk_sh("po-fut", 40, 40, BC + timedelta(days=1), InboundStatus.CONFIRMED, ordered_at=BC + timedelta(hours=1))

    # At knowledge_cutoff = BC, delay notice is NOT known yet -> po1 (100) + po-part remaining (35) = 135
    h_early, _ = project_inbound_by_horizon(
        [sh, sh_cancel, sh_partial, sh_future_order], [rev_po1_init, rev_part_init, rev_delay],
        sku="OIL-001", location_id="ST-N01", scenario_id="test",
        business_cutoff=BC, knowledge_cutoff=BC,
    )
    assert h_early == {"3d": 135, "7d": 135, "14d": 135}

    # At knowledge_cutoff = BC + 4h, delay IS known -> po1 excluded, only po-part remaining (35)
    h_late, issues = project_inbound_by_horizon(
        [sh, sh_cancel, sh_partial, sh_future_order], [rev_po1_init, rev_part_init, rev_delay],
        sku="OIL-001", location_id="ST-N01", scenario_id="test",
        business_cutoff=BC, knowledge_cutoff=BC + timedelta(hours=4),
    )
    assert h_late == {"3d": 35, "7d": 35, "14d": 35}
    codes = {i.code for i in issues}
    assert {"INBOUND_DELAYED", "INBOUND_CANCELLED"} <= codes


def test_transfer_conservation_and_breach_detection():
    mvs = [
        _mk_mv("t-out", MovementType.TRANSFER_OUT, -50, T0, loc="WH-CENT01", transfer_ref="TRF-1"),
    ]
    bal = compute_transfer_conservation(mvs, sku="OIL-001", scenario_id="test", business_cutoff=BC, knowledge_cutoff=BC)
    assert len(bal) == 1 and bal[0].in_transit_qty == 50 and bal[0].conserved is True

    mvs_rcvd = mvs + [_mk_mv("t-in", MovementType.TRANSFER_IN, 50, T0 + timedelta(hours=6), loc="ST-N01", transfer_ref="TRF-1")]
    bal2 = compute_transfer_conservation(mvs_rcvd, sku="OIL-001", scenario_id="test", business_cutoff=BC, knowledge_cutoff=BC)
    assert bal2[0].in_transit_qty == 0 and bal2[0].conserved is True

    # Over-receipt breaks conservation
    mvs_bad = mvs + [_mk_mv("t-in-bad", MovementType.TRANSFER_IN, 60, T0 + timedelta(hours=6), loc="ST-N01", transfer_ref="TRF-1")]
    bal3 = compute_transfer_conservation(mvs_bad, sku="OIL-001", scenario_id="test", business_cutoff=BC, knowledge_cutoff=BC)
    assert bal3[0].conserved is False and bal3[0].in_transit_qty == -10


def test_pit_no_future_leakage_and_scoped_fingerprint_independence():
    m_base = _mk_mv("open", MovementType.OPENING_BALANCE, 100, T0)
    m_future_ev = _mk_mv("fut-ev", MovementType.SUPPLIER_RECEIPT, 50, BC + timedelta(hours=1))
    m_late_know = _mk_mv("late-k", MovementType.SUPPLIER_RECEIPT, 25, T0 + timedelta(hours=2), avail=BC + timedelta(hours=1))
    m_other_sku = _mk_mv("other-sku", MovementType.SUPPLIER_RECEIPT, 999, T0, sku="SNK-004")

    s1 = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="test",
        business_cutoff=BC, knowledge_cutoff=BC,
        movements=[m_base, m_future_ev, m_late_know],
        world_version="w-test",
    )
    s2 = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="test",
        business_cutoff=BC, knowledge_cutoff=BC,
        movements=[m_other_sku, m_late_know, m_base, m_future_ev],  # reordered + unrelated SKU
        world_version="w-test",
    )
    assert s1.physical_stock == 100
    assert s1.evidence_fingerprint == s2.evidence_fingerprint
    assert s1.snapshot_id == s2.snapshot_id

    # Once knowledge advances, late-arriving correction appears with a new fingerprint
    s3 = build_snapshot(
        sku="OIL-001", location_id="ST-N01", scenario_id="test",
        business_cutoff=BC, knowledge_cutoff=BC + timedelta(hours=2),
        movements=[m_base, m_future_ev, m_late_know],
        world_version="w-test",
    )
    assert s3.physical_stock == 125
    assert s3.evidence_fingerprint != s1.evidence_fingerprint


def test_all_ten_inventory_scenarios_and_inv_s5_exact_fixture():
    packs = build_scenario_packs()
    assert sorted(packs.keys()) == [f"INV-S{i}" for i in range(10)]

    # Verify INV-S0..S9 deterministic calculations against expected balances
    for sid, p in packs.items():
        snap = build_snapshot(
            sku=p.sku,
            location_id=p.focus_location_id,
            scenario_id=sid,
            business_cutoff=p.business_cutoff,
            knowledge_cutoff=p.knowledge_cutoff,
            movements=p.movements,
            reservations=p.reservations,
            shipments=p.shipments,
            eta_revisions=p.eta_revisions,
            unavailable_stock=p.unavailable_stock,
            safety_stock=p.safety_stock,
            world_version="inv-pack-v1.0.0",
        )
        exp = p.expected
        if "physical_stock" in exp:
            assert snap.physical_stock == exp["physical_stock"], sid
        if "reserved_stock" in exp:
            assert snap.reserved_stock == exp["reserved_stock"], sid
        if "raw_atp" in exp:
            assert snap.raw_atp == exp["raw_atp"], sid
        if "usable_atp" in exp:
            assert snap.usable_atp == exp["usable_atp"], sid
        if "commercially_available" in exp:
            assert snap.commercially_available == exp["commercially_available"], sid
        if "inbound_3d" in exp:
            assert snap.confirmed_inbound_by_horizon["3d"] == exp["inbound_3d"], sid
        if "inbound_7d" in exp:
            assert snap.confirmed_inbound_by_horizon["7d"] == exp["inbound_7d"], sid
        if "inbound_14d" in exp:
            assert snap.confirmed_inbound_by_horizon["14d"] == exp["inbound_14d"], sid
        if "dq_status" in exp:
            assert str(snap.data_quality_status) == exp["dq_status"], sid
        if sid == "INV-S6":
            rec = reconcile_stock_balance(
                sku=p.sku, location_id=p.focus_location_id, scenario_id=sid,
                business_date=p.business_cutoff.date(), knowledge_cutoff=p.knowledge_cutoff,
                expected_stock=snap.physical_stock, observed_stock=p.observed_stock_override,
                world_version="inv-pack-v1.0.0",
            )
            assert rec.status == ReconciliationStatus.DISCREPANCY
            assert rec.difference == -7
        if sid == "INV-S7":
            tbal = compute_transfer_conservation(
                p.movements, sku=p.sku, scenario_id=sid,
                business_cutoff=p.business_cutoff, knowledge_cutoff=p.knowledge_cutoff,
            )
            assert tbal[0].in_transit_qty == 50 and tbal[0].conserved is True
            dest_snap = build_snapshot(
                sku=p.sku, location_id="ST-N01", scenario_id=sid,
                business_cutoff=p.business_cutoff, knowledge_cutoff=p.knowledge_cutoff,
                movements=p.movements,
                world_version="inv-pack-v1.0.0",
            )
            assert snap.physical_stock == 150
            assert dest_snap.physical_stock == 30
            assert snap.physical_stock + dest_snap.physical_stock + tbal[0].in_transit_qty == 230

    # Explicit INV-S5 acceptance fixture assertions
    s5 = packs["INV-S5"]
    f_constrained = evaluate_transfer_feasibility(
        current_commercially_available=90,
        demand_hold=85,
        demand_match=125,
        donor_spare=30,
        case_pack_units=10,
    )
    assert f_constrained.required_incremental == 35
    assert f_constrained.max_transferable == 30
    assert f_constrained.remaining_shortage == 5
    assert f_constrained.feasible is False

    f_alt = evaluate_transfer_feasibility(
        current_commercially_available=90,
        demand_hold=85,
        demand_match=125,
        donor_spare=40,
        case_pack_units=10,
    )
    assert f_alt.max_transferable == 40
    assert f_alt.remaining_shortage == 0
    assert f_alt.feasible is True
    assert s5.expected["remaining_shortage_constrained"] == 5
    assert s5.expected["remaining_shortage_feasible_alt"] == 0


def test_baseline_reconstruction_preserves_world_version_and_matches_diagnostics():
    assert world_version() == "w1-44d77103e6"
    world = generate()
    out = build_baseline_reconstruction(world)
    assert out.stats["sku_store_series"] == 60
    assert out.stats["stock_observations"] == 3360
    assert out.stats["transitions"] == 3300
    assert out.stats["positive_inferred_receipts"] == 331
    assert out.stats["negative_unexplained_differences"] == 0
    assert out.stats["zero_closing_stock_days"] == 0
    assert out.stats["total_inferred_receipt_units"] == 59616
    assert out.stats["total_sales_units"] == 67745
    assert out.stats["discrepancies"] == 0
    assert len(baseline_locations()) == 4
    assert all(lane.is_assumption for lane in baseline_transfer_lanes())

    # Negative unexplained diff is surfaced as DISCREPANCY (never hidden)
    bad = reconstruct_baseline_series(
        stock_rows=[
            {"sku": "OIL-001", "store_id": "ST-N01", "snapshot_date": date(2026, 11, 1), "on_hand": 50},
            {"sku": "OIL-001", "store_id": "ST-N01", "snapshot_date": date(2026, 11, 2), "on_hand": 30},
        ],
        sales_rows=[
            {"sku": "OIL-001", "store_id": "ST-N01", "sales_date": date(2026, 11, 1), "units": 5},
            {"sku": "OIL-001", "store_id": "ST-N01", "sales_date": date(2026, 11, 2), "units": 10},
        ],
        world_version="w-bad",
    )
    assert bad.stats["negative_unexplained_differences"] == 1
    assert bad.stats["discrepancies"] == 1
    assert bad.reconciliations[0].status == ReconciliationStatus.UNKNOWN_OPENING
    assert bad.reconciliations[1].status == ReconciliationStatus.DISCREPANCY
    assert bad.reconciliations[1].difference == -10
