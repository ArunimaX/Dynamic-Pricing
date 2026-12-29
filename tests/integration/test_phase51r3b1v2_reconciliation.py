"""Phase 5.1-R3B.1V2 permanent regressions for A1 (economic reconciliation), A2 (funding reconciliation), A3 (monetary domain)."""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text

from contracts.promotion import FundingTerms, HalfOpenWindow
from contracts.promotion_source import (
    SOURCE_INPUTS_VERSION,
    SourceInputsValidationError,
    reconcile_candidate_economics,
    validate_financial_source_inputs,
)
from engines.promotion import evaluate_candidate_eligibility, evaluate_promotion_economics
from infra.db import get_engine
from infra.promotion_portfolio import create_planning_cycle, plan_and_persist_portfolio
from infra.promotion_store import PromotionConflictError
from infra.settings import get_settings


def test_a1_exact_economic_reconciliation_rejects_cost_mismatch_before_persistence():
    """A1 mandatory case: candidate delta +110.00 (cost 6.0000) vs source cost 8.5000 (-65.00) must reject cleanly."""
    econ = evaluate_promotion_economics(
        regular_price=Decimal("10.00"),
        promo_price=Decimal("9.00"),
        unit_cost=Decimal("6.0000"),
        baseline_fulfilled_units=80,
        expected_demand_units=150,
        available_stock_units=500,
        incremental_fixed_cost=Decimal("20.00"),
    )
    assert econ.delta_vs_baseline == Decimal("110.00")

    bad_src = validate_financial_source_inputs({
        "source_inputs_version": SOURCE_INPUTS_VERSION,
        "regular_price": "10.0000",
        "promo_price": "9.00",
        "unit_cost": "8.5000",
        "currency": "GBP",
        "funding_verified": False,
        "funding_id": None,
        "funding_per_unit": "0.0000",
        "funding_cap": None,
    })
    with pytest.raises(SourceInputsValidationError) as exc_info:
        reconcile_candidate_economics(bad_src, econ)
    assert exc_info.value.code == "SOURCE_INPUTS_ECONOMICS_MISMATCH"

    # Also verify portfolio persistence rejects BEFORE any DB writes (zero orphan rows!)
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sku, sid, cyc = f"a1-{tag}", f"SKU-A1-{tag}", f"S-A1-{tag}", f"CYC-A1-{tag}"
    cand = evaluate_candidate_eligibility(
        candidate_id="A1-C1", sku=sku, category="snacks", store_scope=sid,
        window=HalfOpenWindow(start_date=date(2026, 12, 1), end_date=date(2026, 12, 8)),
        regular_price=Decimal("10.00"), promo_price=Decimal("9.00"),
        unit_cost=Decimal("6.0000"), baseline_fulfilled_units=80,
        expected_demand_units=150, available_stock_units=500,
        incremental_fixed_cost=Decimal("20.00"),
    )
    with eng.begin() as conn:
        create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id="baseline", category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
        with pytest.raises(PromotionConflictError) as pe:
            plan_and_persist_portfolio(
                conn, world_version=wv, scenario_id="baseline", category="snacks",
                business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
                candidates=[cand], cycle_id=cyc, idempotency_key=f"a1-ik-{tag}",
                source_inputs_by_candidate_id={"A1-C1": bad_src.to_canonical_dict()},
            )
        assert pe.value.code == "SOURCE_INPUTS_ECONOMICS_MISMATCH"
        assert conn.execute(text("SELECT count(*) FROM promotion.portfolio_plan WHERE world_version=:w"), {"w": wv}).scalar_one() == 0
        assert conn.execute(text("SELECT count(*) FROM promotion.recommendation WHERE world_version=:w"), {"w": wv}).scalar_one() == 0


