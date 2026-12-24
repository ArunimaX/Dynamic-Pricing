"""PostgreSQL-backed evidence acquisition for the Inventory Allocation Agent (Phase 2E-F, F06).

Rules:
- Never imports other agents or `mockworld`.
- Never invents stock or demand when authoritative rows are missing.
- Distinguishes explicit missing-evidence outcomes from valid zero stock.
"""
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
import math

from sqlalchemy import Connection, text

from contracts.inventory_recommendations import DonorLocationState, RecipientDemandState


@dataclass(frozen=True)
class AllocationEvidence:
    found: bool
    sku: str
    world_version: str
    scenario_id: str
    origin_date: date
    unit_cost: Decimal | None
    current_price: Decimal | None
    unit_contribution_margin: Decimal | None
    case_pack_qty: int
    donors: list[DonorLocationState]
    recipients: list[RecipientDemandState]
    missing_reasons: tuple[str, ...]


def _resolve_location_stock(
    conn: Connection,
    *,
    sku: str,
    location_id: str,
    world_version: str,
    scenario_id: str,
    origin_date: date,
) -> tuple[int | None, int]:
    """Return (physical_stock_or_none, reserved_plus_committed_qty)."""
    mv_row = conn.execute(text("""
        SELECT COUNT(*)::int AS cnt, COALESCE(SUM(quantity), 0)::int AS bal
        FROM inventory.stock_movement
        WHERE world_version = :wv AND scenario_id = :sc
          AND sku = :sku AND location_id = :loc
          AND business_date <= :od
    """), {
        "wv": world_version, "sc": scenario_id,
        "sku": sku, "loc": location_id, "od": origin_date,
    }).mappings().one()

    if int(mv_row["cnt"]) > 0:
        physical: int | None = int(mv_row["bal"])
    else:
        snap = conn.execute(text("""
            SELECT on_hand FROM facts.stock_snapshot
            WHERE sku = :sku AND store_id = :loc
              AND world_version = :wv AND snapshot_date <= :od
            ORDER BY snapshot_date DESC LIMIT 1
        """), {
            "sku": sku, "loc": location_id,
            "wv": world_version, "od": origin_date,
        }).scalar()
        physical = int(snap) if snap is not None else None

    reserved = int(conn.execute(text("""
        SELECT COALESCE(SUM(quantity), 0)
        FROM inventory.reservation
        WHERE world_version = :wv AND scenario_id = :sc
          AND sku = :sku AND location_id = :loc
          AND status = 'ACTIVE'
    """), {
        "wv": world_version, "sc": scenario_id,
        "sku": sku, "loc": location_id,
    }).scalar_one())

    committed_out = int(conn.execute(text("""
        SELECT COALESCE(SUM(committed_qty), 0)
        FROM inventory.planning_commitment
        WHERE world_version = :wv AND scenario_id = :sc
          AND sku = :sku AND source_location_id = :loc
          AND status = 'ACTIVE'
    """), {
        "wv": world_version, "sc": scenario_id,
        "sku": sku, "loc": location_id,
    }).scalar_one())

    return physical, reserved + committed_out


def _resolve_trailing_demand(
    conn: Connection,
    *,
    sku: str,
    store_id: str,
    world_version: str,
    origin_date: date,
    lookback_days: int = 7,
) -> int | None:
    start = origin_date - timedelta(days=lookback_days - 1)
    rows = conn.execute(text("""
        SELECT COALESCE(SUM(units), 0)::int AS tot, COUNT(*)::int AS days
        FROM facts.sales_daily
        WHERE sku = :sku AND store_id = :loc
          AND world_version = :wv
          AND sales_date BETWEEN :start AND :od
    """), {
        "sku": sku, "loc": store_id, "wv": world_version,
        "start": start, "od": origin_date,
    }).mappings().one()
    if int(rows["days"]) == 0:
        return None
    # Deterministic horizon-matching ceil(sum / days * lookback_days)
    avg = int(rows["tot"]) / int(rows["days"])
    return max(0, int(math.ceil(avg * lookback_days)))


