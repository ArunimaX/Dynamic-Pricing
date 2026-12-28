"""Separately versioned Phase 2A inventory scenario packs & baseline reconstructor.

Does NOT modify `mockworld/config.py` or `mockworld/generate.py`, so the original
competitive baseline (`world_version = w1-44d77103e6`) remains 100% preserved.

All scenario numbers, lane costs, lead times, and case packs are explicitly labelled
synthetic fixtures (`ASSUMPTION`), NOT production policy defaults.
"""
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from contracts.inventory import (
    EvidenceOrigin,
    InboundEtaRevision,
    InboundShipment,
    InboundStatus,
    InventoryLocation,
    LocationType,
    MovementType,
    ReservationStatus,
    StockMovement,
    StockReservation,
    TransferLane,
)
from engines.inventory import (
    ReconstructionOutput,
    deterministic_uuid,
    reconstruct_baseline_series,
)
from mockworld import config as C
from mockworld.generate import world_version

INVENTORY_PACK_VERSION = "inv-pack-v1.0.0"
FIXTURE_SOURCE = "mock-inventory-pack"
DEFAULT_CUTOFF = datetime(2026, 11, 29, 23, 59, 0, tzinfo=UTC)
DAY0 = date(2026, 11, 29)
DAY0_OPEN = datetime(2026, 11, 29, 0, 0, 0, tzinfo=UTC)


def baseline_locations(wv: str | None = None) -> list[InventoryLocation]:
    """Map existing core.store rows + 1 synthetic central distribution centre."""
    ver = wv or world_version()
    locs = [
        InventoryLocation(
            location_id=st_id,
            name=name,
            location_type=LocationType.STORE,
            region=region,
            store_id=st_id,
            source=C.SOURCE,
            world_version=ver,
            scenario_id="baseline",
        )
        for st_id, name, region, _, _ in C.STORES
    ]
    locs.append(InventoryLocation(
        location_id="WH-CENT01",
        name="Midlands Central Distribution Centre (synthetic)",
        location_type=LocationType.DISTRIBUTION_CENTRE,
        region="Midlands",
        store_id=None,
        source=FIXTURE_SOURCE,
        world_version=ver,
        scenario_id="baseline",
    ))
    return locs


def baseline_transfer_lanes(wv: str | None = None) -> list[TransferLane]:
    """Synthetic transfer lanes — every commercial parameter marked is_assumption=True."""
    ver = wv or world_version()
    specs = [
        ("LANE-WH-N01", "WH-CENT01", "ST-N01", 1, 500, 10, Decimal("0.1800"), "ASSUMPTION: DC->North 1d, 10-unit case"),
        ("LANE-WH-M01", "WH-CENT01", "ST-M01", 1, 500, 10, Decimal("0.1200"), "ASSUMPTION: DC->Midlands 1d, 10-unit case"),
        ("LANE-WH-S01", "WH-CENT01", "ST-S01", 2, 300, 10, Decimal("0.2200"), "ASSUMPTION: DC->South 2d, 10-unit case"),
        ("LANE-M01-N01", "ST-M01", "ST-N01", 1, 120, 10, Decimal("0.2500"), "ASSUMPTION: Midlands->North store transfer"),
        ("LANE-S01-N01", "ST-S01", "ST-N01", 2, 80, 10, Decimal("0.3200"), "ASSUMPTION: South->North store transfer"),
    ]
    return [
        TransferLane(
            lane_id=lid,
            origin_location_id=orig,
            destination_location_id=dest,
            lead_time_days=lt,
            max_capacity_units=cap,
            case_pack_units=cp,
            unit_transfer_cost=cost,
            currency="GBP",
            is_assumption=True,
            assumption_note=note,
            source=FIXTURE_SOURCE,
            world_version=ver,
            scenario_id="baseline",
        )
        for lid, orig, dest, lt, cap, cp, cost, note in specs
    ]


def build_baseline_reconstruction(world: dict[str, Any]) -> ReconstructionOutput:
    """Reconstruct identifiable baseline ledger + reconciliations from mockworld DataFrames."""
    wv = str(world["core.product"]["world_version"].iloc[0])
    stock_rows = world["facts.stock_snapshot"].to_dict(orient="records")
    sales_rows = world["facts.sales_daily"].to_dict(orient="records")
    return reconstruct_baseline_series(
        stock_rows=stock_rows,
        sales_rows=sales_rows,
        world_version=wv,
        scenario_id="baseline",
        source_system="baseline-reconstructor",
    )


