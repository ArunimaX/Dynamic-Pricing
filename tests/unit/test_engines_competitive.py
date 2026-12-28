"""MVP-3: tests for the competitive business calculations."""
from decimal import Decimal as Dec

import pytest

from engines.competitive import (
    D, check_option, choose_option, confidence, persistent_days,
    price_gap_pct, price_point_at_or_below, response_options, unit_price,
)


# ---------- unit price & gap ----------
def test_unit_price_normalises_pack_size():
    assert unit_price(Dec("2.69"), Dec("1.8")) == Dec("1.4944")
    assert unit_price(Dec("3.29"), Dec("2")) == Dec("1.6450")


@pytest.mark.parametrize("price,pack", [(0, 1), (1, 0), (-1, 1)])
def test_unit_price_rejects_non_positive(price, pack):
    with pytest.raises(ValueError):
        unit_price(D(price), D(pack))


def test_gap_uses_unit_prices_not_shelf_prices():
    # 2L at 3.29 vs 1.8L at 2.69: shelf price looks 22% higher, unit price is ~10% higher
    assert price_gap_pct(Dec("3.29"), Dec("2"), Dec("2.69"), Dec("1.8")) == Dec("10.08")


def test_gap_sign_convention():
    assert price_gap_pct(Dec("1.79"), Dec("1"), Dec("1.59"), Dec("1")) == Dec("12.58")   # we are dearer
    assert price_gap_pct(Dec("1.59"), Dec("1"), Dec("1.79"), Dec("1")) < 0              # we are cheaper
    assert price_gap_pct(Dec("1.00"), Dec("1"), Dec("1.00"), Dec("1")) == 0


def test_D_avoids_float_artefacts():
    assert D(0.1) == Dec("0.1")
    assert D(Dec("2.5")) == Dec("2.5")


# ---------- persistence ----------
def test_persistent_gap_needs_every_recent_day_above_threshold():
    gaps = [D(x) for x in [1, 9, 9, 9]]
    assert persistent_days(gaps, Dec("5")) == 3            # persistent for min_days 3, not 4


def test_short_promo_is_not_persistent():
    assert persistent_days([D(x) for x in [2, 2, 20, 20, 2]], Dec("5")) == 0


def test_persistence_edge_cases():
    assert persistent_days([Dec("9")], Dec("5")) == 1      # not enough history for min_days 3
    assert persistent_days([Dec("5")], Dec("5")) == 1      # threshold is inclusive


def test_persistent_days_counts_trailing_run():
    assert persistent_days([D(x) for x in [9, 1, 9, 9]], Dec("5")) == 2
    assert persistent_days([], Dec("5")) == 0


# ---------- price points ----------
@pytest.mark.parametrize("raw,expected", [("1.85", "1.79"), ("1.79", "1.79"), ("1.80", "1.79"),
                                          ("1.89", "1.89"), ("2.00", "1.99"), ("0.05", "0.09")])
def test_price_point_at_or_below(raw, expected):
    assert price_point_at_or_below(Dec(raw)) == Dec(expected)


# ---------- response options (Monte Carlo) ----------
def _opts(**kw):
    base = dict(our_price=Dec("1.79"), our_pack=Dec("1"), cost=Dec("1.32"), competitor_price=Dec("1.59"),
                competitor_pack=Dec("1"), baseline_units_per_day=40.0, elasticity_mean=-1.5,
                elasticity_sd=0.3, horizon_days=28)
    return response_options(**{**base, **kw})


def test_options_are_hold_match_beat_with_expected_prices():
    opts = {o.name: o for o in _opts()}
    assert set(opts) == {"HOLD", "MATCH", "BEAT"}
    assert opts["HOLD"].new_price == Dec("1.79")
    assert opts["MATCH"].new_price == Dec("1.59")
    assert opts["BEAT"].new_price == Dec("1.49")      # 1.59 * 0.98 = 1.558 -> 1.49


def test_hold_keeps_baseline_volume_exactly():
    hold = next(o for o in _opts() if o.name == "HOLD")
    assert hold.units == (Dec("1120.0"), Dec("1120.0"), Dec("1120.0"))   # 40/day * 28 days


def test_lower_price_sells_more_units_monotonicity():
    o = {x.name: x for x in _opts()}
    assert o["BEAT"].units[1] > o["MATCH"].units[1] > o["HOLD"].units[1]


def test_percentiles_are_ordered():
    for o in _opts():
        for triple in (o.units, o.revenue, o.gross_margin):
            assert triple[0] <= triple[1] <= triple[2]


def test_margin_maths_consistent():
    hold = next(o for o in _opts() if o.name == "HOLD")
    assert hold.gross_margin[1] == Dec("526.40")         # 1120 * (1.79 - 1.32)
    assert hold.revenue[1] == Dec("2004.80")
    assert hold.margin_pct == Dec("26.26")


def test_same_seed_same_result_different_seed_different():
    assert _opts() == _opts()
    m1 = next(o for o in _opts() if o.name == "MATCH")
    m2 = next(o for o in _opts(seed=7) if o.name == "MATCH")
    assert m1.units != m2.units


def test_no_gap_means_only_hold():
    opts = _opts(competitor_price=Dec("1.99"))
    assert [o.name for o in opts] == ["HOLD"]


def test_invalid_simulation_settings():
    with pytest.raises(ValueError):
        _opts(horizon_days=0)


