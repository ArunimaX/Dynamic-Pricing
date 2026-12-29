"""Phase 6B unit tests for multi-agent decision provenance (v2 snapshots, v1 compatibility, API)."""
from datetime import date, datetime, UTC
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from agents.commercial.data import _extract_competitive_source
from agents.commercial.graph import run_commercial_agent
from api.main import create_app
from engines.commercial_provenance import normalize_agent_contributions_from_row


def _by_agent(contribs: list[dict]) -> dict[str, dict]:
    return {c["agent"]: c for c in contribs}


def _base_comp_source(cid: str, *, status: str = "PENDING") -> dict:
    return {
        "source_record_id": cid,
        "source_table": "recs.recommendation",
        "source_status": status,
        "source_checksum_or_fingerprint": "a" * 64,
        "source_observed_at": "2026-11-29",
        "data_snapshot_id": "w1-44d77103e6@2026-11-29",
        "action_type": "COMPETITIVE_RESPONSE",
        "competitor_id": "DISC",
        "scope_name": "Snack Pack",
        "our_pack": "100g",
        "competitor_pack": "100g",
        "current_price": "10.00",
        "competitor_price": "9.00",
        "proposed_price": "9.00",
        "gap_pct": "10.0",
        "persistent_days": 5,
        "recommended_option": "MATCH",
        "rationale": "Competitor DISC held 9.00 for 5 days.",
        "evidence_refs": [{"kind": "competitor_price", "source": "facts.competitor_price"}],
        "evidence_malformed": False,
    }


def _base_inv_source(iid: str, *, status: str = "PENDING", action_type: str = "TRANSFER") -> dict:
    return {
        "source_record_id": iid,
        "source_table": "inventory.recommendation",
        "source_status": status,
        "source_checksum_or_fingerprint": "b" * 64,
        "source_observed_at": "2026-11-29",
        "run_id": str(uuid4()),
        "agent_version": "inv-agent@1.0.0",
        "action_type": action_type,
        "proposed_qty": 50,
        "residual_shortage_qty": 0,
        "case_pack_qty": 10,
        "stock_feasible": True,
        "risk_classification": "MODERATE",
        "financial_status": "FINANCIALLY_BENEFICIAL",
        "source_location_id": "WH-01",
        "destination_location_id": "S01",
        "explanation": "Transfer 50 units from WH-01 to S01.",
    }


def _base_comm_source(eid: str, *, status: str = "ESTIMATE", proj: str = "5.50", prev: str = "6.00") -> dict:
    return {
        "source_record_id": eid,
        "source_table": "commodity.cost_estimate",
        "source_status": status,
        "source_checksum_or_fingerprint": "c" * 64,
        "source_observed_at": "2026-11-29",
        "commodity_id": "COCOA-ICE",
        "previous_unit_cost": prev,
        "projected_unit_cost": proj,
        "effective_saving_per_unit": "0.50",
        "cost_change_pct": "-8.3333",
        "supplier_pass_through": "0.5000",
        "earliest_applicable_date": "2026-11-20",
        "reason_codes": ["COST_DECREASE_ESTIMATE"],
    }


