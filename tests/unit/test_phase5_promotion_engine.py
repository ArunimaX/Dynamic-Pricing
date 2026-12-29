"""Unit tests for engines.promotion including all Section 3 controls and Phase 5-R2 probes."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import pytest

from contracts.promotion import FundingTerms, HalfOpenWindow, PromotionAction, PromotionDecisionRequest
from engines.promotion import (
    decide_action,
    evaluate_candidate_eligibility,
    evaluate_promotion_economics,
    generate_promotion_grid,
    load_promotion_policy,
    solve_promotion_portfolio,
)


@pytest.mark.parametrize(
    "q,exp_rev,exp_net,exp_delta",
    [
        (125, Decimal("1125.00"), Decimal("355.00"), Decimal("-45.00")),
        (140, Decimal("1260.00"), Decimal("400.00"), Decimal("0.00")),
        (141, Decimal("1269.00"), Decimal("403.00"), Decimal("3.00")),
        (150, Decimal("1350.00"), Decimal("430.00"), Decimal("30.00")),
    ],
)
def test_required_independent_numerical_fixtures(q: int, exp_rev: Decimal, exp_net: Decimal, exp_delta: Decimal) -> None:
    econ = evaluate_promotion_economics(
        regular_price=Decimal("10.00"),
        promo_price=Decimal("9.00"),
        unit_cost=Decimal("6.00"),
        baseline_fulfilled_units=100,
        expected_demand_units=q,
        available_stock_units=1000,
        incremental_fixed_cost=Decimal("20.00"),
    )
    assert econ.baseline_revenue == Decimal("1000.00")
    assert econ.baseline_contribution == Decimal("400.00")
    assert econ.promo_revenue == exp_rev
    assert econ.net_contribution == exp_net
    assert econ.delta_vs_baseline == exp_delta
    assert econ.break_even_units == 140
    assert econ.first_strictly_profitable_units == 141
    assert econ.classification == "ESTIMATE"


def test_stock_cap_funding_cap_and_cannibalization_fixtures() -> None:
    e_stock = evaluate_promotion_economics(
        regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
        baseline_fulfilled_units=100, expected_demand_units=150, available_stock_units=130,
        incremental_fixed_cost=Decimal("20.00"),
    )
    assert e_stock.fulfilled_units == 130
    assert e_stock.unmet_demand_units == 20
    assert e_stock.net_contribution == Decimal("370.00")
    assert e_stock.delta_vs_baseline == Decimal("-30.00")

    f_terms = FundingTerms(per_unit_funding=Decimal("0.50"), cap_amount=Decimal("25.00"), verified=True, currency="GBP")
    e_fund = evaluate_promotion_economics(
        regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
        baseline_fulfilled_units=100, expected_demand_units=125, available_stock_units=1000,
        incremental_fixed_cost=Decimal("20.00"), funding=f_terms,
    )
    assert e_fund.verified_funding_applied == Decimal("25.00")
    assert e_fund.net_contribution == Decimal("380.00")
    assert e_fund.delta_vs_baseline == Decimal("-20.00")

    e_can = evaluate_promotion_economics(
        regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
        baseline_fulfilled_units=100, expected_demand_units=150, available_stock_units=1000,
        incremental_fixed_cost=Decimal("20.00"), cannibalization_cost=Decimal("35.00"),
    )
    assert e_can.net_contribution == Decimal("395.00")
    assert e_can.delta_vs_baseline == Decimal("-5.00")


def test_r2_all_nine_probe_regressions() -> None:
    win = HalfOpenWindow(start_date=date(2026, 12, 1), end_date=date(2026, 12, 8))
    base = dict(
        regular_price=Decimal("10"), promo_price=Decimal("9"), unit_cost=Decimal("6"),
        baseline_fulfilled_units=100, expected_demand_units=150, available_stock_units=1000,
        incremental_fixed_cost=Decimal("20"),
    )
    # 1. Price unchanged rejected for TPR
    with pytest.raises(ValueError, match="NOT_A_PRICE_REDUCTION"):
        evaluate_candidate_eligibility(candidate_id="A", sku="S", category="snacks", store_scope="ALL", window=win, **{**base, "promo_price": Decimal("10")})
    # 2. Negative cannibalization rejected
    with pytest.raises(ValueError, match="NEGATIVE_COST_OR_ADJUSTMENT"):
        evaluate_candidate_eligibility(candidate_id="A", sku="S", category="snacks", store_scope="ALL", window=win, **{**base, "expected_demand_units": 125, "cannibalization_cost": Decimal("-50")})
    # 3. Unapproved price ending rejected
    with pytest.raises(ValueError, match="DISALLOWED_PRICE_ENDING"):
        evaluate_candidate_eligibility(candidate_id="A", sku="S", category="snacks", store_scope="ALL", window=win, **{**base, "promo_price": Decimal("9.13")})
    # 4. Conservative demand > expected rejected
    with pytest.raises(ValueError, match="INVALID_SCENARIO_ORDER"):
        evaluate_candidate_eligibility(candidate_id="A", sku="S", category="snacks", store_scope="ALL", window=win, **{**base, "expected_demand_units": 125, "conservative_demand_units": 150})
    # 5. Four-place cost: 419.6 / 2.996 -> [141, 141]
    e4 = evaluate_promotion_economics(**{**base, "unit_cost": Decimal("6.004")})
    assert [e4.break_even_units, e4.first_strictly_profitable_units] == [141, 141]
    # 6. Zero base unit margin with capped funding (1/u capped at 500) -> [420, 421]
    e0 = evaluate_promotion_economics(**{**base, "promo_price": Decimal("6"), "funding": FundingTerms(per_unit_funding=Decimal("1"), cap_amount=Decimal("500"), verified=True)})
    assert [e0.break_even_units, e0.first_strictly_profitable_units] == [420, 421]
    # 7. Fixed + markdown budget exposure: 20 + (10 - 9) * 150 = 170
    c_one = evaluate_candidate_eligibility(candidate_id="A", sku="S", category="snacks", store_scope="ALL", window=win, **base)
    assert solve_promotion_portfolio([c_one], budget_limit=Decimal("500")).budget_used == Decimal("170.00")
    # 8. ALL overlaps individual store
    c_north = evaluate_candidate_eligibility(candidate_id="B", sku="S", category="snacks", store_scope="North", window=win, **base)
    assert len(solve_promotion_portfolio([c_one, c_north], budget_limit=Decimal("500")).selected_candidate_ids) == 1
    # 9. Duplicate identifiers rejected
    c_dup = evaluate_candidate_eligibility(candidate_id="A", sku="T", category="snacks", store_scope="ALL", window=win, **base)
    with pytest.raises(ValueError, match="DUPLICATE_CANDIDATE_ID"):
        solve_promotion_portfolio([c_one, c_dup], budget_limit=Decimal("500"))


def test_two_individually_feasible_campaigns_jointly_exceed_500() -> None:
    win = HalfOpenWindow(start_date=date(2026, 12, 1), end_date=date(2026, 12, 8))
    # Each uses fixed 20 + markdown 1.00 * 280 = 300 <= 500 individually, jointly 600 > 500
    c1 = evaluate_candidate_eligibility(
        candidate_id="J1", sku="SKU-A", category="snacks", store_scope="ALL", window=win,
        regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
        baseline_fulfilled_units=150, expected_demand_units=280, available_stock_units=500,
        incremental_fixed_cost=Decimal("20.00"),
    )
    c2 = evaluate_candidate_eligibility(
        candidate_id="J2", sku="SKU-B", category="snacks", store_scope="ALL", window=win,
        regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
        baseline_fulfilled_units=150, expected_demand_units=280, available_stock_units=500,
        incremental_fixed_cost=Decimal("20.00"),
    )
    assert c1.economics.budget_exposure == Decimal("300.00")
    assert c2.economics.budget_exposure == Decimal("300.00")
    plan = solve_promotion_portfolio([c1, c2], budget_limit=Decimal("500.00"))
    assert len(plan.selected_candidate_ids) == 1
    assert plan.budget_used == Decimal("300.00")


def test_unverified_funding_ignored_and_policy_vetoes_and_currency_mismatch() -> None:
    pol, digest = load_promotion_policy()
    assert len(digest) == 64
    win = HalfOpenWindow(start_date=date(2026, 12, 1), end_date=date(2026, 12, 8))
    # Note: 6.20 is NOT in PR-08 endings; use 6.00 (40% off, 0% margin) to test policy vetoes cleanly
    c_margin = evaluate_candidate_eligibility(
        candidate_id="c-margin", sku="SKU-1", category="snacks", store_scope="ALL",
        window=win, regular_price=Decimal("10.00"), promo_price=Decimal("6.00"),
        unit_cost=Decimal("6.00"), baseline_fulfilled_units=100,
        expected_demand_units=200, available_stock_units=300,
        policy=pol,
    )
    assert c_margin.eligible is False
    assert "MARGIN_BELOW_POLICY_FLOOR" in c_margin.veto_reasons
    assert "DISCOUNT_EXCEEDS_POLICY_MAX" in c_margin.veto_reasons

    with pytest.raises(ValueError, match="CURRENCY_MISMATCH"):
        evaluate_promotion_economics(
            regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
            baseline_fulfilled_units=100, expected_demand_units=150, available_stock_units=200,
            currency="GBP", funding=FundingTerms(per_unit_funding=Decimal("0.50"), verified=True, currency="EUR"),
        )

    c_stack = evaluate_candidate_eligibility(
        candidate_id="c-stack", sku="SKU-1", category="snacks", store_scope="ALL",
        window=win, regular_price=Decimal("10.00"), promo_price=Decimal("9.00"),
        unit_cost=Decimal("6.00"), baseline_fulfilled_units=100,
        expected_demand_units=150, available_stock_units=200,
        incremental_fixed_cost=Decimal("20.00"), price_match_active=True, policy=pol,
    )
    assert c_stack.eligible is False
    assert "STACKING_WITH_PRICE_MATCH_FORBIDDEN" in c_stack.veto_reasons
    act, _ = decide_action(None, [c_stack])
    assert act == PromotionAction.VETO_POLICY


def test_portfolio_exact_vs_cooldown_and_revised_budget_exposure() -> None:
    """Revised expectation in Phase 5-R2: budget_limit includes fixed + markdown (PR-06)."""
    pol, _ = load_promotion_policy()
    w1 = HalfOpenWindow(start_date=date(2026, 12, 1), end_date=date(2026, 12, 8))
    w2 = HalfOpenWindow(start_date=date(2026, 12, 10), end_date=date(2026, 12, 17))
    w3 = HalfOpenWindow(start_date=date(2026, 12, 1), end_date=date(2026, 12, 8))
    # c1: fixed 20 + markdown 150 = 170; c2: fixed 20 + markdown 160 = 180; c3: fixed 20 + markdown 150 = 170
    c1 = evaluate_candidate_eligibility(
        candidate_id="c1", sku="SKU-1", category="snacks", store_scope="ALL", window=w1,
        regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
        baseline_fulfilled_units=100, expected_demand_units=150, available_stock_units=200,
        incremental_fixed_cost=Decimal("20.00"), policy=pol,
    )
    c2 = evaluate_candidate_eligibility(
        candidate_id="c2", sku="SKU-1", category="snacks", store_scope="ALL", window=w2,
        regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
        baseline_fulfilled_units=100, expected_demand_units=160, available_stock_units=200,
        incremental_fixed_cost=Decimal("20.00"), policy=pol,
    )
    c3 = evaluate_candidate_eligibility(
        candidate_id="c3", sku="SKU-2", category="snacks", store_scope="ALL", window=w3,
        regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
        baseline_fulfilled_units=100, expected_demand_units=150, available_stock_units=200,
        incremental_fixed_cost=Decimal("20.00"), policy=pol,
    )
    plan = solve_promotion_portfolio([c1, c2, c3], budget_limit=Decimal("400.00"), cooldown_days=14)
    assert plan.solver_used == "EXACT_ENUMERATION"
    assert plan.is_optimal_proven is True
    assert set(plan.selected_candidate_ids) == {"c2", "c3"}
    assert plan.total_delta_vs_baseline == Decimal("90.00")
    assert plan.budget_used == Decimal("350.00")  # 180 + 170


def test_portfolio_deterministic_greedy_fallback() -> None:
    pol, _ = load_promotion_policy()
    win = HalfOpenWindow(start_date=date(2026, 12, 1), end_date=date(2026, 12, 8))
    # Each candidate budget_exposure = 20 + 150 = 170; limit 510 selects exactly 3
    cands = [
        evaluate_candidate_eligibility(
            candidate_id=f"c-{i:02d}", sku=f"SKU-{i}", category="snacks", store_scope="ALL", window=win,
            regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
            baseline_fulfilled_units=100, expected_demand_units=150, available_stock_units=200,
            incremental_fixed_cost=Decimal("20.00"), policy=pol,
        )
        for i in range(15)
    ]
    plan = solve_promotion_portfolio(cands, budget_limit=Decimal("510.00"), max_exact=12)
    assert plan.solver_used == "DETERMINISTIC_GREEDY_FALLBACK"
    assert plan.fallback_triggered is True
    assert plan.is_optimal_proven is False
    assert len(plan.selected_candidate_ids) == 3
    assert plan.budget_used == Decimal("510.00")


def test_grid_generator_and_decision_reason_trim() -> None:
    grid = generate_promotion_grid(
        sku="SKU-G", category="snacks", store_scope="ALL",
        start_dates=(date(2026, 12, 1),),
        regular_price=Decimal("10.00"), unit_cost=Decimal("6.00"),
        baseline_fulfilled_units=100,
        expected_demand_by_duration_discount={
            (7, Decimal("5.0")): 110, (7, Decimal("10.0")): 150, (7, Decimal("15.0")): 170, (7, Decimal("20.0")): 180,
            (14, Decimal("5.0")): 205, (14, Decimal("10.0")): 270, (14, Decimal("15.0")): 310, (14, Decimal("20.0")): 330,
        },
        available_stock_units=500, incremental_fixed_cost=Decimal("20.00"),
    )
    assert len(grid) == 8  # 1 start x 2 durations x 4 discounts (explicit duration-scoped demand)
    assert all(c.economics.promo_price < Decimal("10.00") for c in grid)
    with pytest.raises(ValueError):
        PromotionDecisionRequest(decision="APPROVED", reason="   ", shown_checksum="a" * 32, acknowledged_estimate=True, acknowledged_risks=True)
