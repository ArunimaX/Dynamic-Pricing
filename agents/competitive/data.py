"""gather: bounded read-only SQL the agent needs, always 'as of' a date (never peeks at the future).

Separates:
- `cycle_data_fingerprint`: full planning cycle provenance across all SKUs.
- `recommendation_evidence_fingerprint`: deterministic SKU-scoped evidence identity so
  changing one SKU never triggers spurious conflicts on unrelated SKUs.
"""
import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Any

from sqlalchemy import Connection, text


def latest_date(conn: Connection) -> date | None:
    return conn.execute(text("SELECT max(price_date) FROM facts.our_price")).scalar()


def _canonical_sha256(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_recommendation_evidence_fingerprint(
    *,
    product: Mapping[str, Any] | None,
    our_price_series: Sequence[Mapping[str, Any]],
    competitor_series: Mapping[str, Sequence[Mapping[str, Any]]] | Sequence[Mapping[str, Any]],
    sales_rows: Sequence[Mapping[str, Any]],
    sales_coverage: Mapping[str, Any] | None,
    store_count: int,
    window: Mapping[str, str],
    sales_window: Mapping[str, str],
    policy_sha256: str | None = None,
    engine_version: str | None = None,
    seed: int | None = None,
    assumptions: Mapping[str, Any] | None = None,
) -> str:
    """Canonical SHA-256 of decision-relevant inputs for ONE SKU.

    Row order independent; excludes volatile timestamps, generated IDs, narrative text,
    and unrelated SKUs.
    """
    norm_product = (
        {
            "sku": str(product["sku"]),
            "name": str(product["name"]),
            "category": str(product["category"]),
            "pack_size": str(product["pack_size"]),
            "unit": str(product["unit"]),
            "cost": str(product["cost"]),
            "is_kvi": bool(product["is_kvi"]),
        }
        if product is not None
        else None
    )
    norm_own = sorted(
        (
            {
                "price_date": r["price_date"].isoformat() if hasattr(r["price_date"], "isoformat") else str(r["price_date"]),
                "price": str(r["price"]),
            }
            for r in our_price_series
        ),
        key=lambda x: x["price_date"],
    )

    comp_flat: list[dict[str, Any]] = []
    if isinstance(competitor_series, Mapping):
        for cid, rows in competitor_series.items():
            for r in rows:
                comp_flat.append({
                    "competitor_id": str(r.get("competitor_id", cid)),
                    "price_date": r["price_date"].isoformat() if hasattr(r["price_date"], "isoformat") else str(r["price_date"]),
                    "price": str(r["price"]),
                    "pack_size": str(r["pack_size"]),
                    "on_promo": bool(r.get("on_promo", False)),
                })
    else:
        for r in competitor_series:
            comp_flat.append({
                "competitor_id": str(r["competitor_id"]),
                "price_date": r["price_date"].isoformat() if hasattr(r["price_date"], "isoformat") else str(r["price_date"]),
                "price": str(r["price"]),
                "pack_size": str(r["pack_size"]),
                "on_promo": bool(r.get("on_promo", False)),
            })
    comp_flat.sort(key=lambda x: (x["competitor_id"], x["price_date"], x["price"], x["pack_size"]))

    norm_sales = sorted(
        (
            {
                "store_id": str(r["store_id"]),
                "sales_date": r["sales_date"].isoformat() if hasattr(r["sales_date"], "isoformat") else str(r["sales_date"]),
                "units": int(r["units"]),
                "price": str(r["price"]),
            }
            for r in sales_rows
        ),
        key=lambda x: (x["store_id"], x["sales_date"]),
    )

    payload = {
        "product": norm_product,
        "our_price_series": norm_own,
        "competitor_series": comp_flat,
        "store_count": int(store_count),
        "sales_coverage": dict(sales_coverage) if sales_coverage is not None else None,
        "sales_rows": norm_sales,
        "window": {"from": str(window["from"]), "to": str(window["to"])},
        "sales_window": {"from": str(sales_window["from"]), "to": str(sales_window["to"])},
        "policy_sha256": policy_sha256,
        "engine_version": engine_version,
        "seed": seed,
        "assumptions": dict(assumptions) if assumptions is not None else None,
    }
    return _canonical_sha256(payload)


def _build_sales_coverage(
    sales_rows: Sequence[Mapping[str, Any]],
    store_count: int,
    sales_window_days: int,
) -> dict[str, Any]:
    row_count = len(sales_rows)
    distinct_days = len({r["sales_date"] for r in sales_rows})
    distinct_stores = len({r["store_id"] for r in sales_rows})
    total_units = sum(int(r["units"]) for r in sales_rows)
    expected_rows = store_count * sales_window_days
    complete = (
        store_count > 0
        and row_count == expected_rows
        and distinct_days == sales_window_days
        and distinct_stores == store_count
    )
    return {
        "row_count": row_count,
        "expected_rows": expected_rows,
        "distinct_days": distinct_days,
        "expected_days": sales_window_days,
        "distinct_stores": distinct_stores,
        "expected_stores": store_count,
        "total_units": total_units,
        "complete": complete,
    }


def gather(conn: Connection, as_of: date, lookback_days: int, sales_window_days: int) -> dict[str, Any]:
    """Bounded query count (5 queries total, never per-SKU).

    Preserves full dated own and competitor price histories and sales rows at the
    (sku, store_id, sales_date) fact grain for SKU-scoped evidence fingerprinting.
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
        SELECT competitor_id, sku, price_date, price, pack_size, on_promo
        FROM facts.competitor_price
        WHERE price_date BETWEEN :s AND :d
        ORDER BY sku, competitor_id, price_date"""), {"s": start, "d": as_of}).mappings().all()

    store_count = int(conn.execute(text("SELECT count(*) FROM core.store")).scalar() or 0)

    sales_daily = conn.execute(text("""
        SELECT sku, store_id, sales_date, units, price
        FROM facts.sales_daily
        WHERE sales_date BETWEEN :s AND :d
        ORDER BY sku, store_id, sales_date"""), {"s": sales_start, "d": as_of}).mappings().all()

    our_series: dict[str, list[dict[str, Any]]] = {}
    our_as_of: dict[str, Any] = {}
    for r in our_prices:
        d = dict(r)
        our_series.setdefault(r["sku"], []).append(d)
        if r["price_date"] == as_of:
            our_as_of[r["sku"]] = r["price"]

    comp_series: dict[tuple[str, str], list[dict[str, Any]]] = {}
    comp_by_sku: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for r in comp:
        d = dict(r)
        comp_series.setdefault((r["sku"], r["competitor_id"]), []).append(d)
        comp_by_sku.setdefault(r["sku"], {}).setdefault(r["competitor_id"], []).append(d)

    sales_by_sku: dict[str, list[dict[str, Any]]] = {}
    for r in sales_daily:
        sales_by_sku.setdefault(r["sku"], []).append(dict(r))

    expected_sales_rows = store_count * sales_window_days
    sales_coverage: dict[str, dict[str, Any]] = {}
    units_per_day: dict[str, float] = {}
    for sku, rows in sales_by_sku.items():
        cov = _build_sales_coverage(rows, store_count, sales_window_days)
        sales_coverage[sku] = cov
        if cov["complete"]:
            units_per_day[sku] = cov["total_units"] / sales_window_days

    enriched_products = []
    for p in products:
        pd = dict(p)
        pd["our_price"] = our_as_of.get(p["sku"])
        enriched_products.append(pd)

    window = {"from": start.isoformat(), "to": as_of.isoformat()}
    sales_window = {"from": sales_start.isoformat(), "to": as_of.isoformat()}
    world_version = enriched_products[0]["world_version"] if enriched_products else "unknown"
    cycle_fp = _canonical_sha256({
        "as_of": as_of.isoformat(),
        "lookback_days": lookback_days,
        "sales_window_days": sales_window_days,
        "world_version": world_version,
        "products": [dict(p) for p in products],
        "our_prices": [dict(r) for r in our_prices],
        "competitor_prices": [dict(r) for r in comp],
        "store_count": store_count,
        "sales_coverage": sales_coverage,
        "sales_rows": [dict(r) for r in sales_daily],
    })

    return {
        "products": enriched_products,
        "our_price_series": our_series,
        "competitor_series": comp_series,
        "competitor_by_sku": comp_by_sku,
        "sales_rows_by_sku": sales_by_sku,
        "units_per_day": units_per_day,
        "sales_coverage": sales_coverage,
        "store_count": store_count,
        "expected_sales_rows": expected_sales_rows,
        "lookback_days": lookback_days,
        "sales_window_days": sales_window_days,
        "window": window,
        "sales_window": sales_window,
        "world_version": world_version,
        "data_fingerprint": cycle_fp,
        "cycle_data_fingerprint": cycle_fp,
    }


