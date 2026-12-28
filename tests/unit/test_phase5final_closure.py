"""Phase 5-FINAL permanent unit tests covering P01, P04, P08, P10, P11."""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import combinations
from uuid import uuid4

import pytest

from agents.commercial.graph import run_commercial_agent
from agents.promotion.graph import run_promotion_agent
from contracts.commercial_decisions import CommercialActionType
from contracts.promotion import FundingTerms, HalfOpenWindow
from engines.commercial_provenance import normalize_agent_contributions_from_row
from engines.promotion import (
    evaluate_candidate_eligibility,
    evaluate_promotion_economics,
    solve_promotion_portfolio,
)


def _promo_base(**over):
    kw = dict(
        world_version="w1-p5f",
        scenario_id="baseline",
        campaign_ref="CAMP-P5F",
        campaign_revision=1,
        category="snacks",
        sku="SKU-P5F",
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
    )
    kw.update(over)
    return kw


def test_p01_generate_grid_requires_explicit_validated_demand() -> None:
    with pytest.raises(ValueError, match="GRID_DEMAND_EVIDENCE_REQUIRED"):
        run_promotion_agent(**_promo_base(generate_grid=True))

    with pytest.raises(ValueError, match="CONFLICTING_DUPLICATE_DISCOUNT_KEY"):
        run_promotion_agent(
            **_promo_base(
                generate_grid=True,
                grid_demand_by_discount={"10.0": 150, "10.00": 160},  # type: ignore[dict-item]
            )
        )

    with pytest.raises(ValueError, match="INVALID_GRID_DEMAND"):
        run_promotion_agent(
            **_promo_base(
                generate_grid=True,
                grid_demand_by_discount={Decimal("10.0"): True},  # type: ignore[dict-item]
            )
        )


@pytest.mark.parametrize(
    "demand,stock,cannib,fund_unit,fund_cap,fund_ver,exp_net,exp_delta",
    [
        (125, 200, "0.00", "0.00", None, False, "355.00", "-45.00"),
        (140, 200, "0.00", "0.00", None, False, "400.00", "0.00"),
        (141, 200, "0.00", "0.00", None, False, "403.00", "3.00"),
        (150, 200, "0.00", "0.00", None, False, "430.00", "30.00"),
        (150, 130, "0.00", "0.00", None, False, "370.00", "-30.00"),
        (125, 200, "0.00", "0.50", "25.00", True, "380.00", "-20.00"),
        (150, 200, "35.00", "0.00", None, False, "395.00", "-5.00"),
    ],
)
def test_p04_mandatory_independent_financial_fixtures(
    demand, stock, cannib, fund_unit, fund_cap, fund_ver, exp_net, exp_delta
) -> None:
    funding = FundingTerms(
        per_unit_funding=Decimal(fund_unit),
        cap_amount=Decimal(fund_cap) if fund_cap is not None else None,
        verified=fund_ver,
        currency="GBP",
    )
    econ = evaluate_promotion_economics(
        regular_price=Decimal("10.00"),
        promo_price=Decimal("9.00"),
        unit_cost=Decimal("6.00"),
        baseline_fulfilled_units=100,
        expected_demand_units=demand,
        available_stock_units=stock,
        incremental_fixed_cost=Decimal("20.00"),
        cannibalization_cost=Decimal(cannib),
        funding=funding,
        currency="GBP",
    )
    assert econ.net_contribution == Decimal(exp_net)
    assert econ.delta_vs_baseline == Decimal(exp_delta)


def test_p08_three_by_170_against_500_matches_brute_force_oracle() -> None:
    win = HalfOpenWindow(start_date=date(2026, 12, 1), end_date=date(2026, 12, 8))
    cands = [
        evaluate_candidate_eligibility(
            candidate_id=f"C-{i}",
            sku=f"SKU-{i}",
            category="snacks",
            store_scope="ALL",
            window=win,
            regular_price=Decimal("10.00"),
            promo_price=Decimal("9.00"),
            unit_cost=Decimal("6.00"),
            baseline_fulfilled_units=100,
            expected_demand_units=150,
            available_stock_units=200,
            incremental_fixed_cost=Decimal("20.00"),  # exposure = 20 + 150*1 = 170
        )
        for i in range(1, 4)
    ]
    # Independent brute-force check over all subsets <= 500
    best_delta = Decimal("-1")
    best_count = 0
    for r in range(len(cands) + 1):
        for subset in combinations(cands, r):
            if sum((c.economics.budget_exposure for c in subset), Decimal("0")) <= Decimal("500.00"):
                d = sum((c.economics.delta_vs_baseline for c in subset), Decimal("0"))
                if d > best_delta:
                    best_delta = d
                    best_count = len(subset)
    assert best_count == 2 and best_delta == Decimal("60.00")

    plan = solve_promotion_portfolio(cands, budget_limit=Decimal("500.00"), cooldown_days=14, max_exact=12)
    assert plan.solver_used == "EXACT_ENUMERATION"
    assert plan.is_optimal_proven is True
    assert len(plan.selected_candidate_ids) == 2
    assert plan.budget_used == Decimal("340.00")
    assert plan.total_delta_vs_baseline == Decimal("60.00")


