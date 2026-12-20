"""Generate the v1 mock world as pandas DataFrames (deterministic: same seed => same data).

    python -m mockworld.generate      # writes CSVs to mockworld/output/ and prints row counts

Demand model (hidden truth): units ~ Poisson(base * store size * SKU popularity
* weekday factor * relative_price ** elasticity), where relative_price = our unit price /
cheapest competitor unit price. Observed sales are capped by stock on hand.
"""
import hashlib
import math
from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from mockworld import config as C

OUTPUT_DIR = Path(__file__).parent / "output"


def world_version() -> str:
    """Hash of the config + generator code: any change => new world version."""
    h = hashlib.sha256()
    for f in ("config.py", "generate.py"):
        h.update((Path(__file__).parent / f).read_bytes().replace(b"\r\n", b"\n"))
    return "w1-" + h.hexdigest()[:10]


def price_point(x: float) -> float:
    """Round to a retail price ending in 9p (nearest x.x9, e.g. 1.82 -> 1.79, 1.86 -> 1.89)."""
    return max(0.09, round(round(x + 0.01, 1) - 0.01, 2))


def generate(seed: int = C.SEED) -> dict[str, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    wv = world_version()
    days = [C.END_DATE - timedelta(days=C.HISTORY_DAYS - 1 - i) for i in range(C.HISTORY_DAYS)]
    label = {"source": C.SOURCE, "world_version": wv}

    product = pd.DataFrame(C.PRODUCTS, columns=["sku", "name", "category", "brand_tier",
                                                "pack_size", "unit", "cost", "is_kvi"])
    product["currency"] = "GBP"
    product = product.assign(**label)
    store = pd.DataFrame([s[:4] for s in C.STORES], columns=["store_id", "name", "region", "format"]).assign(**label)
    competitor = pd.DataFrame([c[:3] for c in C.COMPETITORS], columns=["competitor_id", "name", "type"]).assign(**label)

    # --- our prices: cost * (1 + category margin), rounded to a price point, stable over time
    our_base = {r.sku: price_point(r.cost * (1 + C.CATEGORY_MARGIN[r.category])) for r in product.itertuples()}
    our_price = pd.DataFrame([{"sku": s, "price_date": d, "price": p} for s, p in our_base.items() for d in days]).assign(**label)

    # --- competitor prices: our price * competitor ratio * SKU-specific noise, re-priced weekly
    comp_rows = []
    for comp_id, _, _, ratio in C.COMPETITORS:
        for r in product.itertuples():
            pack = C.COMPETITOR_PACK_OVERRIDES.get(r.sku, {}).get(comp_id, r.pack_size)
            sku_bias = rng.normal(0.0, 0.02)
            weekly_noise = rng.normal(0.0, 0.01, size=math.ceil(C.HISTORY_DAYS / 7))
            for i, d in enumerate(days):
                factor = ratio * (1 + sku_bias + weekly_noise[i // 7])
                on_promo = False
                for sh in C.SHOCKS:
                    if sh["competitor"] == comp_id and sh["sku"] == r.sku and i >= sh["start_day"]:
                        factor *= 1 + sh["change_pct"] / 100
                for pr in C.SHORT_PROMOS:
                    if pr["competitor"] == comp_id and pr["sku"] == r.sku and pr["start_day"] <= i < pr["start_day"] + pr["days"]:
                        factor *= 1 + pr["change_pct"] / 100
                        on_promo = True
                unit_equiv_price = our_base[r.sku] / r.pack_size * pack   # same unit price as ours
                comp_rows.append({"competitor_id": comp_id, "sku": r.sku, "price_date": d,
                                  "price": price_point(unit_equiv_price * factor),
                                  "pack_size": pack, "on_promo": on_promo})
    competitor_price = pd.DataFrame(comp_rows).assign(**label)

    # cheapest competitor unit price per sku/day -> our relative price index
    cp = competitor_price.assign(unit_price=competitor_price.price / competitor_price.pack_size)
    min_comp_unit = cp.groupby(["sku", "price_date"]).unit_price.min()

    # --- sales + stock, simulated day by day per SKU x store
    popularity = {s: float(rng.lognormal(0.0, 0.3)) for s in product.sku}
    sales_rows, stock_rows = [], []
    for st_id, _, _, _, size in C.STORES:
        for r in product.itertuples():
            base = C.BASE_DAILY_UNITS[r.category] * size * popularity[r.sku]
            on_hand = int(round(base * C.ORDER_UP_TO_DAYS))
            pipeline: list[tuple[int, int]] = []        # (arrival_day_index, qty)
            for i, d in enumerate(days):
                on_hand += sum(q for (a, q) in pipeline if a == i)
                pipeline = [(a, q) for (a, q) in pipeline if a > i]
                our_unit = our_base[r.sku] / r.pack_size
                rel = min(1.4, max(0.7, our_unit / float(min_comp_unit.loc[(r.sku, d)])))
                weekday = 1.25 if d.weekday() >= 5 else 1.0
                elasticity = C.TRUE_ELASTICITY[r.category] * (C.KVI_ELASTICITY_MULTIPLIER if r.is_kvi else 1.0)
                demand = rng.poisson(base * weekday * rel ** elasticity)
                units = int(min(demand, on_hand))
                on_hand -= units
                sales_rows.append({"sku": r.sku, "store_id": st_id, "sales_date": d,
                                   "units": units, "price": our_base[r.sku]})
                on_order = sum(q for (_, q) in pipeline)
                if on_hand + on_order < base * C.REORDER_POINT_DAYS:
                    qty = int(round(base * C.ORDER_UP_TO_DAYS)) - on_hand - on_order
                    pipeline.append((i + C.REPLENISH_LEAD_DAYS, qty))
                stock_rows.append({"sku": r.sku, "store_id": st_id, "snapshot_date": d, "on_hand": on_hand})
    sales_daily = pd.DataFrame(sales_rows).assign(**label)
    stock_snapshot = pd.DataFrame(stock_rows).assign(**label)

    return {"core.product": product, "core.store": store, "core.competitor": competitor,
            "facts.our_price": our_price, "facts.competitor_price": competitor_price,
            "facts.sales_daily": sales_daily, "facts.stock_snapshot": stock_snapshot}


def fingerprint(world: dict[str, pd.DataFrame]) -> str:
    """Content hash of the whole world, used by the determinism test."""
    h = hashlib.sha256()
    for name in sorted(world):
        h.update(name.encode())
        h.update(pd.util.hash_pandas_object(world[name], index=False).values.tobytes())
    return h.hexdigest()


def main() -> None:
    world = generate()
    OUTPUT_DIR.mkdir(exist_ok=True)
    for name, df in world.items():
        df.to_csv(OUTPUT_DIR / f"{name}.csv", index=False)
        print(f"{name:26s} {len(df):>7,d} rows")
    print(f"world_version={world_version()}  fingerprint={fingerprint(world)[:12]}")


if __name__ == "__main__":
    main()