def test_01_three_linked_agents_with_genuine_contributions():
    cid, iid, eid = uuid4(), uuid4(), uuid4()
    st = run_commercial_agent(
        sku="SNK-004",
        category="snacks",
        world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"),
        match_price=Decimal("9.00"),
        unit_cost=Decimal("6.00"),
        projected_unit_cost=Decimal("5.50"),
        hold_demand=100,
        match_demand=150,
        available_inventory=150,
        location_stock={"WH-01": 100, "S01": 100},
        location_demand={"S01": 100},
        match_location_demand={"S01": 150},
        transfer_qty=50,
        transfer_lines=[("WH-01", "S01", 50, True)],
        transfer_cost_low=Decimal("5.00"),
        transfer_cost_high=Decimal("5.00"),
        competitive_ref_id=cid,
        inventory_ref_id=iid,
        commodity_ref_id=eid,
        competitive_source=_base_comp_source(str(cid)),
        inventory_source=_base_inv_source(str(iid)),
        commodity_source=_base_comm_source(str(eid), proj="5.50", prev="6.00"),
    )
    rec = st["recommendation"]
    snap = rec.evidence_snapshot
    assert snap["snapshot_schema_version"] == "2.0"
    by_a = _by_agent(snap["agent_contributions"])
    assert list(by_a.keys()) == ["competitive", "inventory", "commodity"]

    for agent_name in ("competitive", "inventory", "commodity"):
        assert by_a[agent_name]["link_status"] == "LINKED"
        assert by_a[agent_name]["source_availability"] == "AVAILABLE"
        assert by_a[agent_name]["consumption_status"] == "CONSUMED"
        assert by_a[agent_name]["influence_status"] == "INFLUENTIAL"

    assert by_a["competitive"]["source_record_id"] == str(cid)
    assert by_a["competitive"]["findings"]["competitor_id"] == "DISC"
    assert by_a["competitive"]["rationale"] == "Competitor DISC held 9.00 for 5 days."
    assert "EVALUATED_ALTERNATIVES" in by_a["competitive"]["influence_scope"]
    assert by_a["inventory"]["source_record_id"] == str(iid)
    assert by_a["inventory"]["findings"]["action_type"] == "TRANSFER"
    assert "EVALUATED_ALTERNATIVES" in by_a["inventory"]["influence_scope"]
    assert by_a["commodity"]["source_record_id"] == str(eid)
    assert by_a["commodity"]["findings"]["commodity_id"] == "COCOA-ICE"
    assert by_a["commodity"]["decision_usage"]["unit_cost_delta"] == "-0.50"
    assert by_a["commodity"]["influence_scope"] == ["EVALUATED_ALTERNATIVES"]
    assert "SELECTED_ACTION" not in by_a["commodity"]["influence_scope"]
    # Existing v1 snapshot keys preserved
    for key in ("world_version", "sku", "current_price", "match_price", "unit_cost", "policy_digest"):
        assert key in snap


def test_02_competitive_changes_selected_alternative():
    cid = uuid4()
    st = run_commercial_agent(
        sku="SNK-004",
        category="snacks",
        world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"),
        match_price=Decimal("9.00"),
        unit_cost=Decimal("5.00"),
        hold_demand=100,
        match_demand=160,
        available_inventory=200,
        competitive_ref_id=cid,
        competitive_source=_base_comp_source(str(cid)),
    )
    rec = st["recommendation"]
    assert rec.selected_action.value == "MATCH_COMPETITOR"
    comp = _by_agent(rec.evidence_snapshot["agent_contributions"])["competitive"]
    assert comp["influence_status"] == "INFLUENTIAL"
    assert comp["influence_scope"] == ["EVALUATED_ALTERNATIVES", "SELECTED_ACTION"]
    assert comp["decision_usage"]["selected_from_agent_option"] is True
    assert comp["decision_usage"]["agent_triggered_escalation"] is False
    assert "MATCH_COMPETITOR" in comp["decision_usage"]["evaluated_alternatives"]


def test_02b_competitive_evaluated_only_when_hold_selected():
    cid = uuid4()
    st = run_commercial_agent(
        sku="SNK-004",
        category="snacks",
        world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("0.99"),
        match_price=Decimal("0.91"),
        unit_cost=Decimal("0.70"),
        hold_demand=210,
        match_demand=210,
        available_inventory=183,
        competitive_ref_id=cid,
        competitive_source=_base_comp_source(str(cid)),
    )
    rec = st["recommendation"]
    assert rec.selected_action.value == "HOLD_CURRENT_PRICE"
    comp = _by_agent(rec.evidence_snapshot["agent_contributions"])["competitive"]
    assert comp["influence_status"] == "INFLUENTIAL"
    assert comp["influence_scope"] == ["EVALUATED_ALTERNATIVES"]
    assert "SELECTED_ACTION" not in comp["influence_scope"]
    assert comp["decision_usage"]["agent_triggered_escalation"] is False
    assert comp["decision_usage"]["recommendation_escalation_required"] is True