def gather_sku_evidence(
    conn: Connection,
    sku: str,
    as_of: date,
    lookback_days: int,
    sales_window_days: int,
) -> dict[str, Any]:
    """Bounded single-SKU live evidence read for transactional approval revalidation."""
    start = as_of - timedelta(days=lookback_days - 1)
    sales_start = as_of - timedelta(days=sales_window_days - 1)

    product = conn.execute(text("""
        SELECT sku, name, category, pack_size, unit, cost, is_kvi, world_version
        FROM core.product WHERE sku = :sku"""), {"sku": sku}).mappings().first()

    our_prices = conn.execute(text("""
        SELECT sku, price_date, price
        FROM facts.our_price
        WHERE sku = :sku AND price_date BETWEEN :s AND :d
        ORDER BY price_date"""), {"sku": sku, "s": start, "d": as_of}).mappings().all()

    comp = conn.execute(text("""
        SELECT competitor_id, sku, price_date, price, pack_size, on_promo
        FROM facts.competitor_price
        WHERE sku = :sku AND price_date BETWEEN :s AND :d
        ORDER BY competitor_id, price_date"""), {"sku": sku, "s": start, "d": as_of}).mappings().all()

    store_count = int(conn.execute(text("SELECT count(*) FROM core.store")).scalar() or 0)

    sales_rows = conn.execute(text("""
        SELECT sku, store_id, sales_date, units, price
        FROM facts.sales_daily
        WHERE sku = :sku AND sales_date BETWEEN :s AND :d
        ORDER BY store_id, sales_date"""), {"sku": sku, "s": sales_start, "d": as_of}).mappings().all()

    comp_by_id: dict[str, list[dict[str, Any]]] = {}
    for r in comp:
        comp_by_id.setdefault(r["competitor_id"], []).append(dict(r))

    cov = _build_sales_coverage(sales_rows, store_count, sales_window_days)
    our_list = [dict(r) for r in our_prices]
    our_as_of = next((r["price"] for r in our_list if r["price_date"] == as_of), None)

    return {
        "product": dict(product) if product is not None else None,
        "our_price_as_of": our_as_of,
        "our_price_series": our_list,
        "competitor_series": comp_by_id,
        "store_count": store_count,
        "sales_rows": [dict(r) for r in sales_rows],
        "sales_coverage": cov,
        "window": {"from": start.isoformat(), "to": as_of.isoformat()},
        "sales_window": {"from": sales_start.isoformat(), "to": as_of.isoformat()},
    }
