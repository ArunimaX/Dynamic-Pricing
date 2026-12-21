"""Competitive pricing calculations (FR-4.04, simplified for v1).

Formulas
--------
unit price        = shelf price / pack size                       (GBP per l or kg)
price gap %       = (our unit price - their unit price) / their unit price * 100
                    positive => we are MORE expensive than the competitor
persistent gap    = the gap was >= threshold on each of the last `persistence_min_days` days
response option   = a candidate new shelf price: HOLD, MATCH (their unit price on our pack),
                    BEAT (a little below MATCH)
expected units    = recent units/day * horizon * (new price / current price) ** elasticity
                    (for HOLD when a competitor is cheaper and hold_weekly_erosion_pct > 0,
                     baseline volume compounds down by that weekly erosion rate each day)
gross margin      = units * (new price - unit cost)
                    + (units - hold_units) * halo margin  (KVI basket halo: margin on OTHER items
                      an extra KVI shopper buys relative to HOLD; 0 for non-KVIs; a policy assumption)
Uncertainty: elasticity is drawn 1,000 times from Normal(mean, sd) with a fixed seed
(Monte Carlo); P10/P50/P90 are the 10th/50th/90th percentiles of the results.
"""
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal

import numpy as np

MODEL_VERSION = "engines.competitive@1.1.0"
PENNY = Decimal("0.01")
TENTH = Decimal("0.1")


def D(x: object) -> Decimal:
    """Convert to Decimal via str (avoids float artefacts like 0.1000000000000000055)."""
    return x if isinstance(x, Decimal) else Decimal(str(x))


def unit_price(price: Decimal, pack_size: Decimal) -> Decimal:
    price, pack_size = D(price), D(pack_size)
    if price <= 0 or pack_size <= 0:
        raise ValueError("price and pack_size must be positive")
    return (price / pack_size).quantize(Decimal("0.0001"), ROUND_HALF_UP)


def price_gap_pct(our_price: Decimal, our_pack: Decimal,
                  their_price: Decimal, their_pack: Decimal) -> Decimal:
    ours = unit_price(our_price, our_pack)
    theirs = unit_price(their_price, their_pack)
    return ((ours - theirs) / theirs * 100).quantize(PENNY, ROUND_HALF_UP)


def persistent_days(gaps: Sequence[Decimal], threshold_pct: Decimal) -> int:
    """How many consecutive most-recent days (gaps are oldest first) the gap has been >= threshold.
    A gap is "persistent" when this is >= the policy's persistence_min_days."""
    n = 0
    for g in reversed(gaps):
        if D(g) < D(threshold_pct):
            break
        n += 1
    return n


def price_point_at_or_below(price: Decimal) -> Decimal:
    """Largest retail price ending in 9p that is <= price (min 0.09). 1.85 -> 1.79."""
    p = ((D(price) + PENNY) / TENTH).to_integral_value(ROUND_FLOOR) * TENTH - PENNY
    return max(p, Decimal("0.09")).quantize(PENNY)


@dataclass(frozen=True)
class OptionImpact:
    name: str
    new_price: Decimal
    margin_pct: Decimal                     # (price - cost) / price at the new price
    units: tuple[Decimal, Decimal, Decimal]          # P10, P50, P90 over the horizon
    revenue: tuple[Decimal, Decimal, Decimal]
    gross_margin: tuple[Decimal, Decimal, Decimal]


def _pcts(values: np.ndarray) -> tuple[Decimal, Decimal, Decimal]:
    p10, p50, p90 = np.percentile(values, [10, 50, 90])
    return tuple(D(round(float(v), 2)) for v in (p10, p50, p90))  # type: ignore[return-value]


