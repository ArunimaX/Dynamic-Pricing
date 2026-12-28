"""Unit tests for stockout-aware demand observation classification and calendar assembly."""
from datetime import date
from decimal import Decimal

import pytest

from contracts.demand import ObservationQuality
from engines.demand_observations import build_daily_panel, classify_observation


def test_all_observation_classifications():
    q, c = classify_observation(observed_sales_units=10, closing_stock_units=5)
    assert q == ObservationQuality.OBSERVED_AVAILABLE and "AVAILABLE_AT_CLOSE" in c

    q, c = classify_observation(observed_sales_units=10, closing_stock_units=0)
    assert q == ObservationQuality.POTENTIALLY_CENSORED and "POSITIVE_SALES_ZERO_CLOSING_STOCK" in c

    q, c = classify_observation(observed_sales_units=0, closing_stock_units=5)
    assert q == ObservationQuality.ZERO_SALES_AVAILABLE

    q, c = classify_observation(observed_sales_units=0, closing_stock_units=0)
    assert q == ObservationQuality.ZERO_STOCK

    q, c = classify_observation(observed_sales_units=None, closing_stock_units=5)
    assert q == ObservationQuality.MISSING_SALES

    q, c = classify_observation(observed_sales_units=5, closing_stock_units=None)
    assert q == ObservationQuality.MISSING_STOCK

    q, c = classify_observation(observed_sales_units=-1, closing_stock_units=5)
    assert q == ObservationQuality.INCONSISTENT_EVIDENCE and "NEGATIVE_SALES" in c

    q, c = classify_observation(observed_sales_units=5, closing_stock_units=-1)
    assert q == ObservationQuality.INCONSISTENT_EVIDENCE and "NEGATIVE_STOCK" in c

    q, c = classify_observation(observed_sales_units=5, closing_stock_units=5, contradictory_evidence=True)
    assert q == ObservationQuality.INCONSISTENT_EVIDENCE

    q, c = classify_observation(observed_sales_units=0, closing_stock_units=5, known_intraday_stockout=True)
    assert q == ObservationQuality.POTENTIALLY_CENSORED and "INTRADAY_STOCKOUT_FLAG" in c

    q, c = classify_observation(observed_sales_units=5, closing_stock_units=5, known_intraday_replenishment=True)
    assert q == ObservationQuality.OBSERVED_AVAILABLE and "INTRADAY_REPLENISHMENT_PRESENT" in c


def test_build_daily_panel_detects_missing_and_duplicate_dates():
    rows = [
        {"sku": "OIL-001", "store_id": "ST-N01", "business_date": date(2026, 1, 3), "units_sold": 12, "closing_stock": 20, "shelf_price": Decimal("1.79")},
        {"sku": "OIL-001", "store_id": "ST-N01", "business_date": date(2026, 1, 1), "units_sold": 10, "closing_stock": 30, "shelf_price": Decimal("1.79")},
        {"sku": "OIL-001", "store_id": "ST-N01", "business_date": date(2026, 1, 1), "units_sold": 11, "closing_stock": 29, "shelf_price": Decimal("1.79")},
    ]
    obs, errs = build_daily_panel(rows, world_version="W1")
    assert len(errs) == 1 and errs[0].startswith("DUPLICATE_KEY:")
    assert len(obs) == 3
    # Day 2 must be MISSING_SALES, NEVER zero-filled!
    day2 = obs[1]
    assert day2.business_date == date(2026, 1, 2)
    assert day2.quality == ObservationQuality.MISSING_SALES
    assert day2.observed_sales_units is None