def test_03_inventory_triggers_feasibility_constraint():
    iid = uuid4()
    st = run_commercial_agent(
        sku="SNK-004",
        category="snacks",
        world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"),
        match_price=Decimal("10.00"),
        unit_cost=Decimal("6.00"),
        hold_demand=100,
        match_demand=100,
        available_inventory=60,
        transfer_qty=40,  # ungrounded (no transfer_lines) -> triggers UNGROUNDED_TRANSFER_QUANTITY_BLOCKED
        inventory_ref_id=iid,
        inventory_source=_base_inv_source(str(iid)),
    )
    rec = st["recommendation"]
    inv = _by_agent(rec.evidence_snapshot["agent_contributions"])["inventory"]
    assert inv["consumption_status"] == "CONSUMED"
    assert inv["influence_status"] == "INFLUENTIAL"
    assert "CONSTRAINTS" in inv["influence_scope"]
    assert "ESCALATION" in inv["influence_scope"]
    assert inv["decision_usage"]["agent_triggered_escalation"] is True
    assert "UNGROUNDED_TRANSFER_QUANTITY_BLOCKED" in inv["decision_usage"]["triggered_reason_codes"]


def test_04_commodity_consumed_without_measurable_cost_delta():
    eid = uuid4()
    st = run_commercial_agent(
        sku="SNK-004",
        category="snacks",
        world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"),
        match_price=Decimal("10.00"),
        unit_cost=Decimal("6.00"),
        projected_unit_cost=Decimal("6.00"),
        hold_demand=100,
        match_demand=100,
        available_inventory=100,
        commodity_ref_id=eid,
        commodity_source=_base_comm_source(str(eid), proj="6.00", prev="6.00"),
    )
    comm = _by_agent(st["recommendation"].evidence_snapshot["agent_contributions"])["commodity"]
    assert comm["link_status"] == "LINKED"
    assert comm["consumption_status"] == "CONSUMED"
    assert comm["influence_status"] == "NO_MEASURABLE_DELTA"
    assert comm["influence_scope"] == ["NONE"]
    assert comm["decision_usage"]["unit_cost_delta"] == "0.00"


def test_04b_commodity_zero_delta_does_not_claim_margin_floor_causation():
    eid = uuid4()
    st = run_commercial_agent(
        sku="SNK-004",
        category="snacks",
        world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"),
        match_price=Decimal("10.00"),
        unit_cost=Decimal("9.80"),
        projected_unit_cost=Decimal("9.80"),  # below margin floor already at baseline
        hold_demand=100,
        match_demand=100,
        available_inventory=100,
        commodity_ref_id=eid,
        commodity_source=_base_comm_source(str(eid), proj="9.80", prev="9.80"),
    )
    comm = _by_agent(st["recommendation"].evidence_snapshot["agent_contributions"])["commodity"]
    assert comm["influence_status"] == "NO_MEASURABLE_DELTA"
    assert comm["influence_scope"] == ["NONE"]
    assert "BELOW_MARGIN_FLOOR" not in comm["decision_usage"]["triggered_reason_codes"]
    assert comm["decision_usage"]["baseline_margin_floor_codes"] == ["BELOW_MARGIN_FLOOR"]


def test_05_commodity_recommendation_linked_separately_from_cost_estimate():
    eid, crid, qid = uuid4(), uuid4(), uuid4()
    comm_rec_src = {
        "source_record_id": str(crid),
        "source_table": "commodity.recommendation",
        "source_status": "PENDING",
        "source_checksum_or_fingerprint": "d" * 64,
        "source_observed_at": "2026-11-29",
        "commodity_id": "COCOA-ICE",
        "recommended_action": "COST_INCREASE_RISK",
        "risk_classification": "HIGH",
        "evidence_quality": "MEDIUM",
        "source_quote_ids": [str(qid)],
        "rationale": "Cocoa futures trended upward.",
    }
    st = run_commercial_agent(
        sku="SNK-004",
        category="snacks",
        world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"),
        match_price=Decimal("10.00"),
        unit_cost=Decimal("6.00"),
        projected_unit_cost=Decimal("6.25"),
        hold_demand=100,
        match_demand=100,
        available_inventory=100,
        commodity_ref_id=eid,
        commodity_source=_base_comm_source(str(eid), proj="6.25", prev="6.00"),
        commodity_recommendation_source=comm_rec_src,
    )
    rec = st["recommendation"]
    assert rec.commodity_ref_id == eid
    assert rec.commodity_ref_id != crid
    comm = _by_agent(rec.evidence_snapshot["agent_contributions"])["commodity"]
    assert comm["source_record_id"] == str(eid)
    assert comm["source_table"] == "commodity.cost_estimate"
    sec = comm["secondary_source_record"]
    assert sec is not None
    assert sec["source_record_id"] == str(crid)
    assert sec["source_table"] == "commodity.recommendation"
    assert sec["source_availability"] == "AVAILABLE"
    assert sec["consumption_status"] == "NOT_CONSUMED"
    assert str(qid) in sec["source_quote_ids"]