def test_p10_retain_baseline_is_diagnostic_inadmissible() -> None:
    promo_src = {
        "source_record_id": str(uuid4()),
        "source_table": "promotion.recommendation",
        "source_status": "PENDING",
        "campaign_ref": "CAMP-RB",
        "campaign_revision": 1,
        "action": "RETAIN_BASELINE",
        "currency": "GBP",
        "store_scope": "ALL",
        "window_start": "2026-12-01",
        "window_end": "2026-12-08",
        "business_date": "2026-11-29",
        "regular_price": "10.00",
        "promo_price": "9.00",
        "incremental_fixed_cost": "20.00",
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
        "requires_escalation": False,
        "content_checksum": "a" * 64,
        "evidence_fingerprint": "b" * 64,
    }
    rec = run_commercial_agent(
        sku="SKU-RB",
        category="snacks",
        world_version="w1-p5f",
        scenario_id="baseline",
        location_scope="NATIONAL",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"),
        match_price=Decimal("10.00"),
        unit_cost=Decimal("6.00"),
        hold_demand=100,
        match_demand=100,
        available_inventory=200,
        promotion_ref_id=uuid4(),
        promotion_source=promo_src,
    )["recommendation"]
    assert rec.selected_action == CommercialActionType.HOLD_CURRENT_PRICE
    p_alt = next(a for a in rec.alternatives if a.action_type == CommercialActionType.PROMOTE)
    assert p_alt.admissible is False
    assert "PROMOTION_UPSTREAM_RETAIN_BASELINE" in p_alt.reason_codes


def test_p11_four_specialist_provenance_and_legacy_three_agent_compat() -> None:
    promo_id = uuid4()
    promo_src = {
        "source_record_id": str(promo_id),
        "source_table": "promotion.recommendation",
        "source_status": "PENDING",
        "campaign_ref": "CAMP-PROV",
        "campaign_revision": 1,
        "action": "ESCALATE_REVIEW",
        "currency": "GBP",
        "store_scope": "ALL",
        "window_start": "2026-12-01",
        "window_end": "2026-12-08",
        "business_date": "2026-11-29",
        "regular_price": "10.00",
        "promo_price": "9.00",
        "incremental_fixed_cost": "20.00",
        "funding_applied": "0.00",
        "verified_funding_applied": "0.00",
        "available_stock_units": 200,
        "fulfilled_units": 150,
        "expected_demand_units": 150,
        "baseline_fulfilled_units": 100,
        "requires_escalation": True,
        "content_checksum": "c" * 64,
        "evidence_fingerprint": "d" * 64,
    }
    rec4 = run_commercial_agent(
        sku="SKU-4SP",
        category="snacks",
        world_version="w1-p5f",
        scenario_id="baseline",
        location_scope="NATIONAL",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"),
        match_price=Decimal("10.00"),
        unit_cost=Decimal("6.00"),
        hold_demand=100,
        match_demand=100,
        available_inventory=200,
        promotion_ref_id=promo_id,
        promotion_source=promo_src,
    )["recommendation"]
    agents4 = [c["agent"] for c in rec4.evidence_snapshot["agent_contributions"]]
    assert agents4 == ["competitive", "inventory", "commodity", "promotion"]
    norm4 = normalize_agent_contributions_from_row({"evidence_snapshot": rec4.evidence_snapshot})
    assert [c["agent"] for c in norm4["agent_contributions"]] == ["competitive", "inventory", "commodity", "promotion"]

    rec3 = run_commercial_agent(
        sku="SKU-3SP",
        category="snacks",
        world_version="w1-p5f",
        scenario_id="baseline",
        location_scope="NATIONAL",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"),
        match_price=Decimal("10.00"),
        unit_cost=Decimal("6.00"),
        hold_demand=100,
        match_demand=100,
        available_inventory=200,
    )["recommendation"]
    assert [c["agent"] for c in rec3.evidence_snapshot["agent_contributions"]] == ["competitive", "inventory", "commodity"]
    norm3 = normalize_agent_contributions_from_row({"evidence_snapshot": rec3.evidence_snapshot})
    assert [c["agent"] for c in norm3["agent_contributions"]] == ["competitive", "inventory", "commodity"]