def response_options(*, our_price: Decimal, our_pack: Decimal, cost: Decimal,
                     competitor_price: Decimal, competitor_pack: Decimal,
                     baseline_units_per_day: float, elasticity_mean: float, elasticity_sd: float,
                     horizon_days: int = 28, beat_pct: Decimal = Decimal("2"),
                     draws: int = 1000, seed: int = 42,
                     halo_margin_per_extra_unit: Decimal = Decimal("0"),
                     hold_weekly_erosion_pct: Decimal = Decimal("0")) -> list[OptionImpact]:
    """Simulate HOLD / MATCH / BEAT. Same elasticity draws for every option, so the
    options are compared fairly (common random numbers)."""
    our_price, cost = D(our_price), D(cost)
    erosion = D(hold_weekly_erosion_pct)
    if baseline_units_per_day < 0 or horizon_days < 1 or draws < 1:
        raise ValueError("invalid simulation settings")
    if erosion < 0 or erosion >= 100:
        raise ValueError("hold_weekly_erosion_pct must be in [0, 100)")
    comp_unit = unit_price(competitor_price, competitor_pack)
    match = price_point_at_or_below(comp_unit * D(our_pack))
    beat = price_point_at_or_below(comp_unit * D(our_pack) * (1 - D(beat_pct) / 100))

    candidates: dict[str, Decimal] = {"HOLD": our_price}
    has_undercut = match < our_price
    if has_undercut:                          # only respond if they are actually cheaper
        candidates["MATCH"] = match
        if beat < match:
            candidates["BEAT"] = beat

    rng = np.random.default_rng(seed)
    elasticity = np.minimum(rng.normal(elasticity_mean, elasticity_sd, draws), -0.1)  # demand slopes down
    base_units = baseline_units_per_day * horizon_days

    if has_undercut and erosion > 0:
        hold_factor = float(np.power(1.0 - float(erosion) / 100.0, np.arange(horizon_days) / 7.0).sum())
        hold_units = np.full(draws, baseline_units_per_day * hold_factor)
    else:
        hold_units = np.full(draws, base_units)

    results = []
    for name, price in candidates.items():
        if name == "HOLD":
            units = hold_units
        else:
            units = base_units * (float(price) / float(our_price)) ** elasticity
        results.append(OptionImpact(
            name=name,
            new_price=price,
            margin_pct=((price - cost) / price * 100).quantize(PENNY, ROUND_HALF_UP),
            units=_pcts(units),
            revenue=_pcts(units * float(price)),
            gross_margin=_pcts(units * float(price - cost)
                               + (units - hold_units) * float(D(halo_margin_per_extra_unit))),
        ))
    return results


@dataclass(frozen=True)
class RuleResult:
    rule_id: str
    passed: bool
    detail: str


def check_option(option: OptionImpact, current_price: Decimal, *, margin_floor_pct: Decimal,
                 max_price_step_pct: Decimal) -> list[RuleResult]:
    """Hard guardrails every option must pass (policy rules, DP-1)."""
    step = ((D(current_price) - option.new_price) / D(current_price) * 100).quantize(PENNY)
    return [
        RuleResult("MARGIN_FLOOR", option.margin_pct >= D(margin_floor_pct),
                   f"margin {option.margin_pct}% vs floor {margin_floor_pct}%"),
        RuleResult("MAX_PRICE_STEP", step <= D(max_price_step_pct),
                   f"price cut {step}% vs max {max_price_step_pct}%"),
    ]


def choose_option(options: Sequence[OptionImpact], current_price: Decimal, *,
                  margin_floor_pct: Decimal, max_price_step_pct: Decimal
                  ) -> tuple[OptionImpact, dict[str, list[RuleResult]]]:
    """Pick the option with the highest P50 gross margin among those passing every
    guardrail. HOLD always exists, so there is always an answer. Ties go to the option
    with the smaller price change (less disruption)."""
    if not options:
        raise ValueError("no options to choose from")
    checks = {o.name: check_option(o, current_price, margin_floor_pct=margin_floor_pct,
                                   max_price_step_pct=max_price_step_pct) for o in options}
    allowed = [o for o in options if all(r.passed for r in checks[o.name])] or \
              [o for o in options if o.name == "HOLD"] or list(options)
    best = max(allowed, key=lambda o: (o.gross_margin[1], o.new_price))
    return best, checks


def confidence(persist_days: int, gap_pct: Decimal) -> float:
    """Heuristic confidence in [0.5, 0.95]: longer-lasting, larger gaps are more certain."""
    score = 0.5 + 0.05 * min(max(persist_days, 0), 6) + 0.01 * min(float(gap_pct), 15)
    return round(min(score, 0.95), 2)
