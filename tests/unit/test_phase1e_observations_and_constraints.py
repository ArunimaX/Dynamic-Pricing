"""Phase 1E unit tests: calendar-date observations, exact Decimal constraints,
infeasible fallback blocking, policy direction, halo decomposition, and LLM semantics.
"""
from datetime import date, timedelta
from decimal import Decimal as Dec
from pathlib import Path

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from agents.competitive import llm as llm_edge, narrator
from engines import competitive as eng
from policy import load_policy_snapshot

AS_OF = date(2026, 11, 29)
THRESHOLD = Dec("6.0")


def _own_series(dates_and_prices: dict[date, str], pack: str = "1", unit: str = "kg") -> list[dict]:
    return [
        {"price_date": d, "price": Dec(p), "pack_size": Dec(pack), "unit": unit}
        for d, p in dates_and_prices.items()
    ]


def _comp_series(dates_and_prices: dict[date, str], pack: str = "1", unit: str = "kg") -> list[dict]:
    return [
        {"price_date": d, "price": Dec(p), "pack_size": Dec(pack), "unit": unit}
        for d, p in dates_and_prices.items()
    ]


def _full_own(start: date, end: date, price: str = "1.00") -> dict[date, str]:
    d = start
    out = {}
    while d <= end:
        out[d] = price
        d += timedelta(days=1)
    return out


# ---------- Calendar-date persistence (Section 1) ----------
def test_calendar_gaps_25_27_29_give_trailing_run_one():
    own = _own_series(_full_own(date(2026, 11, 24), AS_OF, "1.00"))
    comp = _comp_series({
        date(2026, 11, 25): "0.89",
        date(2026, 11, 27): "0.89",
        date(2026, 11, 29): "0.89",
    })
    res = eng.align_dated_observations(
        own_rows=own, comp_rows=comp, as_of=AS_OF, lookback_days=6,
        threshold_pct=THRESHOLD, our_unit="kg", our_pack=Dec("1"),
    )
    assert res.quarantine_reason is None
    assert res.trailing_run == 1
    assert res.days_at_or_above_threshold == 3
    assert res.trailing_run < 3


def test_stale_observations_24_25_26_give_trailing_run_zero():
    own = _own_series(_full_own(date(2026, 11, 24), AS_OF, "1.00"))
    comp = _comp_series({
        date(2026, 11, 24): "0.89",
        date(2026, 11, 25): "0.89",
        date(2026, 11, 26): "0.89",
    })
    res = eng.align_dated_observations(
        own_rows=own, comp_rows=comp, as_of=AS_OF, lookback_days=6,
        threshold_pct=THRESHOLD, our_unit="kg", our_pack=Dec("1"),
    )
    assert res.trailing_run == 0
    assert res.days_at_or_above_threshold == 3
    assert res.current_gap_pct is None


def test_consecutive_control_27_28_29_qualifies():
    own = _own_series(_full_own(date(2026, 11, 27), AS_OF, "1.00"))
    comp = _comp_series({
        date(2026, 11, 27): "0.89",
        date(2026, 11, 28): "0.89",
        date(2026, 11, 29): "0.89",
    })
    res = eng.align_dated_observations(
        own_rows=own, comp_rows=comp, as_of=AS_OF, lookback_days=3,
        threshold_pct=THRESHOLD, our_unit="kg", our_pack=Dec("1"),
    )
    assert res.quarantine_reason is None
    assert res.trailing_run == 3
    assert res.current_gap_pct == Dec("12.36")


def test_own_price_joined_by_date_not_latest_price():
    own = _own_series({
        date(2026, 11, 27): "0.89",
        date(2026, 11, 28): "0.89",
        date(2026, 11, 29): "1.00",
    })
    comp = _comp_series({
        date(2026, 11, 27): "0.89",
        date(2026, 11, 28): "0.89",
        date(2026, 11, 29): "0.89",
    })
    res = eng.align_dated_observations(
        own_rows=own, comp_rows=comp, as_of=AS_OF, lookback_days=3,
        threshold_pct=THRESHOLD, our_unit="kg", our_pack=Dec("1"),
    )
    assert res.trailing_run == 1
    assert res.days_at_or_above_threshold == 1
    assert [o.gap_pct for o in res.observations] == [Dec("0.00"), Dec("0.00"), Dec("12.36")]


