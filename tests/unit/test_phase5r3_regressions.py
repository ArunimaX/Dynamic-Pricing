"""Phase 5-R3 permanent regression tests (pure unit tests — zero DB required)."""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
import pytest

from agents.promotion.graph import run_promotion_agent
from contracts.promotion import FundingTerms, HalfOpenWindow, PromotionAction
from engines.promotion import evaluate_candidate_eligibility, evaluate_promotion_economics


def _base_kwargs(**over):
    kw = dict(
        world_version="w1",
        scenario_id="baseline",
        campaign_ref="CAMP-R3",
        campaign_revision=1,
        category="snacks",
        sku="SKU-R3",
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


def test_r3_price_match_flag_changes_evidence_fingerprint() -> None:
    r_off = run_promotion_agent(**_base_kwargs(price_match_active=False))["recommendation"]
    r_on = run_promotion_agent(**_base_kwargs(price_match_active=True))["recommendation"]
    assert r_off.action == PromotionAction.ESCALATE_REVIEW
    assert r_on.action == PromotionAction.VETO_POLICY
    assert r_off.evidence_fingerprint != r_on.evidence_fingerprint
    assert r_off.content_checksum != r_on.content_checksum


def test_r3_unsupported_currency_rejected_before_gbp_thresholds() -> None:
    with pytest.raises(ValueError, match="UNSUPPORTED_CURRENCY"):
        run_promotion_agent(**_base_kwargs(currency="USD", funding=FundingTerms(currency="USD")))
    with pytest.raises(ValueError, match="UNSUPPORTED_CURRENCY"):
        evaluate_promotion_economics(
            regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
            baseline_fulfilled_units=100, expected_demand_units=150, available_stock_units=200,
            currency="EUR",
        )


def test_r3_impossible_baseline_exceeding_stock_rejected() -> None:
    with pytest.raises(ValueError, match="IMPOSSIBLE_BASELINE_EXCEEDS_STOCK"):
        run_promotion_agent(**_base_kwargs(baseline_fulfilled_units=100, available_stock_units=50))


def test_r3_multi_candidate_grid_and_winner_outside_index_zero() -> None:
    win = HalfOpenWindow(start_date=date(2026, 12, 1), end_date=date(2026, 12, 8))
    better = evaluate_candidate_eligibility(
        candidate_id="BETTER-OUTSIDE-ZERO",
        sku="SKU-R3",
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
    st = run_promotion_agent(
        **_base_kwargs(
            generate_grid=True,
            grid_demand_by_discount={
                Decimal("5.0"): 125,
                Decimal("10.0"): 150,
                Decimal("15.0"): 162,
                Decimal("20.0"): 166,
            },
            extra_candidates=[better],
        )
    )
    rec = st["recommendation"]
    assert len(rec.alternatives) > 1
    assert rec.alternatives[0].is_selected is False
    winner = next(a for a in rec.alternatives if a.is_selected)
    assert winner.candidate_id == "BETTER-OUTSIDE-ZERO"
    assert winner.portfolio_rank == 1
    assert rec.delta_vs_baseline == Decimal("105.00")
    assert "GBP" in rec.explanation


def test_r3_business_date_and_knowledge_cutoff_affect_fingerprint() -> None:
    r1 = run_promotion_agent(**_base_kwargs(business_date=date(2026, 11, 29)))["recommendation"]
    r2 = run_promotion_agent(**_base_kwargs(business_date=date(2026, 11, 30)))["recommendation"]
    assert r1.evidence_fingerprint != r2.evidence_fingerprint
