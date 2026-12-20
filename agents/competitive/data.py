"""gather: read-only SQL the agent needs, always 'as of' a date (never peeks at the future)."""
from datetime import date, timedelta
from typing import Any

from sqlalchemy import Connection, text


def latest_date(conn: Connection) -> date | None:
    return conn.execute(text("SELECT max(price_date) FROM facts.our_price")).scalar()


def gather(conn: Connection, as_of: date, lookback_days: int, sales_window_days: int) -> dict[str, Any]:
    start = as_of - timedelta(days=lookback_days - 1)
    sales_start = as_of - timedelta(days=sales_window_days - 1)

    products = conn.execute(text("""
        SELECT p.sku, p.name, p.category, p.pack_size, p.cost, p.is_kvi, p.world_version, o.price AS our_price
        FROM core.product p
        JOIN facts.our_price o ON o.sku = p.sku AND o.price_date = :d
        ORDER BY p.sku"""), {"d": as_of}).mappings().all()

    comp = conn.execute(text("""
        SELECT competitor_id, sku, price_date, price, pack_size, on_promo
        FROM facts.competitor_price
        WHERE price_date BETWEEN :s AND :d
        ORDER BY sku, competitor_id, price_date"""), {"s": start, "d": as_of}).mappings().all()

    sales = conn.execute(text("""
        SELECT sku, SUM(units)::float / :n AS units_per_day
        FROM facts.sales_daily
        WHERE sales_date BETWEEN :s AND :d
        GROUP BY sku"""), {"s": sales_start, "d": as_of, "n": sales_window_days}).mappings().all()

    series: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in comp:
        series.setdefault((r["sku"], r["competitor_id"]), []).append(dict(r))

    return {
        "products": [dict(p) for p in products],
        "competitor_series": series,
        "units_per_day": {s["sku"]: s["units_per_day"] for s in sales},
        "window": {"from": start.isoformat(), "to": as_of.isoformat()},
        "sales_window": {"from": sales_start.isoformat(), "to": as_of.isoformat()},
        "world_version": products[0]["world_version"] if products else "unknown",
    }