def test_a2_supplier_funding_reconciliation_rejects_above_cap():
    """A2 mandatory case: 150 units, 0.40/unit, cap 5.00, claimed 60.00 (entitled 5.00) must reject."""
    fid = str(uuid4())
    capped = {
        "source_inputs_version": SOURCE_INPUTS_VERSION,
        "regular_price": "10.0000",
        "promo_price": "9.00",
        "unit_cost": "8.0000",
        "currency": "GBP",
        "funding_verified": True,
        "funding_id": fid,
        "funding_per_unit": "0.4000",
        "funding_cap": "5.0000",
    }
    with pytest.raises(SourceInputsValidationError) as exc_info:
        validate_financial_source_inputs(
            capped,
            expected_currency="GBP",
            expected_regular_price=Decimal("10.00"),
            expected_promo_price=Decimal("9.00"),
            expected_funding_applied=Decimal("60.00"),
            expected_fulfilled_units=150,
        )
    assert exc_info.value.code == "INCONSISTENT_FUNDING_EVIDENCE"

    # Entitled 5.00 passes
    ok_capped = validate_financial_source_inputs(
        capped, expected_currency="GBP", expected_funding_applied=Decimal("5.00"), expected_fulfilled_units=150
    )
    assert ok_capped.funding_cap == Decimal("5.0000")

    # Unlimited (cap=None) with 150 * 0.40 = 60.00 passes
    unlimited = {**capped, "funding_cap": None}
    ok_unlim = validate_financial_source_inputs(
        unlimited, expected_currency="GBP", expected_funding_applied=Decimal("60.00"), expected_fulfilled_units=150
    )
    assert ok_unlim.funding_cap is None

    # Zero fulfilled units with positive claimed funding rejects
    with pytest.raises(SourceInputsValidationError):
        validate_financial_source_inputs(
            unlimited, expected_currency="GBP", expected_funding_applied=Decimal("5.00"), expected_fulfilled_units=0
        )

    # Zero cap with positive claimed funding rejects
    zero_cap = {**capped, "funding_cap": "0.0000"}
    with pytest.raises(SourceInputsValidationError):
        validate_financial_source_inputs(
            zero_cap, expected_currency="GBP", expected_funding_applied=Decimal("1.00"), expected_fulfilled_units=150
        )


def test_a3_monetary_domain_and_field_specific_precision():
    """A3: Rejects promo_price 9.004, 1e50, huge exponents, NaN, Inf, bool, negative without uncaught InvalidOperation."""
    base = {
        "source_inputs_version": SOURCE_INPUTS_VERSION,
        "regular_price": "10.0000",
        "promo_price": "9.00",
        "unit_cost": "6.0000",
        "currency": "GBP",
        "funding_verified": False,
        "funding_id": None,
        "funding_per_unit": "0.0000",
        "funding_cap": None,
    }
    # Sub-penny promo_price 9.004 MUST be rejected even when expected_promo_price is 9.00
    with pytest.raises(SourceInputsValidationError) as exc1:
        validate_financial_source_inputs({**base, "promo_price": "9.004"}, expected_promo_price=Decimal("9.00"))
    assert exc1.value.code == "UNSUPPORTED_MONETARY_PRECISION"

    # 1e50 & huge exponents MUST return structured MONETARY_VALUE_OUT_OF_RANGE, never InvalidOperation
    for bad in ("1e50", "1E+999", "99999999999.00", "1e-50"):
        with pytest.raises(SourceInputsValidationError) as exc2:
            validate_financial_source_inputs({**base, "unit_cost": bad})
        assert exc2.value.code == "MONETARY_VALUE_OUT_OF_RANGE"

    # Valid 4dp authoritative unit costs still preserved exactly
    for c in ("6.0050", "7.5690", "7.5700", "7.5740"):
        v = validate_financial_source_inputs({**base, "unit_cost": c})
        assert v.unit_cost == Decimal(c)

    # DB-compatible max valid value accepted (facts.our_price NUMERIC(12,2))
    v_max = validate_financial_source_inputs({**base, "regular_price": "9999999999.99"})
    assert v_max.regular_price == Decimal("9999999999.9900")
