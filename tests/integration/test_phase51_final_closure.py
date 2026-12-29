"""Permanent UC4 Phase 5.1-FINAL Closure Regression Tests (updated for FINAL-D01 derived recovery)."""
from __future__ import annotations

import pytest

from scripts.run_phase51_final_connected import run_matched_abstention_restorations_r1

pytestmark = pytest.mark.integration


def test_phase51_final_matched_abstention_restorations(test_db_url: str) -> None:
    mr = run_matched_abstention_restorations_r1(test_db_url)
    for k, exp_sku in (("G02_RESTORED", "G02"), ("G07_RESTORED", "G07")):
        r = mr[k]
        assert r["before_sku"] == r["after_sku"] == exp_sku
        assert r["abstained_before_restore"] is True
        assert str(r["before_outcome"]).startswith("INSUFFICIENT_EVIDENCE")
        assert len(r["before_reason_codes"]) > 0
        assert r["selected_action"] == "MATCH_COMPETITOR"
        assert r["state_delta"]["actionable_comm_recs"] == 1

    r3 = mr["G03_G04_RESTORED"]
    assert r3["before_sku"] == r3["after_sku"] == "G03"
    assert r3["stock_complete_g03_before"] is False
    assert r3["stock_complete_g04_before"] is False
    assert r3["stock_complete_after"] is True
    assert r3["after_available_stock_units"] == 300
    assert r3["promo_action"] not in ("VETO_STOCK", "REJECT_NEGATIVE", "NO_ACTION", "INSUFFICIENT_EVIDENCE")
