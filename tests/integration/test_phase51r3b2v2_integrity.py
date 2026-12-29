"""Phase 5.1-R3B.2V2 permanent regressions: D03 (end-to-end scenario propagation) & D04 (regular_price NUMERIC(12,2))."""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from contracts.promotion import HalfOpenWindow
from contracts.promotion_source import (
    SOURCE_INPUTS_VERSION,
    SourceInputsValidationError,
    validate_financial_source_inputs,
)
from engines.promotion import evaluate_candidate_eligibility
from infra.db import get_engine
from infra.promotion_portfolio import create_planning_cycle, plan_and_persist_portfolio
from infra.settings import get_settings


def test_d03_portfolio_persists_with_propagated_conservative_and_upside_demands():
    """D03 oracle: base=80, cons=140 (+80.00), exp=150 (+110.00), ups=160 (+140.00)."""
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sku, sid, cyc = f"d03v2-{tag}", f"D03-{tag}", f"SD03-{tag}", f"CD03-{tag}"
    cand = evaluate_candidate_eligibility(
        candidate_id="D03-C1", sku=sku, category="snacks", store_scope=sid,
        window=HalfOpenWindow(start_date=date(2026, 12, 1), end_date=date(2026, 12, 8)),
        regular_price=Decimal("10.00"), promo_price=Decimal("9.00"),
        unit_cost=Decimal("6.0000"), baseline_fulfilled_units=80,
        expected_demand_units=150, conservative_demand_units=140, upside_demand_units=160,
        available_stock_units=500, incremental_fixed_cost=Decimal("20.00"),
    )
    assert cand.economics.conservative_delta == Decimal("80.00")
    assert cand.economics.delta_vs_baseline == Decimal("110.00")
    assert cand.economics.upside_delta == Decimal("140.00")
    src = {
        "source_inputs_version": SOURCE_INPUTS_VERSION,
        "regular_price": "10.00", "promo_price": "9.00", "unit_cost": "6.0000",
        "currency": "GBP", "funding_verified": False, "funding_id": None,
        "funding_per_unit": "0.0000", "funding_cap": None,
    }
    with eng.begin() as conn:
        create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id="baseline", category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
        p = plan_and_persist_portfolio(
            conn, world_version=wv, scenario_id="baseline", category="snacks",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            candidates=[cand], cycle_id=cyc, idempotency_key=f"d03v2-{tag}",
            source_inputs_by_candidate_id={"D03-C1": src},
            conservative_demand_by_candidate_id={"D03-C1": 140},
            upside_demand_by_candidate_id={"D03-C1": 160},
        )
        rid = UUID(p["recommendation_ids"]["D03-C1"])
        row = conn.execute(text("SELECT conservative_delta, delta_vs_baseline, upside_delta FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid}).mappings().first()
        assert Decimal(str(row["conservative_delta"])) == Decimal("80.00")
        assert Decimal(str(row["delta_vs_baseline"])) == Decimal("110.00")
        assert Decimal(str(row["upside_delta"])) == Decimal("140.00")


def test_d04_regular_price_numeric_12_2_domain():
    """D04: Accepts 10, 10.0, 10.00, 10.0000; rejects 10.004 and 10.005."""
    base = {
        "source_inputs_version": SOURCE_INPUTS_VERSION,
        "promo_price": "9.00", "unit_cost": "6.0000", "currency": "GBP",
        "funding_verified": False, "funding_id": None,
        "funding_per_unit": "0.0000", "funding_cap": None,
    }
    for ok_val in ("10", "10.0", "10.00", "10.0000"):
        v = validate_financial_source_inputs({**base, "regular_price": ok_val})
        assert v.regular_price == Decimal("10.0000")

    for bad_val in ("10.004", "10.005"):
        with pytest.raises(SourceInputsValidationError) as exc_info:
            validate_financial_source_inputs({**base, "regular_price": bad_val})
        assert exc_info.value.code == "UNSUPPORTED_MONETARY_PRECISION"
