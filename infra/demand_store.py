"""Read-only PostgreSQL extraction adapter for Phase 2C-1 demand datasets.

Uses a single `REPEATABLE READ` snapshot across `core.*` and `facts.*` tables.
Never modifies facts, recommendations, approvals, inventory, audit, or events.
Never contains forecasting or feature-engineering logic.
"""
from datetime import date
from typing import Any

from sqlalchemy import Engine, text


def extract_reference_demand_rows(
    engine: Engine,
    *,
    as_of_date: date | None = None,
    world_version: str | None = None,
) -> tuple[list[dict[str, Any]], str, date | None]:
    """Extract SKU-store-day demand rows from the accepted reference world.

    Returns (rows, world_version, resolved_as_of_date).
    Guarantees 1 row per (sku, store_id, business_date) — zero many-to-many multiplication.
    """
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
        if as_of_date is not None:
            max_date = as_of_date
        elif world_version is not None:
            max_date = conn.execute(
                text("SELECT MAX(sales_date) FROM facts.sales_daily WHERE world_version = :wv"),
                {"wv": world_version},
            ).scalar()
        else:
            max_date = conn.execute(text("SELECT MAX(sales_date) FROM facts.sales_daily")).scalar()
        if max_date is None:
            return [], world_version or "unknown", None

        if world_version is not None:
            resolved_wv = world_version
        else:
            resolved_wv = conn.execute(text(
                "SELECT world_version FROM facts.sales_daily "
                "WHERE sales_date <= :as_of ORDER BY sales_date DESC, sku, store_id LIMIT 1"
            ), {"as_of": max_date}).scalar()
            if resolved_wv is None:
                return [], "unknown", max_date

        # Aggregate competitor unit price per (sku, price_date) FIRST to prevent join multiplication
        rows = conn.execute(text("""
            WITH comp_min AS (
                SELECT cp.sku,
                       cp.price_date,
                       MIN(cp.price / NULLIF(cp.pack_size, 0)) AS competitor_min_unit_price
                FROM facts.competitor_price cp
                WHERE cp.price_date <= :as_of
                  AND cp.world_version = :wv
                GROUP BY cp.sku, cp.price_date
            )
            SELECT s.sku,
                   s.store_id,
                   s.sales_date AS business_date,
                   s.units AS units_sold,
                   st.on_hand AS closing_stock,
                   p.price AS shelf_price,
                   cm.competitor_min_unit_price,
                   s.source AS source_ref,
                   s.world_version
            FROM facts.sales_daily s
            LEFT JOIN facts.stock_snapshot st
              ON st.sku = s.sku AND st.store_id = s.store_id
             AND st.snapshot_date = s.sales_date AND st.world_version = s.world_version
            LEFT JOIN facts.our_price p
              ON p.sku = s.sku AND p.price_date = s.sales_date AND p.world_version = s.world_version
            LEFT JOIN comp_min cm
              ON cm.sku = s.sku AND cm.price_date = s.sales_date
            WHERE s.sales_date <= :as_of
              AND s.world_version = :wv
            ORDER BY s.sku, s.store_id, s.sales_date
        """), {"as_of": max_date, "wv": resolved_wv}).mappings().all()

    return [dict(r) for r in rows], str(resolved_wv), max_date