def test_missing_own_middle_day_breaks_run_without_filling():
    own = _own_series({
        date(2026, 11, 27): "1.00",
        date(2026, 11, 29): "1.00",
    })
    comp = _comp_series(_full_own(date(2026, 11, 27), AS_OF, "0.89"))
    res = eng.align_dated_observations(
        own_rows=own, comp_rows=comp, as_of=AS_OF, lookback_days=3,
        threshold_pct=THRESHOLD, our_unit="kg", our_pack=Dec("1"),
    )
    assert res.trailing_run == 1
    mid = res.observations[1]
    assert mid.price_date == date(2026, 11, 28)
    assert mid.our_price is None and mid.gap_pct is None
    assert mid.status == "MISSING_OUR_PRICE"


def test_below_threshold_middle_day_breaks_run():
    own = _own_series(_full_own(date(2026, 11, 27), AS_OF, "1.00"))
    comp = _comp_series({
        date(2026, 11, 27): "0.89",
        date(2026, 11, 28): "0.96",  # 4.17% < 6%
        date(2026, 11, 29): "0.89",
    })
    res = eng.align_dated_observations(
        own_rows=own, comp_rows=comp, as_of=AS_OF, lookback_days=3,
        threshold_pct=THRESHOLD, our_unit="kg", our_pack=Dec("1"),
    )
    assert res.trailing_run == 1
    assert res.days_at_or_above_threshold == 2


def test_future_row_is_ignored_and_counted():
    own = _own_series(_full_own(date(2026, 11, 27), date(2026, 11, 30), "1.00"))
    comp = _comp_series({
        date(2026, 11, 27): "0.89",
        date(2026, 11, 28): "0.89",
        date(2026, 11, 29): "0.99",  # 1.01% < 6%
        date(2026, 11, 30): "0.50",  # future row must be ignored
    })
    res = eng.align_dated_observations(
        own_rows=own, comp_rows=comp, as_of=AS_OF, lookback_days=3,
        threshold_pct=THRESHOLD, our_unit="kg", our_pack=Dec("1"),
    )
    assert res.future_rows_ignored == 2
    assert res.trailing_run == 0
    assert res.current_gap_pct == Dec("1.01")


def test_conflicting_duplicate_keys_rejected():
    own = _own_series(_full_own(date(2026, 11, 27), AS_OF, "1.00"))
    comp = [
        {"price_date": date(2026, 11, 29), "price": Dec("0.89"), "pack_size": Dec("1")},
        {"price_date": date(2026, 11, 29), "price": Dec("0.92"), "pack_size": Dec("1")},
    ]
    with pytest.raises(ValueError, match="conflicting duplicate"):
        eng.align_dated_observations(
            own_rows=own, comp_rows=comp, as_of=AS_OF, lookback_days=3,
            threshold_pct=THRESHOLD, our_unit="kg", our_pack=Dec("1"),
        )


def test_identical_duplicate_date_deduplicated():
    own = _own_series(_full_own(date(2026, 11, 27), AS_OF, "1.00"))
    comp = [
        {"price_date": date(2026, 11, 27), "price": Dec("0.89"), "pack_size": Dec("1")},
        {"price_date": date(2026, 11, 28), "price": Dec("0.89"), "pack_size": Dec("1")},
        {"price_date": date(2026, 11, 29), "price": Dec("0.89"), "pack_size": Dec("1")},
        {"price_date": date(2026, 11, 29), "price": Dec("0.89"), "pack_size": Dec("1")},
    ]
    res = eng.align_dated_observations(
        own_rows=own, comp_rows=comp, as_of=AS_OF, lookback_days=3,
        threshold_pct=THRESHOLD, our_unit="kg", our_pack=Dec("1"),
    )
    assert res.trailing_run == 3
    assert res.duplicates_deduped == 1