def test_06_agent_linked_but_not_consumed():
    iid, eid = uuid4(), uuid4()
    st = run_commercial_agent(
        sku="SNK-004",
        category="snacks",
        world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"),
        match_price=Decimal("10.00"),
        unit_cost=Decimal("6.00"),
        projected_unit_cost=None,
        hold_demand=100,
        match_demand=100,
        available_inventory=100,
        transfer_qty=0,
        inventory_ref_id=iid,
        commodity_ref_id=eid,
        inventory_source=_base_inv_source(str(iid), action_type="HOLD"),
        commodity_source=_base_comm_source(str(eid), proj=None),
    )
    by_a = _by_agent(st["recommendation"].evidence_snapshot["agent_contributions"])
    assert by_a["inventory"]["link_status"] == "LINKED"
    assert by_a["inventory"]["consumption_status"] == "NOT_CONSUMED"
    assert by_a["inventory"]["influence_status"] == "NOT_ASSESSED"
    assert by_a["inventory"]["influence_scope"] == []
    assert by_a["commodity"]["link_status"] == "LINKED"
    assert by_a["commodity"]["consumption_status"] == "NOT_CONSUMED"
    assert by_a["commodity"]["influence_status"] == "NOT_ASSESSED"
    assert by_a["commodity"]["influence_scope"] == []


def test_07_agent_unavailable():
    cid = uuid4()
    st = run_commercial_agent(
        sku="SNK-004",
        category="snacks",
        world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"),
        match_price=Decimal("9.50"),
        unit_cost=Decimal("6.00"),
        hold_demand=100,
        match_demand=100,
        available_inventory=100,
        competitive_ref_id=cid,
        competitive_source=None,
    )
    comp = _by_agent(st["recommendation"].evidence_snapshot["agent_contributions"])["competitive"]
    assert comp["link_status"] == "LINKED"
    assert comp["source_availability"] == "MISSING"
    assert "upstream_source_snapshot" in comp["missing_fields"]


def test_08_agent_not_linked():
    st = run_commercial_agent(
        sku="SNK-004",
        category="snacks",
        world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"),
        match_price=Decimal("10.00"),
        unit_cost=Decimal("6.00"),
        hold_demand=100,
        match_demand=100,
        available_inventory=100,
    )
    by_a = _by_agent(st["recommendation"].evidence_snapshot["agent_contributions"])
    for agent_name in ("competitive", "inventory", "commodity"):
        assert by_a[agent_name]["link_status"] == "NOT_LINKED"
        assert by_a[agent_name]["source_availability"] == "NOT_APPLICABLE"
        assert by_a[agent_name]["consumption_status"] == "NOT_CONSUMED"
        assert by_a[agent_name]["influence_status"] == "NOT_ASSESSED"
        assert by_a[agent_name]["influence_scope"] == []


