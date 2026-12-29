"""Permanent UC4 Phase 5.1-R3C-R4 Regression Tests.

Covers:
- R4-D01: SQL-backed 28-day facts.sales_daily -> seasonal_naive -> forecasting.daily_forecast readback.
- R4-D04: Case G02/G07 SQL-verified non_target_inputs, G03 veto action, zero side-effect state deltas.
"""
from __future__ import annotations

import pytest

from db.migrate import migrate
from infra.db import get_engine
from scripts.db_safety import OwnedDatabaseHandle
from scripts.run_r3cr1_connected_acceptance import _seed_raw_competitive_world, _seed_store
from scripts.run_r3cr4_connected_acceptance import _forecast_from_sql_sales, _run_genuine_case_g_r4
from decimal import Decimal

pytestmark = pytest.mark.integration


def test_r3cr4_sql_backed_28d_forecast_provenance(test_db_url: str) -> None:
    with OwnedDatabaseHandle(test_db_url, prefix="uc4_r4_fc_t") as h:
        migrate(h.db_url, reset=False)
        eng = get_engine(h.db_url)
        try:
            with eng.begin() as c:
                _seed_store(c, wv="w1-r4t", sid="S1")
                _seed_store(c, wv="w1-r4t", sid="S2")
                _seed_raw_competitive_world(
                    c, wv="w1-r4t", sku="R4T-A", category="snacks", is_kvi=True,
                    cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"),
                    store_on_hand={"S1": 150, "S2": 150}, daily_sales_by_store={"S1": 7, "S2": 7},
                    lookback_days=28,
                )
                fc_meta, pk = _forecast_from_sql_sales(c, wv="w1-r4t", sku="R4T-A", stores=["S1", "S2"], tag="T1")
                hr = pk["historical_raw"]
                mb = pk["model_baseline_forecast"]
                assert hr["days_per_store"] == {"S1": 28, "S2": 28}
                assert hr["duplicate_rows"] == 0
                assert hr["missing_dates_count"] == 0
                assert hr["units_by_store"] == {"S1": 196, "S2": 196}
                assert hr["total_units"] == 392
                assert mb["units_by_store"] == {"S1": 49, "S2": 49}
                assert mb["total_units"] == 98
                assert mb["persisted_points_sum"] == 98
                assert fc_meta["eligible_run_id"] == fc_meta["run_id"]
        finally:
            eng.dispose()


def test_r3cr4_case_g_non_target_inputs_and_deltas(test_db_url: str) -> None:
    prov: list[dict] = []
    res = _run_genuine_case_g_r4(test_db_url, prov)
    sub = res["subcases"]
    assert all(sub["G02"]["non_target_inputs"].values())
    assert all(sub["G07"]["non_target_inputs"].values())
    assert sub["G03"]["promo_action"] in ("VETO_STOCK", "REJECT_NEGATIVE", "NO_ACTION", "INSUFFICIENT_EVIDENCE")
    for gk in ("G01", "G02", "G03", "G04", "G07"):
        sd = sub[gk]["state_delta"]
        assert sd["decisions"] == 0 and sd["reservations"] == 0 and sd["actionable_comm_recs"] == 0
    assert sub["G09"]["selected_action"] == "MATCH_COMPETITOR"
