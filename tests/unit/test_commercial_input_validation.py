"""Unit tests for direct commercial agent input validation."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import pytest

from agents.commercial.graph import CommercialInputError, run_commercial_agent


def _base_kwargs() -> dict:
    return {
        "sku": "SKU-VAL",
        "category": "snacks",
        "world_version": "w-val",
        "origin_date": date(2026, 12, 1),
        "current_price": Decimal("10.00"),
        "match_price": Decimal("9.00"),
        "unit_cost": Decimal("6.00"),
        "hold_demand": 100,
        "match_demand": 120,
        "available_inventory": 200,
    }


@pytest.mark.parametrize("field,bad_val", [
    ("current_price", None),
    ("current_price", Decimal("0")),
    ("current_price", Decimal("-1.00")),
    ("current_price", Decimal("NaN")),
    ("current_price", 10.0),
    ("match_price", None),
    ("unit_cost", Decimal("0")),
    ("projected_unit_cost", Decimal("-2.00")),
])
def test_run_commercial_agent_rejects_invalid_prices(field: str, bad_val: object) -> None:
    kw = _base_kwargs()
    kw[field] = bad_val
    with pytest.raises(CommercialInputError, match=f"INVALID_COMMERCIAL_INPUT:{field}"):
        run_commercial_agent(**kw)
