"""Phase 1E-R independent audit unit tests: exact raw cross-multiplication,
OIL-002 reconciliation, premature rounding closure, and full engine branch coverage.
"""
from datetime import date, timedelta
from decimal import Decimal as Dec

import pytest

from engines import competitive as eng
from policy import snapshot_from_dict

AS_OF = date(2026, 11, 29)


# ---------- Section 3: £1.90/1.5L vs £2.39/2L @ 6% (critical premature rounding case) ----------
def test_190_15l_vs_239_2l_fails_6pct_threshold_without_rounding():
    # Exact gap = (1.90/1.5 - 2.39/2) / (2.39/2) * 100 = 5.9972105997...%
    # Rounded 4dp unit prices (1.2667 vs 1.1950) give 6.00% -> MUST NOT qualify!
    assert eng.unit_price(Dec("1.90"), Dec("1.5")) == Dec("1.2667")
    assert eng.unit_price(Dec("2.39"), Dec("2")) == Dec("1.1950")
    assert eng.price_gap_pct(Dec("1.90"), Dec("1.5"), Dec("2.39"), Dec("2")) == Dec("6.00")

    # Default meets_gap_threshold MUST use exact raw price/pack cross-multiplication
    # and cannot be opted out to rounded comparison.
    assert eng.meets_gap_threshold(Dec("1.90"), Dec("1.5"), Dec("2.39"), Dec("2"), Dec("6.0")) is False
    # Diagnostic helper proves the historical 4dp rounded defect falsely returned True:
    assert eng.legacy_rounded_meets_gap_threshold(
        Dec("1.90"), Dec("1.5"), Dec("2.39"), Dec("2"), Dec("6.0")
    ) is True
    # Exact cross-multiplication: 100 * 1.90 * 2 = 380.00 < 106 * 2.39 * 1.5 = 380.01
    assert Dec("100") * Dec("1.90") * Dec("2") == Dec("380.00")
    assert (Dec("100") + Dec("6")) * Dec("2.39") * Dec("1.5") == Dec("380.010")
    # Operational signature no longer accepts use_exact_source_ratio
    with pytest.raises(TypeError):
        eng.meets_gap_threshold(Dec("1.90"), Dec("1.5"), Dec("2.39"), Dec("2"), Dec("6.0"),
                                use_exact_source_ratio=False)  # type: ignore[call-arg]

    # End-to-end inside align_dated_observations: 3 consecutive days MUST NOT qualify
    own = [{"price_date": AS_OF - timedelta(days=i), "price": Dec("1.90")} for i in range(3)]
    comp = [
        {"price_date": AS_OF - timedelta(days=i), "price": Dec("2.39"), "pack_size": Dec("2")}
        for i in range(3)
    ]
    res = eng.align_dated_observations(
        own_rows=own, comp_rows=comp, as_of=AS_OF, lookback_days=3,
        threshold_pct=Dec("6.0"), our_unit="l", our_pack=Dec("1.5"),
    )
    assert res.trailing_run == 0
    assert res.days_at_or_above_threshold == 0
    assert all(o.at_or_above_threshold is False for o in res.observations)


def test_threshold_immediately_below_exact_and_above_unequal_packs():
    # Equal ratio for 1.5L vs 2.0L at 6%: our_price = 1.06 * 2.00 * 1.5 / 2 = 1.5900
    assert eng.meets_gap_threshold(Dec("1.5899"), Dec("1.5"), Dec("2.00"), Dec("2"), Dec("6.0")) is False
    assert eng.meets_gap_threshold(Dec("1.5900"), Dec("1.5"), Dec("2.00"), Dec("2"), Dec("6.0")) is True
    assert eng.meets_gap_threshold(Dec("1.5901"), Dec("1.5"), Dec("2.00"), Dec("2"), Dec("6.0")) is True


def test_oil_002_display_convention_vs_exact_ratio():
    # Display uses 4dp quantized unit prices: 1.6450 vs 1.4944 -> 10.08%
    assert eng.price_gap_pct(Dec("3.29"), Dec("2"), Dec("2.69"), Dec("1.8")) == Dec("10.08")
    # Exact unrounded ratio: (3.29*1.8 - 2.69*2) / (2.69*2) * 100 = 10.07434944...%
    num = Dec("3.29") * Dec("1.8") - Dec("2.69") * Dec("2")
    den = Dec("2.69") * Dec("2")
    exact_pct = num / den * Dec("100")
    assert exact_pct.quantize(Dec("0.00001")) == Dec("10.07435")


