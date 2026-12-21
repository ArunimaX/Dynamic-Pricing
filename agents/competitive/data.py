"""gather: bounded read-only SQL the agent needs, always 'as of' a date (never peeks at the future)."""
import hashlib
import json
from datetime import date, timedelta
from typing import Any

from sqlalchemy import Connection, text


def latest_date(conn: Connection) -> date | None:
    return conn.execute(text("SELECT max(price_date) FROM facts.our_price")).scalar()


def _fingerprint(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def gather(conn: Connection, as_of: date, lookback_days: int, sales_window_days: int) -> dict[str, Any]:
    """Bounded query count (5 queries total, never per-SKU).

    Preserves full dated own and competitor price histories and sales coverage counts
    at the (sku, store_id, sales_date) fact grain.
    """
    start = as_of - timedelta(days=lookback_days - 1)
    sales_start = as_of - timedelta(days=sales_window_days - 1)

    products = conn.execute(text("""
        SELECT p.sku, p.name, p.category, p.pack_size, p.unit, p.cost, p.is_kvi, p.world_version
        FROM core.product p
        ORDER BY p.sku""")).mappings().all()

    our_prices = conn.execute(text("""
        SELECT sku, price_date, price
        FROM facts.our_price
        WHERE price_date BETWEEN :s AND :d
        ORDER BY sku, price_date"""), {"s": start, "d": as_of}).mappings().all()

    comp = conn.execute(text("""
        SELECT competitor_id, sku, price_date, price, pack_size
        FROM facts.competitor_price
        WHERE price_date BETWEEN :s AND :d
        ORDER BY sku, competitor_id, price_date"""), {"s": start, "d": as_of}).mappings().all()

    store_count = int(conn.execute(text("SELECT count(*) FROM core.store")).scalar() or 0)

    sales = conn.execute(text("""
        SELECT sku,
               COUNT(*)::int AS row_count,
               COUNT(DISTINCT sales_date)::int AS distinct_days,
               COUNT(DISTINCT store_id)::int AS distinct_stores,
               COALESCE(SUM(units), 0)::int AS total_units
        FROM facts.sales_daily
        WHERE sales_date BETWEEN :s AND :d
        GROUP BY sku
        ORDER BY sku"""), {"s": sales_start, "d": as_of}).mappings().all()

    our_series: dict[str, list[dict[str, Any]]] = {}
    our_as_of: dict[str, Any] = {}
    for r in our_prices:
        d = dict(r)
        our_series.setdefault(r["sku"], []).append(d)
        if r["price_date"] == as_of:
            our_as_of[r["sku"]] = r["price"]

    comp_series: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in comp:
        comp_series.setdefault((r["sku"], r["competitor_id"]), []).append(dict(r))

    expected_sales_rows = store_count * sales_window_days
    sales_coverage: dict[str, dict[str, Any]] = {}
    units_per_day: dict[str, float] = {}
    for s in sales:
        row_count = int(s["row_count"])
        distinct_days = int(s["distinct_days"])
        distinct_stores = int(s["distinct_stores"])
        total_units = int(s["total_units"])
        complete = (
            store_count > 0
            and row_count == expected_sales_rows
            and distinct_days == sales_window_days
            and distinct_stores == store_count
        )
        sales_coverage[s["sku"]] = {
            "row_count": row_count,
            "expected_rows": expected_sales_rows,
            "distinct_days": distinct_days,
            "expected_days": sales_window_days,
            "distinct_stores": distinct_stores,
            "expected_stores": store_count,
            "total_units": total_units,
            "complete": complete,
        }
        if complete:
            units_per_day[s["sku"]] = total_units / sales_window_days

    enriched_products = []
    for p in products:
        pd = dict(p)
        pd["our_price"] = our_as_of.get(p["sku"])
        enriched_products.append(pd)

    world_version = enriched_products[0]["world_version"] if enriched_products else "unknown"
    fp = _fingerprint({
        "as_of": as_of.isoformat(),
        "lookback_days": lookback_days,
        "sales_window_days": sales_window_days,
        "world_version": world_version,
        "products": [dict(p) for p in products],
        "our_prices": [dict(r) for r in our_prices],
        "competitor_prices": [dict(r) for r in comp],
        "store_count": store_count,
        "sales_coverage": sales_coverage,
    })

    return {
        "products": enriched_products,
        "our_price_series": our_series,
        "competitor_series": comp_series,
        "units_per_day": units_per_day,
        "sales_coverage": sales_coverage,
        "store_count": store_count,
        "expected_sales_rows": expected_sales_rows,
        "window": {"from": start.isoformat(), "to": as_of.isoformat()},
        "sales_window": {"from": sales_start.isoformat(), "to": as_of.isoformat()},
        "world_version": world_version,
        "data_fingerprint": fp,
    }
