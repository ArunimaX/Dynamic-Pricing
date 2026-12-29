"""Phase 5.1-R3B.2V permanent regressions: V2 (scenario propagation + per_unit_funding NUMERIC(12,4))."""
from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest

from contracts.promotion_source import (
    SOURCE_INPUTS_VERSION,
    SourceInputsValidationError,
    reconcile_candidate_economics,
    validate_financial_source_inputs,
)
from engines.promotion import evaluate_promotion_economics


def test_v2_conservative_and_upside_scenario_reconciliation_oracle():
    """V2 mandatory oracle: base=80, cons=140 (+80.00), exp=150 (+110.00), ups=160 (+140.00)."""
    econ = evaluate_promotion_economics(
        regular_price=Decimal("10.00"),
        promo_price=Decimal("9.00"),
        unit_cost=Decimal("6.0000"),
        baseline_fulfilled_units=80,
        expected_demand_units=150,
        conservative_demand_units=140,
        upside_demand_units=160,
        available_stock_units=500,
        incremental_fixed_cost=Decimal("20.00"),
    )
    assert econ.conservative_delta == Decimal("80.00")
    assert econ.delta_vs_baseline == Decimal("110.00")
    assert econ.upside_delta == Decimal("140.00")

    vs = validate_financial_source_inputs({
        "source_inputs_version": SOURCE_INPUTS_VERSION,
        "regular_price": "10.0000", "promo_price": "9.00", "unit_cost": "6.0000",
        "currency": "GBP", "funding_verified": False, "funding_id": None,
        "funding_per_unit": "0.0000", "funding_cap": None,
    })
    # Valid with propagated conservative/upside demand
    reconcile_candidate_economics(vs, econ, conservative_demand_units=140, upside_demand_units=160)

    # Tampered conservative_delta fails before persistence
    bad_cons = econ.model_copy(update={"conservative_delta": Decimal("99999.00")})
    with pytest.raises(SourceInputsValidationError) as exc1:
        reconcile_candidate_economics(vs, bad_cons, conservative_demand_units=140, upside_demand_units=160)
    assert exc1.value.code == "SOURCE_INPUTS_ECONOMICS_MISMATCH"

    # Tampered upside_delta fails before persistence
    bad_ups = econ.model_copy(update={"upside_delta": Decimal("99999.00")})
    with pytest.raises(SourceInputsValidationError) as exc2:
        reconcile_candidate_economics(vs, bad_ups, conservative_demand_units=140, upside_demand_units=160)
    assert exc2.value.code == "SOURCE_INPUTS_ECONOMICS_MISMATCH"


def test_v2_funding_per_unit_numeric_12_4_domain():
    """V2: funding_per_unit=100000000.0000 exceeds SQL NUMERIC(12,4) and must be rejected."""
    fid = str(uuid4())
    base = {
        "source_inputs_version": SOURCE_INPUTS_VERSION,
        "regular_price": "10.0000", "promo_price": "9.00", "unit_cost": "6.0000",
        "currency": "GBP", "funding_verified": True, "funding_id": fid, "funding_cap": None,
    }
    with pytest.raises(SourceInputsValidationError) as exc_info:
        validate_financial_source_inputs({**base, "funding_per_unit": "100000000.0000"})
    assert exc_info.value.code == "MONETARY_VALUE_OUT_OF_RANGE"

    ok = validate_financial_source_inputs({**base, "funding_per_unit": "99999999.9999"})
    assert ok.funding_per_unit == Decimal("99999999.9999")
