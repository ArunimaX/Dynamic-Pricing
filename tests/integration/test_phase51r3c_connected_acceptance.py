"""Permanent UC4 Phase 5.1-R3C Connected Five-Agent Regression Tests.

Covers:
1. Oracle AST independence (zero imports from engines/, agents/, contracts/, mockworld/).
2. All 15 defect classes caught with exact failed check IDs.
3. Full connected PostgreSQL 16 Cases A-H end-to-end against real agents, stores,
   transactional outbox, production worker consumer, and independent oracle.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from db.migrate import migrate
from infra.db import get_engine
from scripts.r3c_financial_oracle import ALL_DEFECT_CLASSES, verify_snapshot_invariants
from scripts.run_r3c_connected_acceptance import (
    _run_case_a_and_b,
    _run_case_c,
    _run_case_d,
    _run_case_e,
    _run_case_f,
    _run_case_g,
    _run_case_h,
)
from scripts.run_r3c_negative_controls import EXPECTED_CHECK_BY_DEFECT, check_oracle_independence

pytestmark = pytest.mark.integration


def test_r3c_oracle_has_zero_production_engine_imports() -> None:
    oracle_path = Path(__file__).resolve().parents[2] / "scripts" / "r3c_financial_oracle.py"
    res = check_oracle_independence(oracle_path)
    assert res["independent"] is True, f"Forbidden imports in oracle: {res['forbidden_imports_found']}"


@pytest.mark.parametrize("defect", ALL_DEFECT_CLASSES)
def test_r3c_oracle_catches_all_15_defect_classes(defect: str) -> None:
    clean = {
        "case_id": "UNIT",
        "expected_projected_cost": "8.3040", "observed_projected_cost": "8.3040",
        "expected_fulfilled_units": 150, "observed_fulfilled_units": 150,
        "expected_usable_atp": 95, "observed_usable_atp": 95,
        "expected_demand": 150, "observed_expected_demand": 150,
        "expected_window_days": 7, "observed_window_days": 7,
        "expected_funding_cap": "50.00", "expected_funding_applied": "30.00", "observed_funding_applied": "30.00",
        "expected_fixed_cost": "20.00", "observed_fixed_cost": "20.00",
        "expected_delta": "139.65", "observed_delta": "139.65",
        "expected_action": "HOLD_CURRENT_PRICE", "observed_action": "HOLD_CURRENT_PRICE",
        "expected_promotion_ref_id": "11111111-1111-1111-1111-111111111111",
        "observed_promotion_ref_id": "11111111-1111-1111-1111-111111111111",
        "expected_sku": "R3C-SKU-D", "observed_upstream_sku": "R3C-SKU-D",
        "expected_receipt_count": 1, "observed_receipt_count": 1,
        "observed_stale_approval_rejected": True,
        "observed_audit_valid": True,
        "observed_downstream_effect_count": 1,
    }
    assert verify_snapshot_invariants(clean).all_passed is True
    rep = verify_snapshot_invariants(clean, injected_defect=defect)
    assert rep.all_passed is False
    failed_ids = [c.check_id for c in rep.checks if not c.passed]
    assert EXPECTED_CHECK_BY_DEFECT[defect] in failed_ids


def test_r3c_connected_five_agent_cases_a_through_h(test_db_url: str) -> None:
    migrate(test_db_url, reset=True)
    eng = get_engine(test_db_url)
    try:
        ca, cb, pair_ab = _run_case_a_and_b(eng)
        cc = _run_case_c(eng)
        cd, _ = _run_case_d(eng)
        ce, pair_e = _run_case_e(eng)
        cf = _run_case_f(eng)
        cg = _run_case_g(eng)
        ch, _ = _run_case_h(eng)
    finally:
        eng.dispose()

    for lbl, data in (("A", ca), ("B", cb), ("C", cc), ("D", cd), ("E", ce), ("F", cf), ("G", cg), ("H", ch)):
        assert data["oracle"]["all_passed"] is True, f"Case {lbl} failed: {data['oracle']['failed_checks']}"
    assert pair_ab["outcome_reversed"] is True
    assert pair_e["outcome_reversed"] is True
    assert ch["audit_chain_valid"] is True
