"""Independent deterministic 730-day synthetic demand evaluation world (Phase 2C-1).

Engineering assumption: separate from the accepted 56-day reference world (`w1-44d77103e6`).
Generates operational observations and isolated hidden ground truth separately so the
operational feature pipeline can NEVER access latent demand, lost sales, or true elasticities.
"""
from datetime import date, timedelta
from decimal import Decimal
import hashlib
from typing import Any

import numpy as np
import pandas as pd

from mockworld import config as ref_cfg

EVAL_WORLD_PREFIX = "eval-demand-v1"


def _series_rng(seed: int, sku: str, store_id: str) -> np.random.Generator:
    digest = hashlib.sha256(f"{seed}:{sku}:{store_id}".encode("utf-8")).digest()
    stream_seed = int.from_bytes(digest[:8], "big")
    return np.random.default_rng(stream_seed)


def generate_evaluation_world(
    *,
    seed: int = 42,
    days: int = 730,
    start_date: date = date(2025, 1, 1),
) -> tuple[list[dict[str, Any]], pd.DataFrame, str]:
    """Generate (observable_rows, hidden_truth_df, world_version).

    - Default panel: 20 products x 3 stores x 730 days = 43,800 observations.
    - `observable_rows` contains ONLY legitimately observable operational inputs.
    - `hidden_truth_df` is isolated for evaluation ONLY (latent_demand, lost_demand, true_censored).
    """
    if days < 1:
        raise ValueError("days must be >= 1")
    world_version = f"{EVAL_WORLD_PREFIX}-s{seed}-d{days}"
    observable: list[dict[str, Any]] = []
    truth_rows: list[dict[str, Any]] = []

    for sku, _name, category, _tier, pack_size, _unit, cost, is_kvi in ref_cfg.PRODUCTS:
        base_cat = ref_cfg.BASE_DAILY_UNITS[category]
        margin = ref_cfg.CATEGORY_MARGIN[category]
        base_price = round(cost / (1.0 - margin), 2)
        elast = ref_cfg.TRUE_ELASTICITY[category] * (ref_cfg.KVI_ELASTICITY_MULTIPLIER if is_kvi else 1.0)
        is_intermittent = sku in ("OIL-005", "OIL-008", "SNK-005")

        for store_id, _sname, _region, _fmt, store_mult in ref_cfg.STORES:
            rng = _series_rng(seed, sku, store_id)
            pop_mult = float(rng.uniform(0.65, 1.45))
            on_hand = int(max(10, round(base_cat * store_mult * pop_mult * 6)))
            pending_arrivals: dict[int, int] = {}

            for i in range(days):
                d = start_date + timedelta(days=i)
                # Receive scheduled replenishment
                if i in pending_arrivals:
                    on_hand += pending_arrivals.pop(i)

                # Seasonality + weekday/weekend + mild trend
                season = 1.0 + 0.18 * np.sin(2.0 * np.pi * i / 365.0)
                dow = d.weekday()
                dow_mult = 1.25 if dow >= 5 else (0.92 if dow == 0 else 1.0)
                trend = 1.0 + 0.08 * (i / max(1, days - 1))

                # Controlled own-price variation & promotion activity
                is_promo = bool(rng.random() < 0.06)
                price_mult = 0.90 if is_promo else float(rng.choice([0.96, 1.0, 1.0, 1.0, 1.04]))
                shelf_price = Decimal(str(max(0.09, round(base_price * price_mult, 2))))
                comp_ratio = float(rng.uniform(0.92, 1.06))
                comp_unit_price = Decimal(str(max(0.05, round(float(shelf_price) / pack_size * comp_ratio, 4))))

                lam = base_cat * store_mult * pop_mult * season * dow_mult * trend * (price_mult ** elast)
                if is_intermittent:
                    latent = int(rng.poisson(max(0.1, lam * 0.25))) if rng.random() < 0.30 else 0
                else:
                    latent = int(rng.poisson(max(0.2, lam)))

                # Occasional temporary demand spike
                if rng.random() < 0.015:
                    latent += int(rng.integers(5, 25))

                sold = min(latent, on_hand)
                lost = latent - sold
                on_hand = max(0, on_hand - sold)

                # Replenishment policy with occasional supplier delay
                rop = int(max(5, round(base_cat * store_mult * pop_mult * ref_cfg.REORDER_POINT_DAYS)))
                if on_hand <= rop and not pending_arrivals:
                    lead = ref_cfg.REPLENISH_LEAD_DAYS + (int(rng.integers(1, 4)) if rng.random() < 0.15 else 0)
                    target = int(max(20, round(base_cat * store_mult * pop_mult * ref_cfg.ORDER_UP_TO_DAYS)))
                    pending_arrivals[i + lead] = max(1, target - on_hand)

                observable.append({
                    "sku": sku,
                    "store_id": store_id,
                    "business_date": d,
                    "units_sold": sold,
                    "closing_stock": on_hand,
                    "shelf_price": shelf_price,
                    "competitor_min_unit_price": comp_unit_price,
                    "is_promo": is_promo,
                    "source_ref": f"{world_version}:{sku}:{store_id}",
                })
                truth_rows.append({
                    "world_version": world_version,
                    "sku": sku,
                    "store_id": store_id,
                    "business_date": d,
                    "latent_demand_units": latent,
                    "observed_sales_units": sold,
                    "lost_demand_units": lost,
                    "true_censored": lost > 0,
                    "true_elasticity": round(elast, 4),
                })

    return observable, pd.DataFrame(truth_rows), world_version
