"""Phase 5.1-R3B.2 permanent regressions: A0 (redaction/scanner), A1 (ROUND_HALF_UP), A2 (conservative_delta), A3 (NUMERIC(12,4))."""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import tempfile
from uuid import uuid4
import zipfile

import pytest

from contracts.promotion import FundingTerms
from contracts.promotion_source import (
    SOURCE_INPUTS_VERSION,
    SourceInputsValidationError,
    reconcile_candidate_economics,
    round_money_half_up,
    validate_financial_source_inputs,
)
from engines.promotion import compute_funding_applied, evaluate_promotion_economics
from scripts.redaction import redact_argv, redact_text, scan_zip_for_secrets


def test_a0_credential_redaction_and_zip_scanner():
    red = redact_text("postgresql://demo_user:Sup3rS3cret@127.0.0.1:5496/db")
    assert "Sup3rS3cret" not in red and "***REDACTED***" in red
    argv_red = redact_argv(["python", "-m", "runner", "--db-url", "postgresql://u:MyPw@127.0.0.1:5432/x"])
    assert "MyPw" not in argv_red and "***REDACTED***" in argv_red

    with tempfile.TemporaryDirectory() as td:
        bad_zip = Path(td) / "bad.zip"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("evidence/test.json", '{"cmd": "postgresql://u:LeakPw@127.0.0.1:5432/x"}')
        findings = scan_zip_for_secrets(str(bad_zip))
        assert len(findings) == 1 and findings[0]["rule"] == "UNREDACTED_POSTGRES_URL_PASSWORD"
        assert "LeakPw" not in str(findings)

        good_zip = Path(td) / "good.zip"
        with zipfile.ZipFile(good_zip, "w") as zf:
            zf.writestr("evidence/test.json", '{"cmd": "postgresql://u:***REDACTED***@127.0.0.1:5432/x"}')
        assert scan_zip_for_secrets(str(good_zip)) == []


def test_a1_round_half_up_funding_reconciliation_mandatory_cases():
    """A1: 150 * 0.0003 = 0.045 -> 0.05; 150 * 0.0103 = 1.545 -> 1.55 (ROUND_HALF_UP)."""
    for fpu, expected_exact, expected_display in (
        ("0.0003", Decimal("0.0450"), Decimal("0.05")),
        ("0.0103", Decimal("1.5450"), Decimal("1.55")),
    ):
        fid = str(uuid4())
        ft = FundingTerms(funding_id=fid, per_unit_funding=Decimal(fpu), cap_amount=None, verified=True, currency="GBP")
        exact = compute_funding_applied(ft, 150, "GBP")
        assert exact == expected_exact
        assert round_money_half_up(exact) == expected_display

        econ = evaluate_promotion_economics(
            regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0000"),
            baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=500,
            incremental_fixed_cost=Decimal("20.00"), funding=ft, currency="GBP",
        )
        assert econ.verified_funding_applied == expected_display

        vs = validate_financial_source_inputs(
            {
                "source_inputs_version": SOURCE_INPUTS_VERSION,
                "regular_price": "10.0000", "promo_price": "9.00", "unit_cost": "6.0000",
                "currency": "GBP", "funding_verified": True, "funding_id": fid,
                "funding_per_unit": fpu, "funding_cap": None,
            },
            expected_currency="GBP",
            expected_regular_price=Decimal("10.00"),
            expected_promo_price=Decimal("9.00"),
            expected_funding_applied=econ.verified_funding_applied,
            expected_fulfilled_units=150,
        )
        reconcile_candidate_economics(vs, econ)


def test_a2_conservative_delta_tampering_rejected():
    """A2: Tampering conservative_delta to 99999.00 MUST fail reconciliation."""
    econ = evaluate_promotion_economics(
        regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0000"),
        baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=500,
        incremental_fixed_cost=Decimal("20.00"),
    )
    vs = validate_financial_source_inputs({
        "source_inputs_version": SOURCE_INPUTS_VERSION,
        "regular_price": "10.0000", "promo_price": "9.00", "unit_cost": "6.0000",
        "currency": "GBP", "funding_verified": False, "funding_id": None,
        "funding_per_unit": "0.0000", "funding_cap": None,
    })
    reconcile_candidate_economics(vs, econ)

    tampered = econ.model_copy(update={"conservative_delta": Decimal("99999.00")})
    with pytest.raises(SourceInputsValidationError) as exc_info:
        reconcile_candidate_economics(vs, tampered)
    assert exc_info.value.code == "SOURCE_INPUTS_ECONOMICS_MISMATCH"
    assert "conservative_delta" in exc_info.value.message


def test_a3_field_specific_numeric_12_4_unit_cost_domain():
    """A3: unit_cost=100000000.0000 exceeds core.product.cost NUMERIC(12,4) and must be rejected."""
    base = {
        "source_inputs_version": SOURCE_INPUTS_VERSION,
        "regular_price": "10.0000", "promo_price": "9.00", "unit_cost": "6.0000",
        "currency": "GBP", "funding_verified": False, "funding_id": None,
        "funding_per_unit": "0.0000", "funding_cap": None,
    }
    with pytest.raises(SourceInputsValidationError) as exc_info:
        validate_financial_source_inputs({**base, "unit_cost": "100000000.0000"})
    assert exc_info.value.code == "MONETARY_VALUE_OUT_OF_RANGE"

    ok = validate_financial_source_inputs({**base, "unit_cost": "99999999.9999"})
    assert ok.unit_cost == Decimal("99999999.9999")