@dataclass(frozen=True)
class ScenarioPack:
    scenario_id: str
    title: str
    description: str
    sku: str
    focus_location_id: str
    business_cutoff: datetime
    knowledge_cutoff: datetime
    unavailable_stock: int
    safety_stock: int
    movements: tuple[StockMovement, ...]
    reservations: tuple[StockReservation, ...]
    shipments: tuple[InboundShipment, ...]
    eta_revisions: tuple[InboundEtaRevision, ...]
    observed_stock_override: int | None
    expected: dict[str, Any]
    metadata: dict[str, Any]


def _mv(
    scenario_id: str,
    tag: str,
    sku: str,
    loc: str,
    mtype: MovementType,
    qty: int,
    ev_time: datetime,
    *,
    avail_at: datetime | None = None,
    transfer_ref: str | None = None,
    note: str | None = None,
    wv: str = INVENTORY_PACK_VERSION,
) -> StockMovement:
    ik = f"{scenario_id}:{tag}:{sku}:{loc}"
    return StockMovement(
        movement_id=deterministic_uuid("mv", ik),
        idempotency_key=ik,
        sku=sku,
        location_id=loc,
        business_date=ev_time.date(),
        event_time=ev_time,
        available_at=avail_at or ev_time,
        movement_type=mtype,
        quantity=qty,
        source_ref=f"{scenario_id}:{tag}",
        evidence_origin=EvidenceOrigin.SCENARIO_FIXTURE,
        transfer_ref=transfer_ref,
        note=note,
        source_system=FIXTURE_SOURCE,
        world_version=wv,
        scenario_id=scenario_id,
    )


def _res(
    scenario_id: str,
    tag: str,
    sku: str,
    loc: str,
    qty: int,
    created_at: datetime,
    *,
    expires_at: datetime | None = None,
    purpose: str = "click_and_collect",
    status: ReservationStatus = ReservationStatus.ACTIVE,
    released_at: datetime | None = None,
    consumed_at: datetime | None = None,
    wv: str = INVENTORY_PACK_VERSION,
) -> StockReservation:
    ik = f"{scenario_id}:res:{tag}"
    return StockReservation(
        reservation_id=deterministic_uuid("res", ik),
        idempotency_key=ik,
        sku=sku,
        location_id=loc,
        quantity=qty,
        created_at=created_at,
        available_at=created_at,
        expires_at=expires_at,
        released_at=released_at,
        released_available_at=released_at,
        consumed_at=consumed_at,
        consumed_available_at=consumed_at,
        purpose=purpose,
        source_ref=f"{scenario_id}:{tag}",
        status=status,
        source_system=FIXTURE_SOURCE,
        world_version=wv,
        scenario_id=scenario_id,
    )


def _sh(
    scenario_id: str,
    tag: str,
    sku: str,
    dest: str,
    ordered_qty: int,
    expected_qty: int,
    ordered_at: datetime,
    eta: datetime,
    status: InboundStatus,
    *,
    origin: str | None = None,
    received_qty: int = 0,
    actual_arrival: datetime | None = None,
    wv: str = INVENTORY_PACK_VERSION,
) -> InboundShipment:
    ik = f"{scenario_id}:sh:{tag}"
    return InboundShipment(
        shipment_id=deterministic_uuid("sh", ik),
        idempotency_key=ik,
        sku=sku,
        destination_location_id=dest,
        origin_location_id=origin,
        ordered_qty=ordered_qty,
        expected_qty=expected_qty,
        received_qty=received_qty,
        ordered_at=ordered_at,
        expected_arrival=eta,
        actual_arrival=actual_arrival,
        available_at=ordered_at,
        status=status,
        source_ref=f"{scenario_id}:{tag}",
        source_system=FIXTURE_SOURCE,
        world_version=wv,
        scenario_id=scenario_id,
    )