def test_09_missing_upstream_evidence_fields_and_malformed_jsonb():
    cid = uuid4()
    sparse_comp_row = {
        "id": cid,
        "status": "PENDING",
        "scope": {"sku": "SNK-004"},
        "proposal": {"new_price": "9.50"},
        "evidence": {"unexpected": "dict"},  # malformed non-list JSONB like Phase 5D
        "narrative": None,
        "as_of_date": date(2026, 11, 29),
        "expires_at": None,
        "created_at": datetime(2026, 11, 29, tzinfo=UTC),
        "data_snapshot_id": "w1@2026-11-29",
        "action_type": "COMPETITIVE_RESPONSE",
        "content_checksum": None,
        "recommendation_evidence_fingerprint": None,
        "data_fingerprint": None,
    }
    extracted = _extract_competitive_source(sparse_comp_row)
    assert extracted["evidence_malformed"] is True
    assert extracted["competitor_id"] is None
    assert extracted["rationale"] is None

    st = run_commercial_agent(
        sku="SNK-004",
        category="snacks",
        world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"),
        match_price=Decimal("9.50"),
        unit_cost=Decimal("6.00"),
        hold_demand=100,
        match_demand=100,
        available_inventory=100,
        competitive_ref_id=cid,
        competitive_source=extracted,
    )
    comp = _by_agent(st["recommendation"].evidence_snapshot["agent_contributions"])["competitive"]
    assert comp["source_availability"] == "MALFORMED"
    # Secondary evidence array corruption does NOT negate consumption of proposal.new_price
    assert comp["consumption_status"] == "CONSUMED"
    assert comp["influence_status"] == "INFLUENTIAL"
    assert "EVALUATED_ALTERNATIVES" in comp["influence_scope"]
    assert comp["decision_usage"]["malformed_fields"] == ["evidence_refs"]
    for field in ("competitor_id", "gap_pct", "persistent_days", "rationale", "source_checksum_or_fingerprint"):
        assert field in comp["missing_fields"]


def test_10b_unknown_source_status_reports_unknown_availability():
    cid = uuid4()
    st = run_commercial_agent(
        sku="SNK-004",
        category="snacks",
        world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"),
        match_price=Decimal("10.00"),
        unit_cost=Decimal("6.00"),
        hold_demand=100,
        match_demand=100,
        available_inventory=100,
        competitive_ref_id=cid,
        competitive_source=_base_comp_source(str(cid), status="UNRECOGNIZED_STATUS"),
    )
    comp = _by_agent(st["recommendation"].evidence_snapshot["agent_contributions"])["competitive"]
    assert comp["source_availability"] == "UNKNOWN"


def test_10_superseded_upstream_evidence():
    cid, iid, eid = uuid4(), uuid4(), uuid4()
    st = run_commercial_agent(
        sku="SNK-004",
        category="snacks",
        world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"),
        match_price=Decimal("9.00"),
        unit_cost=Decimal("6.00"),
        projected_unit_cost=Decimal("6.00"),
        hold_demand=100,
        match_demand=100,
        available_inventory=100,
        competitive_ref_id=cid,
        inventory_ref_id=iid,
        commodity_ref_id=eid,
        competitive_source=_base_comp_source(str(cid), status="SUPERSEDED"),
        inventory_source=_base_inv_source(str(iid), status="EXPIRED"),
        commodity_source=_base_comm_source(str(eid), status="STALE"),
    )
    by_a = _by_agent(st["recommendation"].evidence_snapshot["agent_contributions"])
    for agent_name in ("competitive", "inventory", "commodity"):
        assert by_a[agent_name]["source_availability"] == "STALE"


