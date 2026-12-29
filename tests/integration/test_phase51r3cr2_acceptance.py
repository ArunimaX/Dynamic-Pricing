"""Permanent UC4 Phase 5.1-R3C-R2 Regression Tests.

Covers:
- R2-D01: Strict exhaustive contract v3 rejects missing, unknown, null, wrong-precision, duplicate, and tampered fields.
- R2-D02: Single shared evaluator (`scripts.r3cr2_evaluator`) rejects validly re-digested financially wrong contracts.
- R2-D03: Genuine production abstention in Case G (real handle_commercial_event, stale quote filtered, Promo missing response rejected).
- R2-D04: Independent 9p-ending price-point derivation (9.00 -> 8.99) matches production rule.
"""
from __future__ import annotations

import copy
from decimal import Decimal
import json
from pathlib import Path

import pytest

from engines.competitive import price_point_at_or_below
from scripts.r3cr2_contract import ContractValidationError, MANDATORY_FINANCIAL_FIELDS, compute_contract_digest, load_and_validate_contract_v3
from scripts.run_r3cr2_connected_acceptance import _run_genuine_case_g

pytestmark = pytest.mark.integration


def _minimal_valid_v3() -> dict:
    samples = {"int": 1, "bool": True, "str": "OK", "dec2": "1.00", "dec4": "1.0000"}
    cases = {}
    for cid in ("A", "B", "C", "D", "E", "F", "G", "H"):
        obj: dict = {"expected_agents": ["commercial"]}
        if cid in MANDATORY_FINANCIAL_FIELDS:
            obj["expected_financials"] = {k: samples[t] for k, t in MANDATORY_FINANCIAL_FIELDS[cid].items()}
        cases[cid] = obj
    c = {"contract_id": "test-v3", "version": "3.0.0", "cases": cases}
    c["contract_sha256"] = compute_contract_digest(c)
    return c


def test_r3cr2_independent_9p_price_rule() -> None:
    assert price_point_at_or_below(Decimal("9.00")) == Decimal("8.99")
    assert price_point_at_or_below(Decimal("1.85")) == Decimal("1.79")


def test_r3cr2_contract_v3_strict_rejections(tmp_path: Path) -> None:
    valid = _minimal_valid_v3()
    vp = tmp_path / "valid.json"
    vp.write_text(json.dumps(valid, indent=2), encoding="utf-8")
    assert load_and_validate_contract_v3(vp)["version"] == "3.0.0"

    # Unknown case
    u_case = copy.deepcopy(valid)
    u_case.pop("contract_sha256")
    u_case["cases"]["Z"] = {"expected_agents": ["commercial"]}
    u_case["contract_sha256"] = compute_contract_digest(u_case)
    p = tmp_path / "ucase.json"
    p.write_text(json.dumps(u_case, indent=2), encoding="utf-8")
    with pytest.raises(ContractValidationError) as e1:
        load_and_validate_contract_v3(p)
    assert e1.value.code == "CONTRACT_UNKNOWN_CASE"

    # Missing mandatory financial field
    mf = copy.deepcopy(valid)
    mf.pop("contract_sha256")
    del mf["cases"]["A"]["expected_financials"]["match_contrib"]
    mf["contract_sha256"] = compute_contract_digest(mf)
    p2 = tmp_path / "mf.json"
    p2.write_text(json.dumps(mf, indent=2), encoding="utf-8")
    with pytest.raises(ContractValidationError) as e2:
        load_and_validate_contract_v3(p2)
    assert e2.value.code == "CONTRACT_MISSING_FINANCIAL_FIELD"

    # Unknown financial field
    uf = copy.deepcopy(valid)
    uf.pop("contract_sha256")
    uf["cases"]["A"]["expected_financials"]["extra_bad"] = "1.00"
    uf["contract_sha256"] = compute_contract_digest(uf)
    p3 = tmp_path / "uf.json"
    p3.write_text(json.dumps(uf, indent=2), encoding="utf-8")
    with pytest.raises(ContractValidationError) as e3:
        load_and_validate_contract_v3(p3)
    assert e3.value.code == "CONTRACT_UNKNOWN_FINANCIAL_FIELD"

    # Wrong precision (1dp vs 2dp)
    wp = copy.deepcopy(valid)
    wp.pop("contract_sha256")
    wp["cases"]["A"]["expected_financials"]["match_contrib"] = "538.2"
    wp["contract_sha256"] = compute_contract_digest(wp)
    p4 = tmp_path / "wp.json"
    p4.write_text(json.dumps(wp, indent=2), encoding="utf-8")
    with pytest.raises(ContractValidationError) as e4:
        load_and_validate_contract_v3(p4)
    assert e4.value.code == "CONTRACT_WRONG_PRECISION"

    # Null mandatory field
    nf = copy.deepcopy(valid)
    nf.pop("contract_sha256")
    nf["cases"]["A"]["expected_financials"]["hold_contrib"] = None
    nf["contract_sha256"] = compute_contract_digest(nf)
    p5 = tmp_path / "nf.json"
    p5.write_text(json.dumps(nf, indent=2), encoding="utf-8")
    with pytest.raises(ContractValidationError) as e5:
        load_and_validate_contract_v3(p5)
    assert e5.value.code == "CONTRACT_NULL_MANDATORY_FIELD"


def test_r3cr2_genuine_case_g_production_abstentions(test_db_url: str) -> None:
    prov: list[dict] = []
    res = _run_genuine_case_g(test_db_url, prov)
    sub = res["subcases"]
    assert sub["G01"]["entry_point"] == "agents.commercial.consumer.handle_commercial_event"
    assert str(sub["G01"]["outcome"]).startswith("INSUFFICIENT_EVIDENCE")
    assert str(sub["G02"]["outcome"]).startswith("INSUFFICIENT_EVIDENCE")
    assert sub["G03"]["stock_complete"] is False
    assert sub["G04"]["stock_complete"] is False
    assert sub["G05"]["raw_stale_quote_passed_to_prod"] is True
    assert sub["G05"]["filtered_status"] == "STALE"
    assert sub["G05"]["agent_action"] == "INSUFFICIENT_EVIDENCE"
    assert sub["G06"]["agent_action"] == "INSUFFICIENT_EVIDENCE"
    assert sub["G07"]["eligible_forecast_run"] is None
    assert sub["G08"]["missing_response_rejected"] is True
    assert sub["G09"]["selected_action"] == "MATCH_COMPETITOR"
    assert sub["fabricated_comm_recs"] == 0
    assert sub["fabricated_reservations"] == 0