def test_unsupported_unit_and_mismatched_unit_quarantined():
    own = _own_series(_full_own(date(2026, 11, 27), AS_OF, "1.00"), unit="each")
    comp = _comp_series(_full_own(date(2026, 11, 27), AS_OF, "0.89"), unit="each")
    res = eng.align_dated_observations(
        own_rows=own, comp_rows=comp, as_of=AS_OF, lookback_days=3,
        threshold_pct=THRESHOLD, our_unit="each", our_pack=Dec("1"),
    )
    assert res.quarantine_reason == "UNSUPPORTED_UNIT"

    own2 = _own_series(_full_own(date(2026, 11, 27), AS_OF, "1.00"), unit="kg")
    comp2 = _comp_series(_full_own(date(2026, 11, 27), AS_OF, "0.89"), unit="l")
    res2 = eng.align_dated_observations(
        own_rows=own2, comp_rows=comp2, as_of=AS_OF, lookback_days=3,
        threshold_pct=THRESHOLD, our_unit="kg", our_pack=Dec("1"),
    )
    assert res2.quarantine_reason == "INCOMPATIBLE_UNIT"


def test_zero_pack_quarantined():
    own = _own_series(_full_own(date(2026, 11, 27), AS_OF, "1.00"), pack="1")
    comp = _comp_series(_full_own(date(2026, 11, 27), AS_OF, "0.89"), pack="0")
    res = eng.align_dated_observations(
        own_rows=own, comp_rows=comp, as_of=AS_OF, lookback_days=3,
        threshold_pct=THRESHOLD, our_unit="kg", our_pack=Dec("1"),
    )
    assert res.quarantine_reason == "INVALID_PACK_SIZE"


def test_exact_gap_threshold_and_below_threshold_rounding():
    # 1.0600 vs 1.0000 -> exact 6.0000% (included)
    assert eng.meets_gap_threshold(Dec("1.06"), Dec("1"), Dec("1.00"), Dec("1"), Dec("6.0")) is True
    # 1.0599 vs 1.0000 -> exact 5.99% (excluded)
    assert eng.meets_gap_threshold(Dec("1.0599"), Dec("1"), Dec("1.00"), Dec("1"), Dec("6.0")) is False
    # 2.1199 / 2 = 1.05995 -> with 1.0000 rival, exact unrounded gap is 5.995% (rounds to 6.00%!)
    assert eng.meets_gap_threshold(Dec("2.1199"), Dec("2"), Dec("1.00"), Dec("1"), Dec("6.0")) is False


def test_policy_direction_premium_vs_rival_discount():
    # £0.99 vs £0.89 -> our premium = 11.24%, competitor discount from our price = 10.10%
    assert eng.price_gap_pct(Dec("0.99"), Dec("1"), Dec("0.89"), Dec("1")) == Dec("11.24")
    assert eng.competitor_discount_pct(Dec("0.99"), Dec("1"), Dec("0.89"), Dec("1")) == Dec("10.10")


# ---------- Exact Decimal constraints & infeasible fallback (Section 2) ----------
def test_exact_margin_floor_fails_7009_at_5958_cost():
    # exact margin = (70.09 - 59.58) / 70.09 * 100 = 14.99500642...% -> displays 15.00%
    opts = eng.response_options(
        our_price=Dec("70.09"), our_pack=Dec("1"), cost=Dec("59.58"),
        competitor_price=Dec("75.00"), competitor_pack=Dec("1"),
        baseline_units_per_day=10.0, elasticity_mean=-1.5, elasticity_sd=0.2,
    )
    hold = opts[0]
    assert hold.margin_pct == Dec("15.00")  # rounded display value
    checks = {r.rule_id: r for r in eng.check_option(
        hold, Dec("70.09"), margin_floor_pct=Dec("15"), max_price_step_pct=Dec("12"),
    )}
    assert checks["MARGIN_FLOOR"].passed is False
    assert "14.9950" in checks["MARGIN_FLOOR"].detail or "1051.00" in checks["MARGIN_FLOOR"].detail

    # Exact equality passes: 100.00 at cost 85.00 -> exactly 15.00%
    eq_opts = eng.response_options(
        our_price=Dec("100.00"), our_pack=Dec("1"), cost=Dec("85.00"),
        competitor_price=Dec("110.00"), competitor_pack=Dec("1"),
        baseline_units_per_day=10.0, elasticity_mean=-1.5, elasticity_sd=0.2,
    )
    eq_checks = {r.rule_id: r for r in eng.check_option(
        eq_opts[0], Dec("100.00"), margin_floor_pct=Dec("15"), max_price_step_pct=Dec("12"),
    )}
    assert eq_checks["MARGIN_FLOOR"].passed is True