@pytest.mark.parametrize("bad_args", [
    (Dec("0"), Dec("1"), Dec("1"), Dec("1"), Dec("6")),
    (Dec("1"), Dec("0"), Dec("1"), Dec("1"), Dec("6")),
    (Dec("1"), Dec("1"), Dec("-1"), Dec("1"), Dec("6")),
    (Dec("1"), Dec("1"), Dec("1"), Dec("0"), Dec("6")),
    (Dec("1"), Dec("1"), Dec("1"), Dec("1"), Dec("-1")),
    (Dec("NaN"), Dec("1"), Dec("1"), Dec("1"), Dec("6")),
])
def test_meets_gap_threshold_rejects_invalid_inputs(bad_args):
    with pytest.raises(ValueError):
        eng.meets_gap_threshold(*bad_args)


# ---------- Section 4: Engine branch coverage closure ----------
def test_align_missing_both_string_dates_and_missing_own_on_as_of():
    own = [{"price_date": (AS_OF - timedelta(days=2)).isoformat(), "price": Dec("1.00")}]
    comp = [{"price_date": (AS_OF - timedelta(days=2)).isoformat(), "price": Dec("0.89"), "pack_size": Dec("1")}]
    res = eng.align_dated_observations(
        own_rows=own, comp_rows=comp, as_of=AS_OF, lookback_days=3,
        threshold_pct=Dec("6.0"), our_unit="kg", our_pack=Dec("1"),
    )
    assert res.observations[0].status == "OK"
    assert res.observations[1].status == "MISSING_BOTH"
    assert res.observations[2].status == "MISSING_BOTH"
    assert res.quarantine_reason == "MISSING_OWN_PRICE"


def test_align_invalid_lookback_own_pack_row_unit_and_price():
    with pytest.raises(ValueError, match="lookback_days"):
        eng.align_dated_observations(
            own_rows=[], comp_rows=[], as_of=AS_OF, lookback_days=0,
            threshold_pct=Dec("6"), our_unit="kg", our_pack=Dec("1"),
        )

    bad_pack = eng.align_dated_observations(
        own_rows=[], comp_rows=[], as_of=AS_OF, lookback_days=1,
        threshold_pct=Dec("6"), our_unit="kg", our_pack=Dec("0"),
    )
    assert bad_pack.quarantine_reason == "INVALID_PACK_SIZE"

    own = [{"price_date": AS_OF, "price": Dec("1.00")}]
    bad_unit = eng.align_dated_observations(
        own_rows=own,
        comp_rows=[{"price_date": AS_OF, "price": Dec("0.89"), "pack_size": Dec("1"), "unit": "oz"}],
        as_of=AS_OF, lookback_days=1, threshold_pct=Dec("6"), our_unit="kg", our_pack=Dec("1"),
    )
    assert bad_unit.quarantine_reason == "UNSUPPORTED_UNIT"

    bad_price = eng.align_dated_observations(
        own_rows=own,
        comp_rows=[{"price_date": AS_OF, "price": Dec("0"), "pack_size": Dec("1")}],
        as_of=AS_OF, lookback_days=1, threshold_pct=Dec("6"), our_unit="kg", our_pack=Dec("1"),
    )
    assert bad_price.quarantine_reason == "INVALID_PRICE"


def test_compare_competitor_candidates_exact_and_tie_breakers():
    # Equal displayed 4dp rounded gap (both 6.00%) but different exact raw ratio -> exact wins!
    a = {"competitor_id": "Z_EXACT_HIGHER", "gap_exact_num": Dec("380.02") - Dec("358.50"),
         "gap_exact_den": Dec("358.50"), "persist_days": 3}
    b = {"competitor_id": "A_EXACT_LOWER", "gap_exact_num": Dec("380.00") - Dec("358.50"),
         "gap_exact_den": Dec("358.50"), "persist_days": 5}
    assert eng.compare_competitor_candidates(a, b) is True
    assert eng.compare_competitor_candidates(b, a) is False

    # Same exact ratio -> longer trailing run wins
    c = {"competitor_id": "Z_LONGER", "gap_exact_num": Dec("1"), "gap_exact_den": Dec("10"), "persist_days": 5}
    d = {"competitor_id": "A_SHORTER", "gap_exact_num": Dec("1"), "gap_exact_den": Dec("10"), "persist_days": 3}
    assert eng.compare_competitor_candidates(c, d) is True

    # Same exact ratio and same run -> lower competitor_id wins
    e = {"competitor_id": "DISC", "gap_exact_num": Dec("1"), "gap_exact_den": Dec("10"), "persist_days": 5}
    f = {"competitor_id": "MAIN", "gap_exact_num": Dec("1"), "gap_exact_den": Dec("10"), "persist_days": 5}
    assert eng.compare_competitor_candidates(e, f) is True
    assert eng.compare_competitor_candidates(f, e) is False