def build_scenario_packs() -> dict[str, ScenarioPack]:
    """Build all 10 deterministic synthetic Phase 2A inventory scenarios (INV-S0 .. INV-S9)."""
    t0 = DAY0_OPEN
    bc = DEFAULT_CUTOFF
    kc = DEFAULT_CUTOFF

    packs: list[ScenarioPack] = [
        ScenarioPack(
            scenario_id="INV-S0",
            title="Healthy stock",
            description="Store holds comfortable cover with low reservations and zero discrepancies.",
            sku="OIL-001",
            focus_location_id="ST-N01",
            business_cutoff=bc,
            knowledge_cutoff=kc,
            unavailable_stock=0,
            safety_stock=20,
            movements=(
                _mv("INV-S0", "open", "OIL-001", "ST-N01", MovementType.OPENING_BALANCE, 220, t0),
                _mv("INV-S0", "rcpt", "OIL-001", "ST-N01", MovementType.SUPPLIER_RECEIPT, 40, t0 + timedelta(hours=6)),
                _mv("INV-S0", "sale", "OIL-001", "ST-N01", MovementType.SALE, -18, t0 + timedelta(hours=18)),
            ),
            reservations=(
                _res("INV-S0", "r1", "OIL-001", "ST-N01", 12, t0 + timedelta(hours=9), expires_at=bc + timedelta(days=2)),
            ),
            shipments=(),
            eta_revisions=(),
            observed_stock_override=242,
            expected={"physical_stock": 242, "reserved_stock": 12, "raw_atp": 230, "usable_atp": 230, "commercially_available": 210, "dq_status": "OK"},
            metadata={"category": "healthy"},
        ),
        ScenarioPack(
            scenario_id="INV-S1",
            title="Regional shortage",
            description="North store drops below safety stock while no inbound arrives inside 3 days.",
            sku="OIL-002",
            focus_location_id="ST-N01",
            business_cutoff=bc,
            knowledge_cutoff=kc,
            unavailable_stock=5,
            safety_stock=25,
            movements=(
                _mv("INV-S1", "open", "OIL-002", "ST-N01", MovementType.OPENING_BALANCE, 40, t0),
                _mv("INV-S1", "sale", "OIL-002", "ST-N01", MovementType.SALE, -22, t0 + timedelta(hours=17)),
            ),
            reservations=(
                _res("INV-S1", "r1", "OIL-002", "ST-N01", 6, t0 + timedelta(hours=10)),
            ),
            shipments=(
                _sh("INV-S1", "late", "OIL-002", "ST-N01", 80, 80, t0 - timedelta(days=1), bc + timedelta(days=6), InboundStatus.CONFIRMED),
            ),
            eta_revisions=(),
            observed_stock_override=18,
            expected={"physical_stock": 18, "reserved_stock": 6, "unavailable_stock": 5, "raw_atp": 7, "usable_atp": 7, "commercially_available": 0, "inbound_3d": 0, "inbound_7d": 80},
            metadata={"category": "shortage"},
        ),
        ScenarioPack(
            scenario_id="INV-S2",
            title="Warehouse surplus",
            description="Central DC holds ample uncommitted surplus suitable for future Phase 2B allocation analysis.",
            sku="SNK-004",
            focus_location_id="WH-CENT01",
            business_cutoff=bc,
            knowledge_cutoff=kc,
            unavailable_stock=10,
            safety_stock=50,
            movements=(
                _mv("INV-S2", "open", "SNK-004", "WH-CENT01", MovementType.OPENING_BALANCE, 600, t0),
                _mv("INV-S2", "rcpt", "SNK-004", "WH-CENT01", MovementType.SUPPLIER_RECEIPT, 200, t0 + timedelta(hours=7)),
                _mv("INV-S2", "tout", "SNK-004", "WH-CENT01", MovementType.TRANSFER_OUT, -80, t0 + timedelta(hours=10), transfer_ref="TRF-S2-01"),
                _mv("INV-S2", "tin", "SNK-004", "ST-M01", MovementType.TRANSFER_IN, 80, t0 + timedelta(hours=16), transfer_ref="TRF-S2-01"),
            ),
            reservations=(),
            shipments=(),
            eta_revisions=(),
            observed_stock_override=720,
            expected={"physical_stock": 720, "reserved_stock": 0, "unavailable_stock": 10, "raw_atp": 710, "usable_atp": 710, "commercially_available": 660, "in_transit_out": 0},
            metadata={"category": "surplus"},
        ),
        ScenarioPack(
            scenario_id="INV-S3",
            title="Delayed supplier shipment",
            description="Confirmed inbound is later revised to DELAYED and excluded from committed horizon supply.",
            sku="OIL-004",
            focus_location_id="ST-N01",
            business_cutoff=bc,
            knowledge_cutoff=kc,
            unavailable_stock=0,
            safety_stock=15,
            movements=(
                _mv("INV-S3", "open", "OIL-004", "ST-N01", MovementType.OPENING_BALANCE, 50, t0),
                _mv("INV-S3", "sale", "OIL-004", "ST-N01", MovementType.SALE, -20, t0 + timedelta(hours=18)),
            ),
            reservations=(),
            shipments=(
                sh_s3 := _sh("INV-S3", "po1", "OIL-004", "ST-N01", 100, 100, t0 - timedelta(days=3), bc + timedelta(days=2), InboundStatus.CONFIRMED),
            ),
            eta_revisions=(
                InboundEtaRevision(
                    revision_id=deterministic_uuid("etarev", "INV-S3:po1:delay"),
                    shipment_id=sh_s3.shipment_id,
                    expected_arrival=bc + timedelta(days=9),
                    expected_qty=100,
                    received_qty=0,
                    status=InboundStatus.DELAYED,
                    effective_at=t0 + timedelta(hours=12),
                    available_at=t0 + timedelta(hours=13),
                    reason="supplier haulage delay",
                    source_ref="INV-S3:delay-notice",
                ),
            ),
            observed_stock_override=30,
            expected={"physical_stock": 30, "raw_atp": 30, "commercially_available": 15, "inbound_3d": 0, "inbound_7d": 0, "inbound_14d": 0, "dq_status": "WARNING"},
            metadata={"category": "delayed_inbound"},
        ),
        ScenarioPack(
            scenario_id="INV-S4",
            title="Excess active reservations",
            description="Active reservations exceed physical stock; raw_atp stays negative while usable_atp clamps to 0.",
            sku="SNK-006",
            focus_location_id="ST-N01",
            business_cutoff=bc,
            knowledge_cutoff=kc,
            unavailable_stock=5,
            safety_stock=10,
            movements=(
                _mv("INV-S4", "open", "SNK-006", "ST-N01", MovementType.OPENING_BALANCE, 30, t0),
            ),
            reservations=(
                _res("INV-S4", "r1", "SNK-006", "ST-N01", 25, t0 + timedelta(hours=8)),
                _res("INV-S4", "r2", "SNK-006", "ST-N01", 20, t0 + timedelta(hours=9)),
            ),
            shipments=(),
            eta_revisions=(),
            observed_stock_override=30,
            expected={"physical_stock": 30, "reserved_stock": 45, "unavailable_stock": 5, "raw_atp": -20, "usable_atp": 0, "commercially_available": 0, "dq_status": "WARNING"},
            metadata={"category": "overcommitted"},
        ),
        ScenarioPack(
            scenario_id="INV-S5",
            title="Competitor undercut with thin stock",
            description=(
                "Explicit Phase 2A acceptance fixture: North physical 120, reserved 20, unavailable 0, safety 10 -> "
                "ATP 100, commercially available 90. HOLD demand 85, MATCH demand 125 -> required incremental 35. "
                "Donor spare 30 with case pack 10 -> remaining shortage 5. Post-horizon shipment excluded. "
                "Separate feasible alternative donor spare 40 represented independently."
            ),
            sku="SNK-004",
            focus_location_id="ST-N01",
            business_cutoff=bc,
            knowledge_cutoff=kc,
            unavailable_stock=0,
            safety_stock=10,
            movements=(
                _mv("INV-S5", "open-n", "SNK-004", "ST-N01", MovementType.OPENING_BALANCE, 120, t0),
                _mv("INV-S5", "open-m", "SNK-004", "ST-M01", MovementType.OPENING_BALANCE, 30, t0),
                _mv("INV-S5", "open-wh", "SNK-004", "WH-CENT01", MovementType.OPENING_BALANCE, 40, t0),
            ),
            reservations=(
                _res("INV-S5", "r-north", "SNK-004", "ST-N01", 20, t0 + timedelta(hours=8), expires_at=bc + timedelta(days=3)),
            ),
            shipments=(
                _sh("INV-S5", "post-horizon", "SNK-004", "ST-N01", 100, 100, t0 - timedelta(days=1), bc + timedelta(days=20), InboundStatus.CONFIRMED),
            ),
            eta_revisions=(),
            observed_stock_override=120,
            expected={
                "physical_stock": 120,
                "reserved_stock": 20,
                "unavailable_stock": 0,
                "safety_stock": 10,
                "raw_atp": 100,
                "usable_atp": 100,
                "commercially_available": 90,
                "inbound_7d": 0,
                "inbound_14d": 0,
                "demand_hold": 85,
                "demand_match": 125,
                "required_incremental": 35,
                "donor_spare_constrained": 30,
                "case_pack_units": 10,
                "remaining_shortage_constrained": 5,
                "donor_spare_feasible_alt": 40,
                "remaining_shortage_feasible_alt": 0,
            },
            metadata={"category": "thin_stock_undercut", "fixture_only": True},
        ),
        ScenarioPack(
            scenario_id="INV-S6",
            title="Reconciliation discrepancy",
            description="Observed physical count differs from ledger balance; never silently adjusted.",
            sku="OIL-007",
            focus_location_id="ST-N01",
            business_cutoff=bc,
            knowledge_cutoff=kc,
            unavailable_stock=0,
            safety_stock=10,
            movements=(
                _mv("INV-S6", "open", "OIL-007", "ST-N01", MovementType.OPENING_BALANCE, 100, t0),
                _mv("INV-S6", "sale", "OIL-007", "ST-N01", MovementType.SALE, -15, t0 + timedelta(hours=18)),
            ),
            reservations=(),
            shipments=(),
            eta_revisions=(),
            observed_stock_override=78,
            expected={"physical_stock": 85, "observed_stock": 78, "difference": -7, "reconciliation_status": "DISCREPANCY"},
            metadata={"category": "reconciliation_error"},
        ),
        ScenarioPack(
            scenario_id="INV-S7",
            title="In-transit transfer",
            description="50 units dispatched from WH-CENT01 to ST-N01, not yet received at cutoff (conservation preserved).",
            sku="SNK-001",
            focus_location_id="WH-CENT01",
            business_cutoff=bc,
            knowledge_cutoff=kc,
            unavailable_stock=0,
            safety_stock=10,
            movements=(
                _mv("INV-S7", "open-wh", "SNK-001", "WH-CENT01", MovementType.OPENING_BALANCE, 200, t0),
                _mv("INV-S7", "open-n", "SNK-001", "ST-N01", MovementType.OPENING_BALANCE, 30, t0),
                _mv("INV-S7", "dispatch", "SNK-001", "WH-CENT01", MovementType.TRANSFER_OUT, -50, t0 + timedelta(hours=10), transfer_ref="TRF-S7-01"),
            ),
            reservations=(),
            shipments=(),
            eta_revisions=(),
            observed_stock_override=150,
            expected={"origin_physical": 150, "destination_physical": 30, "in_transit_qty": 50, "network_total": 230, "conserved": True},
            metadata={"category": "in_transit_transfer", "transfer_ref": "TRF-S7-01"},
        ),
        ScenarioPack(
            scenario_id="INV-S8",
            title="Demand spike",
            description="High single-day sales drive store stock down to zero without going negative.",
            sku="SNK-008",
            focus_location_id="ST-S01",
            business_cutoff=bc,
            knowledge_cutoff=kc,
            unavailable_stock=0,
            safety_stock=15,
            movements=(
                _mv("INV-S8", "open", "SNK-008", "ST-S01", MovementType.OPENING_BALANCE, 90, t0),
                _mv("INV-S8", "spike-sale", "SNK-008", "ST-S01", MovementType.SALE, -90, t0 + timedelta(hours=19)),
            ),
            reservations=(),
            shipments=(),
            eta_revisions=(),
            observed_stock_override=0,
            expected={"physical_stock": 0, "raw_atp": 0, "usable_atp": 0, "commercially_available": 0},
            metadata={"category": "demand_spike"},
        ),
        ScenarioPack(
            scenario_id="INV-S9",
            title="Perishable overstock",
            description="Excess balance plus recorded WASTE and SHRINKAGE movements.",
            sku="SNK-009",
            focus_location_id="ST-M01",
            business_cutoff=bc,
            knowledge_cutoff=kc,
            unavailable_stock=20,
            safety_stock=15,
            movements=(
                _mv("INV-S9", "open", "SNK-009", "ST-M01", MovementType.OPENING_BALANCE, 350, t0),
                _mv("INV-S9", "sale", "SNK-009", "ST-M01", MovementType.SALE, -15, t0 + timedelta(hours=16)),
                _mv("INV-S9", "waste", "SNK-009", "ST-M01", MovementType.WASTE, -12, t0 + timedelta(hours=18), note="expired batch"),
                _mv("INV-S9", "shrink", "SNK-009", "ST-M01", MovementType.SHRINKAGE, -3, t0 + timedelta(hours=19), note="damaged shelf stock"),
            ),
            reservations=(),
            shipments=(),
            eta_revisions=(),
            observed_stock_override=320,
            expected={"physical_stock": 320, "unavailable_stock": 20, "raw_atp": 300, "usable_atp": 300, "commercially_available": 285},
            metadata={"category": "perishable_overstock"},
        ),
    ]
    return {p.scenario_id: p for p in packs}