def test_exact_price_step_boundary():
    # current = 100.00, cap = 12.0%: 88.00 passes, 87.99 fails, 87.996 (if rounded 12.00%) fails
    o_eq = eng.OptionImpact("MATCH", Dec("88.00"), Dec("20.00"), (Dec("1"),)*3, (Dec("1"),)*3,
                            (Dec("1"),)*3, cost=Dec("70.40"))
    o_over = eng.OptionImpact("MATCH", Dec("87.99"), Dec("20.00"), (Dec("1"),)*3, (Dec("1"),)*3,
                              (Dec("1"),)*3, cost=Dec("70.39"))
    o_border = eng.OptionImpact("MATCH", Dec("87.996"), Dec("20.00"), (Dec("1"),)*3, (Dec("1"),)*3,
                                (Dec("1"),)*3, cost=Dec("70.39"))
    assert {r.rule_id: r for r in eng.check_option(
        o_eq, Dec("100.00"), margin_floor_pct=Dec("15"), max_price_step_pct=Dec("12")
    )}["MAX_PRICE_STEP"].passed is True
    assert {r.rule_id: r for r in eng.check_option(
        o_over, Dec("100.00"), margin_floor_pct=Dec("15"), max_price_step_pct=Dec("12")
    )}["MAX_PRICE_STEP"].passed is False
    assert {r.rule_id: r for r in eng.check_option(
        o_border, Dec("100.00"), margin_floor_pct=Dec("15"), max_price_step_pct=Dec("12")
    )}["MAX_PRICE_STEP"].passed is False


def test_infeasible_hold_at_100_cost_090_rival_089():
    opts = eng.response_options(
        our_price=Dec("1.00"), our_pack=Dec("1"), cost=Dec("0.90"),
        competitor_price=Dec("0.89"), competitor_pack=Dec("1"),
        baseline_units_per_day=10.0, elasticity_mean=-1.5, elasticity_sd=0.2,
    )
    sel = eng.choose_option_result(
        opts, Dec("1.00"), margin_floor_pct=Dec("15"), max_price_step_pct=Dec("12"),
    )
    assert sel.chosen.name == "HOLD"
    assert sel.has_feasible_option is False
    assert sel.feasible_options == ()
    assert sel.blocked_reason is not None


def test_feasible_hold_and_failed_alternative_with_valid_winner():
    # Valid HOLD when MATCH/BEAT fail rules
    opts_hold = eng.response_options(
        our_price=Dec("1.00"), our_pack=Dec("1"), cost=Dec("0.80"),  # HOLD margin 20% >= 15%
        competitor_price=Dec("0.89"), competitor_pack=Dec("1"),    # MATCH margin 10.1% < 15%
        baseline_units_per_day=10.0, elasticity_mean=-1.5, elasticity_sd=0.2,
    )
    sel_hold = eng.choose_option_result(
        opts_hold, Dec("1.00"), margin_floor_pct=Dec("15"), max_price_step_pct=Dec("12"),
    )
    assert sel_hold.chosen.name == "HOLD"
    assert sel_hold.has_feasible_option is True
    assert sel_hold.feasible_options == ("HOLD",)

    # Failed BEAT must not reject valid MATCH winner
    opts_match = eng.response_options(
        our_price=Dec("1.79"), our_pack=Dec("1"), cost=Dec("1.00"),
        competitor_price=Dec("1.59"), competitor_pack=Dec("1"),
        baseline_units_per_day=40.0, elasticity_mean=-4.0, elasticity_sd=0.2,
    )
    sel_match = eng.choose_option_result(
        opts_match, Dec("1.79"), margin_floor_pct=Dec("10"), max_price_step_pct=Dec("12"),
    )
    assert sel_match.chosen.name == "MATCH"
    assert sel_match.has_feasible_option is True
    assert all(r.passed for r in sel_match.checks["MATCH"])
    assert not all(r.passed for r in sel_match.checks["BEAT"])