def test_11_historical_v1_snapshot_reconstruction():
    cid, iid, eid = uuid4(), uuid4(), uuid4()
    v1_row = {
        "recommendation_id": uuid4(),
        "competitive_ref_id": cid,
        "inventory_ref_id": iid,
        "commodity_ref_id": eid,
        "selected_action": "HOLD_CURRENT_PRICE",
        "stock_feasible": False,
        "escalation_required": True,
        "reason_codes": ["INVENTORY_SHORTAGE"],
        "alternatives": [
            {"action_type": "HOLD_CURRENT_PRICE", "reason_codes": ["INVENTORY_SHORTAGE"]},
            {"action_type": "MATCH_COMPETITOR", "reason_codes": ["INVENTORY_SHORTAGE"]},
        ],
        "evidence_snapshot": {
            "evidence_origin": "POSTGRESQL",
            "current_price": "0.99",
            "match_price": "0.91",
            "unit_cost": "0.7000",
            "projected_unit_cost": "0.7000",
            "hold_demand": 210,
            "match_demand": 210,
            "available_inventory": 183,
            "transfer_qty": 0,
            "transfer_lines": None,
            "competitive_ref_id": str(cid),
            "inventory_ref_id": str(iid),
            "commodity_ref_id": str(eid),
        },
    }
    res = normalize_agent_contributions_from_row(v1_row)
    assert res["snapshot_schema_version"] == "1.0"
    assert res["provenance_diagnostics"] == []
    by_a = _by_agent(res["agent_contributions"])
    assert by_a["competitive"]["source_availability"] == "NOT_SNAPSHOTTED"
    assert by_a["competitive"]["consumption_status"] == "CONSUMED"
    assert by_a["competitive"]["influence_status"] == "INFLUENTIAL"
    assert by_a["competitive"]["influence_scope"] == ["EVALUATED_ALTERNATIVES"]
    assert by_a["competitive"]["decision_usage"]["agent_triggered_escalation"] is False
    assert "source_status" in by_a["competitive"]["missing_fields"]
    # v1 inventory cannot prove whether shortage came from linked recommendation vs baseline stock
    assert by_a["inventory"]["source_availability"] == "NOT_SNAPSHOTTED"
    assert by_a["inventory"]["consumption_status"] == "NOT_CONSUMED"
    assert by_a["inventory"]["influence_status"] == "INDETERMINATE"
    assert by_a["inventory"]["influence_scope"] == []
    assert by_a["commodity"]["source_availability"] == "NOT_SNAPSHOTTED"
    assert by_a["commodity"]["consumption_status"] == "CONSUMED"
    assert by_a["commodity"]["influence_status"] == "NO_MEASURABLE_DELTA"
    assert by_a["commodity"]["influence_scope"] == ["NONE"]
    assert "commodity_recommendation_id" in by_a["commodity"]["missing_fields"]


def test_13_malformed_snapshot_handling():
    # Non-dict snapshot
    res_bad_snap = normalize_agent_contributions_from_row({
        "competitive_ref_id": uuid4(),
        "inventory_ref_id": None,
        "commodity_ref_id": None,
        "evidence_snapshot": "not-json-object",
    })
    assert res_bad_snap["snapshot_schema_version"] == "unknown"
    assert all(c["source_availability"] == "MALFORMED" for c in res_bad_snap["agent_contributions"])

    # v2 snapshot with non-list agent_contributions
    res_bad_v2 = normalize_agent_contributions_from_row({
        "competitive_ref_id": None,
        "inventory_ref_id": None,
        "commodity_ref_id": None,
        "evidence_snapshot": {"snapshot_schema_version": "2.0", "agent_contributions": {"bad": True}},
    })
    assert res_bad_v2["snapshot_schema_version"] == "2.0"
    assert all(c["source_availability"] == "MALFORMED" for c in res_bad_v2["agent_contributions"])

    # v2 snapshot with one corrupt agent entry
    res_partial = normalize_agent_contributions_from_row({
        "competitive_ref_id": uuid4(),
        "inventory_ref_id": None,
        "commodity_ref_id": None,
        "evidence_snapshot": {
            "snapshot_schema_version": "2.0",
            "agent_contributions": [{"agent": "competitive", "link_status": "BOGUS_ENUM"}],
        },
    })
    by_a = _by_agent(res_partial["agent_contributions"])
    assert by_a["competitive"]["source_availability"] == "MALFORMED"
    assert by_a["inventory"]["source_availability"] == "MALFORMED"
    assert res_partial["provenance_diagnostics"]

    # v2 snapshot with unknown agent name, non-mapping item, and duplicate entry
    valid_inv = {
        "agent": "inventory",
        "source_record_id": None,
        "source_table": "inventory.recommendation",
        "link_status": "NOT_LINKED",
        "source_availability": "NOT_APPLICABLE",
        "consumption_status": "NOT_CONSUMED",
        "influence_status": "NOT_ASSESSED",
        "influence_scope": [],
    }
    res_diag = normalize_agent_contributions_from_row({
        "competitive_ref_id": None,
        "inventory_ref_id": None,
        "commodity_ref_id": None,
        "evidence_snapshot": {
            "snapshot_schema_version": "2.0",
            "agent_contributions": [
                "not-an-object",
                {"agent": "promotion_agent"},
                valid_inv,
                valid_inv,
            ],
        },
    })
    joined = " | ".join(res_diag["provenance_diagnostics"])
    assert "not a JSON object" in joined
    assert "unknown agent 'promotion_agent'" in joined
    assert "duplicate agent_contributions entry for 'inventory'" in joined
    assert _by_agent(res_diag["agent_contributions"])["inventory"]["source_availability"] == "MALFORMED"
    assert "provenance_diagnostics" in res_diag["agent_contributions"][0]["decision_usage"]