# ---------- guardrails & choice ----------
def test_margin_floor_blocks_deep_cut():
    opts = {o.name: o for o in _opts()}
    checks = {r.rule_id: r for r in check_option(opts["BEAT"], Dec("1.79"),
                                                 margin_floor_pct=Dec("15"), max_price_step_pct=Dec("20"))}
    assert not checks["MARGIN_FLOOR"].passed           # (1.49-1.32)/1.49 = 11.4% < 15%
    assert checks["MAX_PRICE_STEP"].passed


def test_max_price_step_rule():
    opts = {o.name: o for o in _opts()}
    checks = {r.rule_id: r for r in check_option(opts["MATCH"], Dec("1.79"),
                                                 margin_floor_pct=Dec("5"), max_price_step_pct=Dec("10"))}
    assert not checks["MAX_PRICE_STEP"].passed         # 11.17% cut > 10%


def test_choose_picks_best_allowed_option():
    best, checks = choose_option(_opts(), Dec("1.79"), margin_floor_pct=Dec("15"), max_price_step_pct=Dec("20"))
    assert all(r.passed for r in checks[best.name])
    assert best.name in {"HOLD", "MATCH"}


def test_choose_falls_back_to_hold_when_everything_fails():
    best, _ = choose_option(_opts(), Dec("1.79"), margin_floor_pct=Dec("90"), max_price_step_pct=Dec("0"))
    assert best.name == "HOLD"


def test_choose_requires_options():
    with pytest.raises(ValueError):
        choose_option([], Dec("1"), margin_floor_pct=Dec("1"), max_price_step_pct=Dec("1"))


def test_high_elasticity_with_healthy_margin_makes_price_cut_win():
    # cost 1.00: HOLD earns 0.79/unit; MATCH earns 0.59/unit but sells (1.59/1.79)^-4 = 1.6x units
    opts = _opts(cost=Dec("1.00"), elasticity_mean=-4.0, elasticity_sd=0.2)
    best, _ = choose_option(opts, Dec("1.79"), margin_floor_pct=Dec("10"), max_price_step_pct=Dec("12"))
    assert best.name == "MATCH"                         # BEAT (-16.8%) breaks the 12% step rule


def test_low_margin_makes_hold_win_even_with_high_elasticity():
    best, _ = choose_option(_opts(elasticity_mean=-4.0, elasticity_sd=0.2), Dec("1.79"),
                            margin_floor_pct=Dec("10"), max_price_step_pct=Dec("20"))
    assert best.name == "HOLD"                          # 0.27 * 1.6 < 0.47 per unit


def test_confidence_bounds_and_ordering():
    assert 0.5 <= confidence(0, Dec("0")) <= confidence(3, Dec("8")) <= confidence(10, Dec("30")) <= 0.95


def test_kvi_halo_adds_margin_only_for_extra_units():
    no_halo = {o.name: o for o in _opts()}
    halo = {o.name: o for o in _opts(halo_margin_per_extra_unit=Dec("0.30"))}
    assert halo["HOLD"].gross_margin == no_halo["HOLD"].gross_margin           # no extra units, no halo
    extra_units = no_halo["MATCH"].units[1] - no_halo["HOLD"].units[1]
    assert float(halo["MATCH"].gross_margin[1]) == pytest.approx(
        float(no_halo["MATCH"].gross_margin[1] + extra_units * Dec("0.30")), abs=0.05)


def test_hold_weekly_erosion_zero_matches_default():
    assert _opts(hold_weekly_erosion_pct=Dec("0")) == _opts()


def test_hold_weekly_erosion_reduces_hold_monotonically():
    h0 = next(o for o in _opts(hold_weekly_erosion_pct=Dec("0")) if o.name == "HOLD")
    h1 = next(o for o in _opts(hold_weekly_erosion_pct=Dec("1")) if o.name == "HOLD")
    h2 = next(o for o in _opts(hold_weekly_erosion_pct=Dec("2")) if o.name == "HOLD")
    h5 = next(o for o in _opts(hold_weekly_erosion_pct=Dec("5")) if o.name == "HOLD")
    assert h0.units[1] > h1.units[1] > h2.units[1] > h5.units[1]
    assert h0.revenue[1] > h1.revenue[1] > h2.revenue[1] > h5.revenue[1]
    assert h0.gross_margin[1] > h1.gross_margin[1] > h2.gross_margin[1] > h5.gross_margin[1]


def test_hold_weekly_erosion_skips_when_no_undercut():
    no_gap = _opts(competitor_price=Dec("1.99"), hold_weekly_erosion_pct=Dec("5"))
    base = _opts(competitor_price=Dec("1.99"), hold_weekly_erosion_pct=Dec("0"))
    assert no_gap == base


@pytest.mark.parametrize("bad", ["-0.1", "-5", "100", "120"])
def test_hold_weekly_erosion_rejects_invalid_rate(bad):
    with pytest.raises(ValueError):
        _opts(hold_weekly_erosion_pct=Dec(bad))


def test_kvi_halo_uses_units_minus_hold_units_under_erosion():
    no_halo = {o.name: o for o in _opts(hold_weekly_erosion_pct=Dec("5"))}
    halo = {o.name: o for o in _opts(hold_weekly_erosion_pct=Dec("5"),
                                     halo_margin_per_extra_unit=Dec("0.30"))}
    assert halo["HOLD"].gross_margin == no_halo["HOLD"].gross_margin
    extra_vs_hold = no_halo["MATCH"].units[1] - no_halo["HOLD"].units[1]
    assert float(halo["MATCH"].gross_margin[1]) == pytest.approx(
        float(no_halo["MATCH"].gross_margin[1] + extra_vs_hold * Dec("0.30")), abs=0.05)


def test_model_version_bumped_for_1c():
    from engines.competitive import MODEL_VERSION
    assert MODEL_VERSION == "engines.competitive@1.1.0"