def test_response_options_zero_demand_beat_and_invalid_prices():
    # Zero demand returns zero units/revenue/margin without NaN
    zero_opts = eng.response_options(
        our_price=Dec("1.79"), our_pack=Dec("1"), cost=Dec("1.00"),
        competitor_price=Dec("1.59"), competitor_pack=Dec("1"),
        baseline_units_per_day=0.0, elasticity_mean=-2.0, elasticity_sd=0.3,
    )
    assert all(o.units == (Dec("0.0"), Dec("0.0"), Dec("0.0")) for o in zero_opts)
    assert all(o.gross_margin == (Dec("0.0"), Dec("0.0"), Dec("0.0")) for o in zero_opts)

    # Invalid prices / pack sizes / NaN rejected
    with pytest.raises(ValueError):
        eng.response_options(
            our_price=Dec("0"), our_pack=Dec("1"), cost=Dec("1.00"),
            competitor_price=Dec("1.59"), competitor_pack=Dec("1"),
            baseline_units_per_day=10.0, elasticity_mean=-1.5, elasticity_sd=0.2,
        )

    # High elasticity with loose step cap selects BEAT
    beat_opts = eng.response_options(
        our_price=Dec("1.79"), our_pack=Dec("1"), cost=Dec("0.50"),
        competitor_price=Dec("1.59"), competitor_pack=Dec("1"),
        baseline_units_per_day=40.0, elasticity_mean=-4.0, elasticity_sd=0.1,
    )
    sel = eng.choose_option_result(
        beat_opts, Dec("1.79"), margin_floor_pct=Dec("10"), max_price_step_pct=Dec("25"),
    )
    assert sel.chosen.name == "BEAT"
    assert sel.has_feasible_option is True


def test_check_option_non_cost_fallback_and_exact_constraint_errors():
    with pytest.raises(ValueError):
        eng.check_exact_price_constraints(
            current_price=Dec("0"), proposed_price=Dec("1"), cost=Dec("0.5"),
            margin_floor_pct=Dec("15"), max_price_step_pct=Dec("12"),
        )
    with pytest.raises(ValueError):
        eng.check_exact_price_constraints(
            current_price=Dec("1"), proposed_price=Dec("1"), cost=Dec("NaN"),
            margin_floor_pct=Dec("15"), max_price_step_pct=Dec("12"),
        )

    bare_opt = eng.OptionImpact(
        "MATCH", Dec("0.90"), Dec("20.00"), (Dec("1"),)*3, (Dec("1"),)*3, (Dec("1"),)*3, cost=None,
    )
    res = {r.rule_id: r for r in eng.check_option(
        bare_opt, Dec("1.00"), margin_floor_pct=Dec("15"), max_price_step_pct=Dec("12"),
    )}
    assert res["MARGIN_FLOOR"].passed is True
    assert res["MAX_PRICE_STEP"].passed is True

    with pytest.raises(ValueError):
        eng.check_option(bare_opt, Dec("0"), margin_floor_pct=Dec("15"), max_price_step_pct=Dec("12"))


def test_policy_validation_rejects_invalid_values():
    from policy import load_policy_snapshot
    base = load_policy_snapshot("competitive").as_mutable_dict()

    missing = dict(base)
    missing.pop("gap_threshold_pct")
    with pytest.raises(ValueError, match="missing required keys"):
        snapshot_from_dict("competitive", missing)

    for key, bad_val in [
        ("gap_threshold_pct", -1.0),
        ("margin_floor_pct", 100.0),
        ("max_price_step_pct", 101.0),
        ("hold_weekly_erosion_pct", 100.0),
        ("beat_pct", -0.5),
        ("kvi_elasticity_multiplier", 0),
        ("kvi_halo_margin_per_extra_unit_gbp", -0.1),
        ("persistence_min_days", 0),
    ]:
        bad = dict(base)
        bad[key] = bad_val
        with pytest.raises(ValueError):
            snapshot_from_dict("competitive", bad)
