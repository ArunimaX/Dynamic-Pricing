"""Phase 3-R5 permanent pytest regressions mirroring UC4_R4_probes.py."""
from datetime import date
from decimal import Decimal as D
from uuid import UUID

from agents.commercial.data import CommercialEvidence, evidence_to_commercial_kwargs
from agents.commercial.graph import run_commercial_agent


def _decide(**changes):
    state = dict(
        world_version="review", scenario_id="baseline", sku="SNK-004",
        category="snacks", location_scope="NATIONAL", origin_date=date(2026, 11, 29),
        current_price=D(10), match_price=D(10), unit_cost=D(6),
        hold_demand=100, match_demand=100, available_inventory=100,
        forecast_run_id=UUID(int=2), forecast_source="PERSISTED_FORECAST",
    )
    state.update(changes)
    return run_commercial_agent(**state)["recommendation"]


def _alt(rec, kind: str):
    return next(a for a in rec.alternatives if a.action_type.value == kind)


def test_r5_eta_changes_fingerprint_and_checksum_with_hold_unchanged():
    loc = dict(location_stock={"A": 100, "B": 0}, location_demand={"A": 50, "B": 50})
    timely = _decide(
        **loc, transfer_qty=50, transfer_lines=[("A", "B", 50, True)],
        transfer_cost_low=D(250), transfer_cost_high=D(250),
    )
    late = _decide(
        **loc, transfer_qty=50, transfer_lines=[("A", "B", 50, False)],
        transfer_cost_low=D(250), transfer_cost_high=D(250),
    )
    assert timely.selected_action.value == "HOLD_CURRENT_PRICE"
    assert late.selected_action.value == "HOLD_CURRENT_PRICE"
    assert _alt(timely, "HOLD_WITH_TRANSFER").expected_fulfilled_units == 100
    assert _alt(late, "HOLD_WITH_TRANSFER").expected_fulfilled_units == 50
    assert timely.evidence_fingerprint != late.evidence_fingerprint
    assert timely.content_checksum != late.content_checksum


def test_r5_single_store_demand_response_not_capped_by_hold():
    rec = _decide(
        location_scope="A", location_stock={"A": 200}, location_demand={"A": 100},
        hold_demand=100, match_demand=150, available_inventory=200, match_price=D(9),
    )
    m = _alt(rec, "MATCH_COMPETITOR")
    assert m.expected_fulfilled_units == 150
    assert m.net_incremental_impact_low == D("50.00")
    assert rec.selected_action.value == "MATCH_COMPETITOR"


def test_r5_shared_evidence_adapter_preserves_location_and_provenance():
    ev = CommercialEvidence(
        found=True, sku="SNK-004", category="snacks", world_version="w1-test",
        scenario_id="baseline", location_scope="A", origin_date=date(2026, 11, 29),
        current_price=D("10.00"), match_price=D("9.00"), unit_cost=D("6.00"),
        hold_demand=100, match_demand=150, available_inventory=200,
        transfer_qty=50, transfer_cost_low=D("5.00"), transfer_cost_high=D("5.00"),
        competitive_ref_id=UUID(int=10), inventory_ref_id=UUID(int=11),
        commodity_ref_id=UUID(int=12), projected_unit_cost=D("5.50"),
        forecast_source="PERSISTED_FORECAST", forecast_run_id=UUID(int=13),
        location_stock={"A": 200, "WH-1": 60}, location_demand={"A": 100},
        transfer_lines=[("WH-1", "A", 50, True)],
    )
    kw = evidence_to_commercial_kwargs(ev)
    assert kw["location_stock"] == {"A": 200, "WH-1": 60}
    assert kw["location_demand"] == {"A": 100}
    assert kw["transfer_lines"] == [("WH-1", "A", 50, True)]
    assert kw["commodity_ref_id"] == UUID(int=12)
    assert kw["projected_unit_cost"] == D("5.50")
    assert kw["forecast_run_id"] == UUID(int=13)
    rec = run_commercial_agent(**kw)["recommendation"]
    assert "Commodity" not in " ".join(rec.assumptions) or "NOT implemented" not in " ".join(rec.assumptions)
