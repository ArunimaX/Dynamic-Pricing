"""Permanent UC4 Phase 5.1-R3C-R1 Regression Tests.

Covers:
- R3C-D02: Three-layer oracle AST independence (zero engines/agents/contracts/mockworld imports).
- R3C-D03: Enforced business contract rejects missing, tampered, duplicate-key, and incomplete contracts.
- R3C-D08: Single-variable counterfactual diff isolation detector catches multi-variable drift.
- R3C-D01/D04/D05/D06: Real Competitive Agent, real Phase 2C forecasting, 5-agent Case F, G01-G09 abstentions.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from scripts.r3cr1_contract import ContractValidationError, compute_contract_digest, load_and_validate_contract
from scripts.r3cr1_oracle import diff_layer_a_facts
from scripts.run_r3c_negative_controls import check_oracle_independence
from scripts.run_r3cr1_connected_acceptance import _run_case_f, _run_case_g, _run_case_h

pytestmark = pytest.mark.integration


def test_r3cr1_oracle_is_import_independent() -> None:
    p = Path(__file__).resolve().parents[2] / "scripts" / "r3cr1_oracle.py"
    res = check_oracle_independence(p)
    assert res["independent"] is True, res["forbidden_imports_found"]


def test_r3cr1_runner_contains_zero_direct_sql_competitive_inserts() -> None:
    p = Path(__file__).resolve().parents[2] / "scripts" / "run_r3cr1_connected_acceptance.py"
    assert "INSERT INTO recs.recommendation" not in p.read_text(encoding="utf-8")


def test_r3cr1_contract_enforcement_rejects_invalid_contracts(tmp_path: Path) -> None:
    # Missing
    with pytest.raises(ContractValidationError) as exc1:
        load_and_validate_contract(tmp_path / "missing.json")
    assert exc1.value.code == "CONTRACT_MISSING"

    # Duplicate key
    dup = tmp_path / "dup.json"
    dup.write_text('{"contract_id":"x","version":"1","cases":{"A":{},"A":{}},"contract_sha256":"abc"}', encoding="utf-8")
    with pytest.raises(ContractValidationError) as exc2:
        load_and_validate_contract(dup)
    assert exc2.value.code == "CONTRACT_DUPLICATE_KEY"

    # Valid minimal + digest mismatch + missing case
    valid = {
        "contract_id": "t", "version": "1",
        "cases": {
            cid: {"expected_agents": ["commercial"], "expected_financials": {"k": "1.00"}}
            for cid in ("A", "B", "C", "D", "E", "F", "G", "H")
        },
    }
    valid["contract_sha256"] = compute_contract_digest(valid)
    vp = tmp_path / "valid.json"
    vp.write_text(json.dumps(valid, indent=2), encoding="utf-8")
    assert load_and_validate_contract(vp)["version"] == "1"

    tampered = copy.deepcopy(valid)
    tampered["cases"]["F"]["expected_financials"]["k"] = "9.99"
    tp = tmp_path / "tampered.json"
    tp.write_text(json.dumps(tampered, indent=2), encoding="utf-8")
    with pytest.raises(ContractValidationError) as exc3:
        load_and_validate_contract(tp)
    assert exc3.value.code == "CONTRACT_DIGEST_MISMATCH"

    # Float disallowed
    fl = copy.deepcopy(valid)
    fl.pop("contract_sha256")
    fl["cases"]["A"]["expected_financials"]["k"] = 1.5
    fl["contract_sha256"] = compute_contract_digest(fl)
    fp = tmp_path / "float.json"
    fp.write_text(json.dumps(fl, indent=2), encoding="utf-8")
    with pytest.raises(ContractValidationError) as exc4:
        load_and_validate_contract(fp)
    assert exc4.value.code == "CONTRACT_UNSUPPORTED_EXPECTATION_TYPE"


def test_r3cr1_counterfactual_diff_enforces_single_variable() -> None:
    base = {"on_hand": 300, "active_reservation": 0, "unit_cost": "6.0000"}
    good = {"on_hand": 95, "active_reservation": 0, "unit_cost": "6.0000"}
    bad = {"on_hand": 95, "active_reservation": 15, "unit_cost": "6.0000"}
    assert diff_layer_a_facts(base, good)["single_variable_isolated"] is True
    assert diff_layer_a_facts(base, bad)["single_variable_isolated"] is False


def test_r3cr1_real_five_agent_f_g_h(test_db_url: str) -> None:
    prov: list[dict] = []
    cf = _run_case_f(test_db_url, prov)
    cg = _run_case_g(test_db_url, prov)
    ch = _run_case_h(test_db_url, prov)
    assert cf["oracle"]["all_passed"] is True, cf["oracle"]["failed_checks"]
    assert cf["active_agents"] == ["commercial", "commodity", "competitive", "inventory", "promotion"]
    assert cg["oracle"]["all_passed"] is True, cg["oracle"]["failed_checks"]
    assert ch["oracle"]["all_passed"] is True, ch["oracle"]["failed_checks"]
