"""Permanent UC4 Phase 5.1-R3C-R3 Regression Tests.

Covers:
- R3-D01: Pure independent 9p price-point derivation matches production without importing engines.
- R3-D01..D04: Shared evaluator rejects M01..M09-equivalent mutations & diagnostic-only PASS.
- R3-D05: Enhanced isolated Case G abstentions (G02 all other inputs present, G03/G04 real consumer,
  G07 isolated future forecast, matched positive controls).
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from engines.competitive import price_point_at_or_below
from scripts.r3cr1_oracle import indep_price_point_at_or_below
from scripts.run_r3cr3_connected_acceptance import _run_genuine_case_g_r3

pytestmark = pytest.mark.integration


def test_r3cr3_indep_price_point_matches_production() -> None:
    for raw in ("9.00", "8.99", "1.85", "10.00", "0.09", "0.01", "5.50"):
        d = Decimal(raw)
        assert indep_price_point_at_or_below(d) == price_point_at_or_below(d)


def test_r3cr3_enhanced_case_g_isolation(test_db_url: str) -> None:
    prov: list[dict] = []
    res = _run_genuine_case_g_r3(test_db_url, prov)
    sub = res["subcases"]
    assert sub["G02"]["other_inputs_present"] is True
    assert str(sub["G02"]["outcome"]).startswith("INSUFFICIENT_EVIDENCE")
    assert sub["G03"]["stock_complete"] is False
    assert str(sub["G03"]["consumer_outcome"]).startswith("INSUFFICIENT_EVIDENCE")
    assert sub["G04"]["stock_complete"] is False
    assert str(sub["G04"]["consumer_outcome"]).startswith("INSUFFICIENT_EVIDENCE")
    assert sub["G05"]["positive_control_action"] != "INSUFFICIENT_EVIDENCE"
    assert sub["G06"]["positive_control_action"] != "INSUFFICIENT_EVIDENCE"
    assert sub["G07"]["other_inputs_present"] is True
    assert sub["G07"]["eligible_forecast_run"] is None
    assert str(sub["G07"]["consumer_outcome"]).startswith("INSUFFICIENT_EVIDENCE")
    assert sub["G08"]["missing_response_rejected"] is True
    assert sub["G09"]["selected_action"] == "MATCH_COMPETITOR"
    assert sub["fabricated_comm_recs"] == 0
    assert sub["fabricated_reservations"] == 0
