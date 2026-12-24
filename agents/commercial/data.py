"""PostgreSQL-backed evidence acquisition for the Commercial Decision Agent (Phase 2E-F, F07).

Rules:
- Never imports other agents or `mockworld`.
- Never uses unscoped `ORDER BY created_at DESC LIMIT 1`.
- Links commercial decisions strictly to scoped specialist recommendations in PostgreSQL.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import json
from uuid import UUID

from sqlalchemy import Connection, text


@dataclass(frozen=True)
class CommercialEvidence:
    found: bool
    sku: str
    category: str | None
    world_version: str
    scenario_id: str
    location_scope: str
    origin_date: date
    current_price: Decimal | None
    match_price: Decimal | None
    unit_cost: Decimal | None
    hold_demand: int | None
    match_demand: int | None
    available_inventory: int | None
    transfer_qty: int
    transfer_cost_low: Decimal | None
    transfer_cost_high: Decimal | None
    competitive_ref_id: UUID | None
    inventory_ref_id: UUID | None
    missing_reasons: tuple[str, ...]


def load_commercial_evidence(
    conn: Connection,
    *,
    sku: str,
    world_version: str,
    scenario_id: str = "baseline",
    origin_date: date,
    location_scope: str = "NATIONAL",
    competitive_ref_id: UUID | None = None,
    inventory_ref_id: UUID | None = None,
) -> CommercialEvidence:
    """Load scoped commercial decision evidence from PostgreSQL."""
    missing: list[str] = []

    prod = conn.execute(text("""
        SELECT sku, category, cost, is_kvi
        FROM core.product
        WHERE sku = :sku AND world_version = :wv
    """), {"sku": sku, "wv": world_version}).mappings().first()
    if prod is None:
        return CommercialEvidence(
            found=False, sku=sku, category=None, world_version=world_version,
            scenario_id=scenario_id, location_scope=location_scope, origin_date=origin_date,
            current_price=None, match_price=None, unit_cost=None,
            hold_demand=None, match_demand=None, available_inventory=None,
            transfer_qty=0, transfer_cost_low=None, transfer_cost_high=None,
            competitive_ref_id=None, inventory_ref_id=None,
            missing_reasons=(f"MISSING_PRODUCT:{sku}:{world_version}",),
        )

    unit_cost = Decimal(str(prod["cost"]))
    category = str(prod["category"])

    cur_price_val = conn.execute(text("""
        SELECT price FROM facts.our_price
        WHERE sku = :sku AND world_version = :wv AND price_date <= :od
        ORDER BY price_date DESC LIMIT 1
    """), {"sku": sku, "wv": world_version, "od": origin_date}).scalar()
    current_price = Decimal(str(cur_price_val)) if cur_price_val is not None else None
    if current_price is None:
        missing.append(f"MISSING_OUR_PRICE:{sku}")

    # Strictly scoped competitive recommendation lookup
    comp_row = None
    if competitive_ref_id is not None:
        comp_row = conn.execute(text("""
            SELECT id, proposal, scope, as_of_date, data_snapshot_id
            FROM recs.recommendation
            WHERE id = :cid AND scope->>'sku' = :sku
        """), {"cid": competitive_ref_id, "sku": sku}).mappings().first()
    else:
        comp_row = conn.execute(text("""
            SELECT id, proposal, scope, as_of_date, data_snapshot_id
            FROM recs.recommendation
            WHERE agent = 'competitive'
              AND scope->>'sku' = :sku
              AND data_snapshot_id = :wv
              AND as_of_date <= :od
            ORDER BY as_of_date DESC, created_at DESC, id
            LIMIT 1
        """), {"sku": sku, "wv": world_version, "od": origin_date}).mappings().first()

    match_price: Decimal | None = None
    resolved_comp_id: UUID | None = None
    if comp_row is not None:
        resolved_comp_id = UUID(str(comp_row["id"]))
        prop = comp_row["proposal"]
        if isinstance(prop, str):
            prop = json.loads(prop)
        if isinstance(prop, dict):
            np = prop.get("new_price") or prop.get("proposed_price")
            if np is not None:
                match_price = Decimal(str(np))

    if match_price is None:
        # Fallback to latest scoped competitor price observation
        cp_val = conn.execute(text("""
            SELECT price FROM facts.competitor_price
            WHERE sku = :sku AND world_version = :wv AND price_date <= :od
            ORDER BY price_date DESC, price ASC LIMIT 1
        """), {"sku": sku, "wv": world_version, "od": origin_date}).scalar()
        if cp_val is not None:
            match_price = Decimal(str(cp_val))
        else:
            missing.append(f"MISSING_COMPETITOR_PRICE:{sku}")

    # Strictly scoped inventory recommendation lookup
    inv_row = None
    if inventory_ref_id is not None:
        inv_row = conn.execute(text("""
            SELECT recommendation_id, proposed_qty, impact, destination_location_id
            FROM inventory.recommendation
            WHERE recommendation_id = :iid AND sku = :sku
              AND world_version = :wv AND scenario_id = :sc
        """), {"iid": inventory_ref_id, "sku": sku, "wv": world_version, "sc": scenario_id}).mappings().first()
    else:
        loc_filter = ""
        params = {"sku": sku, "wv": world_version, "sc": scenario_id, "od": origin_date}
        if location_scope != "NATIONAL":
            loc_filter = "AND destination_location_id = :loc"
            params["loc"] = location_scope
        inv_row = conn.execute(text(f"""
            SELECT recommendation_id, proposed_qty, impact, destination_location_id
            FROM inventory.recommendation
            WHERE sku = :sku AND world_version = :wv AND scenario_id = :sc
              AND origin_date <= :od {loc_filter}
            ORDER BY origin_date DESC, created_at DESC, recommendation_id
            LIMIT 1
        """), params).mappings().first()

    resolved_inv_id: UUID | None = None
    transfer_qty = 0
    transfer_cost_low: Decimal | None = None
    transfer_cost_high: Decimal | None = None
    if inv_row is not None:
        resolved_inv_id = UUID(str(inv_row["recommendation_id"]))
        transfer_qty = int(inv_row["proposed_qty"])
        imp = inv_row["impact"]
        if isinstance(imp, str):
            imp = json.loads(imp)
        if isinstance(imp, dict):
            lo = imp.get("estimated_transfer_cost_low")
            hi = imp.get("estimated_transfer_cost_high")
            if lo is not None:
                transfer_cost_low = Decimal(str(lo))
            if hi is not None:
                transfer_cost_high = Decimal(str(hi))

    # Scoped stock snapshot (national sum vs specific store)
    if location_scope == "NATIONAL":
        avail_val = conn.execute(text("""
            WITH latest AS (
                SELECT DISTINCT ON (store_id) store_id, on_hand
                FROM facts.stock_snapshot
                WHERE sku = :sku AND world_version = :wv AND snapshot_date <= :od
                ORDER BY store_id, snapshot_date DESC
            )
            SELECT COALESCE(SUM(on_hand), 0)::int FROM latest
        """), {"sku": sku, "wv": world_version, "od": origin_date}).scalar()
        available_inventory = int(avail_val) if avail_val is not None else None
    else:
        avail_val = conn.execute(text("""
            SELECT on_hand FROM facts.stock_snapshot
            WHERE sku = :sku AND store_id = :loc
              AND world_version = :wv AND snapshot_date <= :od
            ORDER BY snapshot_date DESC LIMIT 1
        """), {"sku": sku, "loc": location_scope, "wv": world_version, "od": origin_date}).scalar()
        available_inventory = int(avail_val) if avail_val is not None else None

    if available_inventory is None:
        missing.append(f"MISSING_INVENTORY:{sku}:{location_scope}")

    # Trailing 7-day demand evidence for hold_demand
    if location_scope == "NATIONAL":
        dem_val = conn.execute(text("""
            SELECT COALESCE(SUM(units), 0)::int
            FROM facts.sales_daily
            WHERE sku = :sku AND world_version = :wv
              AND sales_date BETWEEN :od - INTERVAL '6 days' AND :od
        """), {"sku": sku, "wv": world_version, "od": origin_date}).scalar()
    else:
        dem_val = conn.execute(text("""
            SELECT COALESCE(SUM(units), 0)::int
            FROM facts.sales_daily
            WHERE sku = :sku AND store_id = :loc AND world_version = :wv
              AND sales_date BETWEEN :od - INTERVAL '6 days' AND :od
        """), {"sku": sku, "loc": location_scope, "wv": world_version, "od": origin_date}).scalar()

    hold_demand = int(dem_val) if dem_val is not None else 0
    # Match demand conservatively estimated using same demand when no elasticity evidence exists
    match_demand = hold_demand

    found = (current_price is not None and match_price is not None and available_inventory is not None)
    return CommercialEvidence(
        found=found,
        sku=sku,
        category=category,
        world_version=world_version,
        scenario_id=scenario_id,
        location_scope=location_scope,
        origin_date=origin_date,
        current_price=current_price,
        match_price=match_price,
        unit_cost=unit_cost,
        hold_demand=hold_demand,
        match_demand=match_demand,
        available_inventory=available_inventory,
        transfer_qty=transfer_qty,
        transfer_cost_low=transfer_cost_low,
        transfer_cost_high=transfer_cost_high,
        competitive_ref_id=resolved_comp_id,
        inventory_ref_id=resolved_inv_id,
        missing_reasons=tuple(missing),
    )
