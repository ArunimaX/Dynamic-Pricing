"""Phase 5-R4 permanent unit tests for selected-candidate budget, fingerprinting,
scope/multi-selection guards, and Commercial Decision FR-4.06 promotion economics.
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from agents.commercial.graph import run_commercial_agent
from agents.promotion.graph import run_promotion_agent
from contracts.commercial_decisions import CommercialActionType
from contracts.promotion import FundingTerms, HalfOpenWindow, PromotionAction
from engines.commercial_decision import evaluate_commercial_alternative
from engines.promotion import evaluate_candidate_eligibility
from infra.promotion_store import _rec_budget_exposure


def _promo_base(**over):
    kw = dict(
        world_version="w1-r4",
        scenario_id="baseline",
        campaign_ref="CAMP-R4",
        campaign_revision=1,
        category="snacks",
        sku="SKU-R4",
        store_scope="ALL",
        business_date=date(2026, 11, 29),
        knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
        window=HalfOpenWindow(start_date=date(2026, 12, 1), end_date=date(2026, 12, 8)),
        regular_price=Decimal("10.00"),
        promo_price=Decimal("9.00"),
        unit_cost=Decimal("6.00"),
        baseline_fulfilled_units=100,
        expected_demand_units=150,
        available_stock_units=200,
        incremental_fixed_cost=Decimal("20.00"),
        price_match_active=False,
    )
    kw.update(over)
    return kw


def _promo_source(fixed_cost: str, action: str = "ESCALATE_REVIEW") -> dict[str, object]:
    return {
        "source_record_id": str(uuid4()),
        "source_table": "promotion.recommendation",
        "source_status": "PENDING",
        "campaign_ref": "CAMP-R4-COMM",
        "campaign_revision": 1,
        "action": action,
        "currency": "GBP",
        "store_scope": "ALL",
        "window_start": "2026-12-01",
        "window_end": "2026-12-08",
        "business_date": "2026-11-29",
        "regular_price": "10.00",
        "promo_price": "9.00",
        "incremental_fixed_cost": fixed_cost,
        "funding_applied": "0.00",
        "verified_funding_applied": "0.00",
        "available_stock_units": 200,
        "fulfilled_units": 150,
        "expected_demand_units": 150,
        "baseline_fulfilled_units": 100,
        "incremental_logistics_cost": "0.00",
        "cannibalization_cost": "0.00",
        "post_event_displacement_cost": "0.00",
        "evidenced_halo_benefit": "0.00",
        "requires_escalation": True,
        "content_checksum": "a" * 64,
        "evidence_fingerprint": "b" * 64,
    }


def _comm_base(**over):
    kw = dict(
        sku="SKU-R4-C",
        category="snacks",
        world_version="w1-r4",
        scenario_id="baseline",
        location_scope="NATIONAL",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"),
        match_price=Decimal("10.00"),
        unit_cost=Decimal("6.00"),
        hold_demand=100,
        match_demand=100,
        available_inventory=200,
    )
    kw.update(over)
    return kw


def test_r4_selected_exposure_and_winning_fee_fingerprint() -> None:
    win = HalfOpenWindow(start_date=date(2026, 12, 1), end_date=date(2026, 12, 8))
    w20 = evaluate_candidate_eligibility(
        candidate_id="WIN-175",
        sku="SKU-R4",
        category="snacks",
        store_scope="ALL",
        window=win,
        regular_price=Decimal("10.00"),
        promo_price=Decimal("9.00"),
        unit_cost=Decimal("6.00"),
        baseline_fulfilled_units=100,
        expected_demand_units=175,
        available_stock_units=200,
        incremental_fixed_cost=Decimal("20.00"),
    )
    w30 = evaluate_candidate_eligibility(
        candidate_id="WIN-175",
        sku="SKU-R4",
        category="snacks",
        store_scope="ALL",
        window=win,
        regular_price=Decimal("10.00"),
        promo_price=Decimal("9.00"),
        unit_cost=Decimal("6.00"),
        baseline_fulfilled_units=100,
        expected_demand_units=175,
        available_stock_units=200,
        incremental_fixed_cost=Decimal("30.00"),
    )
    rec20 = run_promotion_agent(**_promo_base(extra_candidates=[w20]))["recommendation"]
    rec30 = run_promotion_agent(**_promo_base(extra_candidates=[w30]))["recommendation"]
    assert rec20.alternatives[0].is_selected is False
    assert _rec_budget_exposure(rec20) == Decimal("195.00")
    assert rec20.delta_vs_baseline == Decimal("105.00")
    assert rec20.evidence_fingerprint != rec30.evidence_fingerprint
    assert rec20.content_checksum != rec30.content_checksum


def test_r4_mixed_scope_and_multi_selection_rejected() -> None:
    win = HalfOpenWindow(start_date=date(2026, 12, 1), end_date=date(2026, 12, 8))
    other_scope = evaluate_candidate_eligibility(
        candidate_id="OTHER-SCOPE",
        sku="SKU-OTHER",
        category="snacks",
        store_scope="ALL",
        window=win,
        regular_price=Decimal("10.00"),
        promo_price=Decimal("9.00"),
        unit_cost=Decimal("6.00"),
        baseline_fulfilled_units=100,
        expected_demand_units=175,
        available_stock_units=200,
        incremental_fixed_cost=Decimal("20.00"),
    )
    # Primary vetoed by price_match_active -> only other_scope selected (len==1), hitting CANDIDATE_SCOPE_MISMATCH
    with pytest.raises(ValueError, match="CANDIDATE_SCOPE_MISMATCH"):
        run_promotion_agent(**_promo_base(price_match_active=True, extra_candidates=[other_scope]))

    # Two disjoint eligible windows on same SKU -> len(selected_set)==2, hitting MULTIPLE_LINES_REQUIRE_PORTFOLIO_PERSISTENCE
    other_win = evaluate_candidate_eligibility(
        candidate_id="DISJOINT-WIN",
        sku="SKU-R4",
        category="snacks",
        store_scope="ALL",
        window=HalfOpenWindow(start_date=date(2026, 12, 25), end_date=date(2027, 1, 1)),
        regular_price=Decimal("10.00"),
        promo_price=Decimal("9.00"),
        unit_cost=Decimal("6.00"),
        baseline_fulfilled_units=100,
        expected_demand_units=150,
        available_stock_units=200,
        incremental_fixed_cost=Decimal("20.00"),
    )
    with pytest.raises(ValueError, match="MULTIPLE_LINES_REQUIRE_PORTFOLIO_PERSISTENCE"):
        run_promotion_agent(**_promo_base(extra_candidates=[other_win]))


def test_r4_veto_explanation_reports_selected_none() -> None:
    rec = run_promotion_agent(**_promo_base(price_match_active=True))["recommendation"]
    assert rec.action == PromotionAction.VETO_POLICY
    assert "selected=NONE" in rec.explanation
    assert all(not a.is_selected for a in rec.alternatives)


def test_r4_commercial_promotion_reversal_fixed_20_vs_60() -> None:
    rec_a = run_commercial_agent(**_comm_base(
        promotion_ref_id=uuid4(),
        promotion_source=_promo_source("20.00"),
    ))["recommendation"]
    rec_b = run_commercial_agent(**_comm_base(
        promotion_ref_id=uuid4(),
        promotion_source=_promo_source("60.00"),
    ))["recommendation"]

    assert rec_a.selected_action == CommercialActionType.PROMOTE
    assert rec_a.net_contribution_low == Decimal("30.00")
    assert rec_a.net_contribution_high == Decimal("30.00")
    assert "PROMOTION_ALTERNATIVE_SELECTED" in rec_a.reason_codes

    assert rec_b.selected_action == CommercialActionType.HOLD_CURRENT_PRICE
    assert rec_b.escalation_required is True
    promo_alt_b = next(a for a in rec_b.alternatives if a.action_type == CommercialActionType.PROMOTE)
    assert promo_alt_b.net_incremental_impact_low == Decimal("-10.00")
    assert rec_a.evidence_fingerprint != rec_b.evidence_fingerprint


def test_r4_commercial_without_promotion_keeps_clean_snapshot() -> None:
    rec = run_commercial_agent(**_comm_base())["recommendation"]
    assert "promotion_ref_id" not in rec.evidence_snapshot
    assert "promotion_source" not in rec.evidence_snapshot
    assert all(a.action_type != CommercialActionType.PROMOTE for a in rec.alternatives)


def test_r4_verified_funding_and_veto_guard_in_commercial() -> None:
    alt = evaluate_commercial_alternative(
        action_type=CommercialActionType.PROMOTE,
        price=Decimal("9.00"),
        unit_cost=Decimal("6.00"),
        expected_demand_units=150,
        available_inventory_units=200,
        hold_product_contribution=Decimal("400.00"),
        incremental_halo_margin=Decimal("0.00"),
        verified_funding=Decimal("15.00"),
        incremental_handling_cost=Decimal("60.00"),
    )
    # delta_c = 450 - 400 = 50; + 15 funding - 60 fixed = +5.00
    assert alt.incremental_halo_margin == Decimal("0.00")
    assert alt.net_incremental_impact_low == Decimal("5.00")

    veto_rec = run_commercial_agent(**_comm_base(
        promotion_ref_id=uuid4(),
        promotion_source=_promo_source("20.00", action="VETO_MARGIN"),
    ))["recommendation"]
    assert veto_rec.selected_action == CommercialActionType.HOLD_CURRENT_PRICE
    assert all(a.action_type != CommercialActionType.PROMOTE for a in veto_rec.alternatives)
    assert "PROMOTION_UPSTREAM_VETO_MARGIN" in veto_rec.reason_codes