def test_15_api_response_compatibility_with_frontend():
    rec_id = uuid4()
    st = run_commercial_agent(
        sku="SNK-004",
        category="snacks",
        world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"),
        match_price=Decimal("9.00"),
        unit_cost=Decimal("6.00"),
        projected_unit_cost=Decimal("5.80"),
        hold_demand=100,
        match_demand=100,
        available_inventory=100,
        competitive_ref_id=uuid4(),
        commodity_ref_id=uuid4(),
    )
    rec = st["recommendation"]
    fake_row = {
        "recommendation_id": str(rec_id),
        "run_id": str(rec.run_id),
        "world_version": rec.world_version,
        "scenario_id": rec.scenario_id,
        "sku": rec.sku,
        "category": rec.category,
        "location_scope": rec.location_scope,
        "origin_date": str(rec.origin_date),
        "selected_action": rec.selected_action.value,
        "alternatives": [a.model_dump(mode="json") for a in rec.alternatives],
        "revenue_impact_vs_hold": str(rec.revenue_impact_vs_hold),
        "gross_margin_impact_vs_hold": str(rec.gross_margin_impact_vs_hold),
        "net_contribution_low": str(rec.net_contribution_low),
        "net_contribution_high": str(rec.net_contribution_high),
        "stock_feasible": rec.stock_feasible,
        "financial_status": rec.financial_status.value,
        "risk_classification": rec.risk_classification.value,
        "assumption_sensitive": rec.assumption_sensitive,
        "escalation_required": rec.escalation_required,
        "status": rec.status.value,
        "execution_status": rec.execution_status.value,
        "explanation": rec.explanation,
        "competitive_ref_id": str(rec.competitive_ref_id),
        "inventory_ref_id": None,
        "commodity_ref_id": str(rec.commodity_ref_id),
        "policy_version": rec.policy_version,
        "calculation_version": rec.calculation_version,
        "evidence_fingerprint": rec.evidence_fingerprint,
        "content_checksum": rec.content_checksum,
        "reason_codes": list(rec.reason_codes),
        "assumptions": list(rec.assumptions),
        "evidence_snapshot": rec.evidence_snapshot,
    }
    app = create_app("postgresql://unused:unused@127.0.0.1:5433/unused", auth_mode="demo")
    client = TestClient(app)
    hdr = {"X-UC4-Demo-Principal": "demo.pricing.manager"}
    from unittest.mock import MagicMock
    with (
        patch("api.main.get_engine", return_value=MagicMock()),
        patch("infra.commercial_decision_store.get_escalation_states", return_value={}),
        patch("infra.commercial_decision_store.get_recommendation", return_value=fake_row),
    ):
        r_det = client.get(f"/api/commercial/recommendations/{rec_id}", headers=hdr)
        r_ev = client.get(f"/api/commercial/recommendations/{rec_id}/evidence", headers=hdr)

    assert r_det.status_code == 200
    det = r_det.json()
    for legacy_key in (
        "recommendation_id", "selected_action", "alternatives", "status",
        "execution_status", "content_checksum", "evidence_fingerprint",
        "competitive_ref_id", "inventory_ref_id", "commodity_ref_id",
        "evidence_snapshot", "data_classification",
    ):
        assert legacy_key in det
    assert det["provenance_schema_version"] == "2.0"
    assert len(det["agent_contributions"]) == 3

    assert r_ev.status_code == 200
    ev = r_ev.json()
    for legacy_key in (
        "recommendation_id", "world_version", "scenario_id", "origin_date",
        "competitive_ref_id", "inventory_ref_id", "commodity_ref_id",
        "policy_version", "calculation_version", "evidence_fingerprint",
        "content_checksum", "assumptions", "evidence_snapshot", "data_classification",
    ):
        assert legacy_key in ev
    assert ev["provenance_schema_version"] == "2.0"
    assert len(ev["agent_contributions"]) == 3