def test_halo_separates_sku_profit_from_basket_contribution():
    opts = eng.response_options(
        our_price=Dec("1.79"), our_pack=Dec("1"), cost=Dec("1.32"),
        competitor_price=Dec("1.59"), competitor_pack=Dec("1"),
        baseline_units_per_day=40.0, elasticity_mean=-1.5, elasticity_sd=0.3,
        halo_margin_per_extra_unit=Dec("0.30"),
    )
    match = next(o for o in opts if o.name == "MATCH")
    hold = next(o for o in opts if o.name == "HOLD")
    assert hold.halo_contribution == (Dec("0.0"), Dec("0.0"), Dec("0.0"))
    assert match.sku_gross_margin is not None
    assert match.halo_contribution is not None
    assert match.halo_contribution[1] > 0
    assert abs((match.sku_gross_margin[1] + match.halo_contribution[1]) - match.gross_margin[1]) <= Dec("0.10")


# ---------- Policy snapshot immutability (Section 2) ----------
def test_policy_snapshot_is_immutable_and_fingerprinted():
    snap = load_policy_snapshot("competitive")
    assert snap.version == "policy.competitive@1.1.0"
    assert len(snap.sha256) == 64
    with pytest.raises(TypeError):
        snap.data["gap_threshold_pct"] = 999  # type: ignore[index]


# ---------- Template direction & LLM semantic checks (Section 1 & 2) ----------
def _sample_facts(option="HOLD"):
    return {
        "product": "Milk Chocolate Bar 100g",
        "competitor": "the discounter",
        "gap_pct": "11.24",
        "gap_direction": "our_unit_price_above_rival_pct",
        "gap_threshold_pct": "6.0",
        "competitor_discount_pct": "10.10",
        "days": "8",
        "their_price": "0.89",
        "their_pack": "0.1kg",
        "our_price": "0.99",
        "our_pack": "0.1kg",
        "option": option,
        "new_price": "0.99" if option == "HOLD" else "0.89",
        "horizon": "28",
        "margin_p50": "554.00" if option == "HOLD" else "853.00",
        "margin_p10": "554.00" if option == "HOLD" else "692.00",
        "margin_p90": "554.00" if option == "HOLD" else "1040.00",
        "hold_margin_p50": "554.00",
    }


def test_template_uses_consistent_direction():
    text = narrator.template_narrative(_sample_facts("MATCH"))
    assert "11.24% above" in text
    assert "10.10%" in text
    assert "11.24% cheaper" not in text
    assert "6.0%" in text
    assert "conditional model" in text.lower() or "estimate" in text.lower()


def test_llm_rejects_reversed_action_swapped_numbers_and_certainty():
    hold_facts = _sample_facts("HOLD")
    match_facts = _sample_facts("MATCH")

    # 1. Reversing HOLD -> MATCH
    t1, s1, l1 = llm_edge.explain(
        hold_facts,
        FakeListChatModel(responses=["We recommend matching at £0.89 for an estimated £554.00."]),
        "fake", calls_left=3,
    )
    assert s1 == "template" and l1["status"] == "UNGROUNDED"
    assert t1 == narrator.template_narrative(hold_facts)

    # 2. Reversing MATCH -> HOLD
    _, s2, l2 = llm_edge.explain(
        match_facts,
        FakeListChatModel(responses=["We recommend holding our price at £0.99 for an estimated £853.00."]),
        "fake", calls_left=3,
    )
    assert s2 == "template" and l2["status"] == "UNGROUNDED"

    # 3. Inventing certainty
    _, s3, l3 = llm_edge.explain(
        match_facts,
        FakeListChatModel(responses=["Matching at £0.89 is guaranteed to earn £853.00 profit."]),
        "fake", calls_left=3,
    )
    assert s3 == "template" and l3["status"] == "UNGROUNDED"

    # 4. Swapping existing numbers (gap_pct used as days)
    _, s4, l4 = llm_edge.explain(
        match_facts,
        FakeListChatModel(responses=["The gap lasted 11.24 days at 8% above rival; estimated £853.00."]),
        "fake", calls_left=3,
    )
    assert s4 == "template" and l4["status"] == "UNGROUNDED"

    # 5. Swapping HOLD vs MATCH margin
    _, s5, l5 = llm_edge.explain(
        match_facts,
        FakeListChatModel(responses=[
            "We recommend match at £0.89. Estimated £554.00 vs £853.00 if we hold."
        ]),
        "fake", calls_left=3,
    )
    assert s5 == "template" and l5["status"] == "UNGROUNDED"