def load_allocation_evidence(
    conn: Connection,
    *,
    sku: str,
    world_version: str,
    scenario_id: str = "baseline",
    origin_date: date,
    donor_location_ids: list[str] | None = None,
    recipient_location_ids: list[str] | None = None,
    safety_stock: int = 0,
    case_pack_qty: int = 1,
    default_scenario_demand: int | None = None,
) -> AllocationEvidence:
    """Load real inventory allocation evidence from PostgreSQL (no hardcoded defaults)."""
    missing: list[str] = []
    prod = conn.execute(text("""
        SELECT sku, cost FROM core.product
        WHERE sku = :sku AND world_version = :wv
    """), {"sku": sku, "wv": world_version}).mappings().first()
    if prod is None:
        return AllocationEvidence(
            found=False, sku=sku, world_version=world_version, scenario_id=scenario_id,
            origin_date=origin_date, unit_cost=None, current_price=None,
            unit_contribution_margin=None, case_pack_qty=case_pack_qty,
            donors=[], recipients=[], missing_reasons=(f"MISSING_PRODUCT:{sku}:{world_version}",),
        )
    unit_cost = Decimal(str(prod["cost"]))
    price_val = conn.execute(text("""
        SELECT price FROM facts.our_price
        WHERE sku = :sku AND world_version = :wv AND price_date <= :od
        ORDER BY price_date DESC LIMIT 1
    """), {"sku": sku, "wv": world_version, "od": origin_date}).scalar()
    current_price = Decimal(str(price_val)) if price_val is not None else None
    unit_margin = (current_price - unit_cost) if current_price is not None else None
    if current_price is None:
        missing.append(f"MISSING_PRICE:{sku}:{origin_date.isoformat()}")

    # Resolve candidate locations from inventory.location (falling back to core.store)
    loc_rows = conn.execute(text("""
        SELECT location_id, location_type
        FROM inventory.location
        WHERE world_version = :wv AND scenario_id = :sc AND is_active = true
        ORDER BY location_id
    """), {"wv": world_version, "sc": scenario_id}).mappings().all()
    if not loc_rows:
        loc_rows = conn.execute(text("""
            SELECT store_id AS location_id, 'STORE' AS location_type
            FROM core.store
            WHERE world_version = :wv
            ORDER BY store_id
        """), {"wv": world_version}).mappings().all()

    all_loc_ids = [str(r["location_id"]) for r in loc_rows]
    wh_ids = [str(r["location_id"]) for r in loc_rows if r["location_type"] in ("WAREHOUSE", "DISTRIBUTION_CENTRE")]
    store_ids = [str(r["location_id"]) for r in loc_rows if r["location_type"] == "STORE"]

    target_donors = donor_location_ids if donor_location_ids is not None else (wh_ids or all_loc_ids)
    target_recipients = recipient_location_ids if recipient_location_ids is not None else (store_ids or all_loc_ids)

    # Transfer lane lookup (origin -> destination)
    lane_rows = conn.execute(text("""
        SELECT origin_location_id, destination_location_id, unit_transfer_cost,
               max_capacity_units, case_pack_units
        FROM inventory.transfer_lane
        WHERE world_version = :wv AND scenario_id = :sc AND is_active = true
    """), {"wv": world_version, "sc": scenario_id}).mappings().all()
    lane_by_origin: dict[str, dict] = {}
    for lr in lane_rows:
        oid = str(lr["origin_location_id"])
        if oid not in lane_by_origin:
            lane_by_origin[oid] = dict(lr)

    donors: list[DonorLocationState] = []
    for d_id in target_donors:
        phys, res = _resolve_location_stock(
            conn, sku=sku, location_id=d_id,
            world_version=world_version, scenario_id=scenario_id, origin_date=origin_date,
        )
        if phys is None:
            missing.append(f"MISSING_DONOR_STOCK:{d_id}")
            continue
        lane = lane_by_origin.get(d_id)
        t_cost = Decimal(str(lane["unit_transfer_cost"])) if lane is not None else None
        donors.append(DonorLocationState(
            location_id=d_id,
            physical_stock=phys,
            reserved_stock=res,
            safety_stock=safety_stock,
            transfer_cost_per_unit_low=t_cost,
            transfer_cost_per_unit_high=t_cost,
        ))

    recipients: list[RecipientDemandState] = []
    for r_id in target_recipients:
        phys, res = _resolve_location_stock(
            conn, sku=sku, location_id=r_id,
            world_version=world_version, scenario_id=scenario_id, origin_date=origin_date,
        )
        if phys is None:
            missing.append(f"MISSING_RECIPIENT_STOCK:{r_id}")
            continue
        dem = default_scenario_demand
        if dem is None:
            dem = _resolve_trailing_demand(
                conn, sku=sku, store_id=r_id, world_version=world_version, origin_date=origin_date
            )
        if dem is None:
            missing.append(f"MISSING_DEMAND:{r_id}")
            continue
        recipients.append(RecipientDemandState(
            location_id=r_id,
            physical_stock=phys,
            reserved_stock=res,
            safety_stock=safety_stock,
            scenario_demand=dem,
            unit_contribution_margin=unit_margin if unit_margin is not None else Decimal("0.00"),
        ))

    found = bool(recipients)
    return AllocationEvidence(
        found=found,
        sku=sku,
        world_version=world_version,
        scenario_id=scenario_id,
        origin_date=origin_date,
        unit_cost=unit_cost,
        current_price=current_price,
        unit_contribution_margin=unit_margin,
        case_pack_qty=case_pack_qty,
        donors=donors,
        recipients=recipients,
        missing_reasons=tuple(missing),
    )
