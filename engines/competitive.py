"""Competitive pricing calculations (FR-4.04, hardened for Phase 1E).

Formulas
--------
unit price        = shelf price / pack size                       (GBP per l or kg)
price gap %       = 100 * (our unit price - their unit price) / their unit price
                    positive => our unit price is ABOVE the competitor (our premium)
competitor disc % = 100 * (our unit price - their unit price) / our unit price
                    positive => competitor is below our unit price
persistent gap    = consecutive calendar days ending on as_of where the exact gap >= threshold
response option   = a candidate new shelf price: HOLD, MATCH (their unit price on our pack),
                    BEAT (a little below MATCH)
expected units    = recent units/day * horizon * (new price / current price) ** elasticity
                    (for HOLD when a competitor is cheaper and hold_weekly_erosion_pct > 0,
                     baseline volume compounds down by that weekly erosion rate each day)
SKU gross profit  = units * (new price - unit cost)
basket halo       = (units - hold_units) * halo margin  (KVI ASSUMPTION; 0 for non-KVIs)
total gross margin = SKU gross profit + basket halo
Hard constraints  = EXACT Decimal cross-multiplication on source values before rounding:
                    (price - cost) * 100 >= margin_floor_pct * price
                    (current - proposed) * 100 <= max_price_step_pct * current
Uncertainty: elasticity is drawn 1,000 times from Normal(mean, sd) with a fixed seed
(Monte Carlo); P10/P50/P90 are conditional model scenarios, never guaranteed probabilities.
"""
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Any, Mapping

import numpy as np

MODEL_VERSION = "engines.competitive@1.1.0"
SUPPORTED_UNITS = frozenset({"l", "kg"})
GAP_DIRECTION = "our_unit_price_above_rival_pct"
PENNY = Decimal("0.01")
TENTH = Decimal("0.1")
HUNDRED = Decimal("100")


def D(x: object) -> Decimal:
    """Convert to Decimal via str (avoids float artefacts like 0.1000000000000000055)."""
    return x if isinstance(x, Decimal) else Decimal(str(x))


def unit_price(price: Decimal, pack_size: Decimal) -> Decimal:
    price, pack_size = D(price), D(pack_size)
    if not price.is_finite() or not pack_size.is_finite() or price <= 0 or pack_size <= 0:
        raise ValueError("price and pack_size must be positive")
    return (price / pack_size).quantize(Decimal("0.0001"), ROUND_HALF_UP)


def price_gap_pct(our_price: Decimal, our_pack: Decimal,
                  their_price: Decimal, their_pack: Decimal) -> Decimal:
    """100 * (our unit price - rival unit price) / rival unit price (rounded 2dp for display)."""
    ours = unit_price(our_price, our_pack)
    theirs = unit_price(their_price, their_pack)
    return ((ours - theirs) / theirs * HUNDRED).quantize(PENNY, ROUND_HALF_UP)


def competitor_discount_pct(our_price: Decimal, our_pack: Decimal,
                            their_price: Decimal, their_pack: Decimal) -> Decimal:
    """100 * (our unit price - rival unit price) / our unit price (rival discount from our price)."""
    ours = unit_price(our_price, our_pack)
    theirs = unit_price(their_price, their_pack)
    return ((ours - theirs) / ours * HUNDRED).quantize(PENNY, ROUND_HALF_UP)


def meets_gap_threshold(our_price: Decimal, our_pack: Decimal,
                        their_price: Decimal, their_pack: Decimal,
                        threshold_pct: Decimal) -> bool:
    """Exact Decimal threshold comparison on raw prices and pack sizes before display rounding.

    Uses exact cross-multiplication (no operational opt-out to rounded comparison):
        100 * our_price * competitor_pack >= (100 + threshold_pct) * competitor_price * our_pack
    """
    t = D(threshold_pct)
    op, osz = D(our_price), D(our_pack)
    tp, tsz = D(their_price), D(their_pack)
    if (not t.is_finite() or t < 0
            or not op.is_finite() or not osz.is_finite()
            or not tp.is_finite() or not tsz.is_finite()
            or op <= 0 or osz <= 0 or tp <= 0 or tsz <= 0):
        raise ValueError("prices and pack_size must be positive finite values and threshold_pct >= 0")
    lhs = HUNDRED * op * tsz
    rhs = (HUNDRED + t) * tp * osz
    return lhs >= rhs


def legacy_rounded_meets_gap_threshold(our_price: Decimal, our_pack: Decimal,
                                       their_price: Decimal, their_pack: Decimal,
                                       threshold_pct: Decimal) -> bool:
    """Diagnostic-only reproduction of the pre-Phase-1E-R 4dp rounded unit-price check.

    NOT for operational pricing workflows; retained strictly so regression tests can
    contrast historical false positives (e.g. £1.90/1.5L vs £2.39/2L @ 6%) with exact math.
    """
    t = D(threshold_pct)
    ours = unit_price(our_price, our_pack)
    theirs = unit_price(their_price, their_pack)
    return (ours - theirs) * HUNDRED >= t * theirs


def persistent_days(gaps: Sequence[Decimal], threshold_pct: Decimal) -> int:
    """Legacy positional helper: consecutive most-recent entries >= threshold."""
    n = 0
    for g in reversed(gaps):
        if D(g) < D(threshold_pct):
            break
        n += 1
    return n


@dataclass(frozen=True)
class DatedObservation:
    price_date: date
    our_price: Decimal | None
    our_pack: Decimal | None
    our_unit_price: Decimal | None
    competitor_price: Decimal | None
    competitor_pack: Decimal | None
    competitor_unit_price: Decimal | None
    gap_pct: Decimal | None
    competitor_discount_pct: Decimal | None
    at_or_above_threshold: bool | None
    status: str  # OK | MISSING_OUR_PRICE | MISSING_COMPETITOR_PRICE | MISSING_BOTH

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.price_date.isoformat(),
            "our_price": str(self.our_price) if self.our_price is not None else None,
            "our_pack": str(self.our_pack) if self.our_pack is not None else None,
            "our_unit_price": str(self.our_unit_price) if self.our_unit_price is not None else None,
            "competitor_price": str(self.competitor_price) if self.competitor_price is not None else None,
            "competitor_pack": str(self.competitor_pack) if self.competitor_pack is not None else None,
            "competitor_unit_price": (
                str(self.competitor_unit_price) if self.competitor_unit_price is not None else None
            ),
            "gap_pct": str(self.gap_pct) if self.gap_pct is not None else None,
            "competitor_discount_pct": (
                str(self.competitor_discount_pct) if self.competitor_discount_pct is not None else None
            ),
            "at_or_above_threshold": self.at_or_above_threshold,
            "status": self.status,
        }


@dataclass(frozen=True)
class SeriesAlignment:
    observations: tuple[DatedObservation, ...]
    trailing_run: int
    days_at_or_above_threshold: int
    current_gap_pct: Decimal | None
    current_gap_exact_num: Decimal | None  # exact (ours - theirs) for tie-breaking
    current_gap_exact_den: Decimal | None  # exact theirs for tie-breaking
    current_competitor_discount_pct: Decimal | None
    latest_own: Mapping[str, Any] | None
    latest_comp: Mapping[str, Any] | None
    future_rows_ignored: int
    duplicates_deduped: int
    quarantine_reason: str | None = None
    quarantine_detail: str | None = None


def _dedupe_by_date(rows: Sequence[Mapping[str, Any]], *, kind: str, as_of: date,
                    default_unit: str, default_pack: Decimal | None = None
                    ) -> tuple[dict[date, dict[str, Any]], int, int]:
    """Validate and index rows by calendar date, ignoring future rows.
    Rejects conflicting duplicate keys with ValueError."""
    by_date: dict[date, dict[str, Any]] = {}
    future_ignored = 0
    deduped = 0
    for r in rows:
        d = r["price_date"]
        if isinstance(d, str):
            d = date.fromisoformat(d)
        if d > as_of:
            future_ignored += 1
            continue
        price = D(r["price"])
        pack = D(r["pack_size"]) if r.get("pack_size") is not None else (
            D(default_pack) if default_pack is not None else Decimal("0")
        )
        unit = str(r.get("unit", default_unit))
        norm = {"price_date": d, "price": price, "pack_size": pack, "unit": unit}
        if d in by_date:
            prev = by_date[d]
            if prev["price"] != norm["price"] or prev["pack_size"] != norm["pack_size"] or prev["unit"] != norm["unit"]:
                raise ValueError(f"conflicting duplicate {kind} key for date {d.isoformat()}: {prev} vs {norm}")
            deduped += 1
            continue
        by_date[d] = norm
    return by_date, future_ignored, deduped


def align_dated_observations(
    *,
    own_rows: Sequence[Mapping[str, Any]],
    comp_rows: Sequence[Mapping[str, Any]],
    as_of: date,
    lookback_days: int,
    threshold_pct: Decimal,
    our_unit: str,
    our_pack: Decimal,
) -> SeriesAlignment:
    """Join own and competitor observations by SKU and actual calendar date.

    Preserves explicit missingness (never forward-fills unknown prices).
    Raises ValueError on conflicting duplicate keys.
    Returns typed quarantine_reason for unsupported/incompatible units or invalid pack/price.
    """
    if lookback_days < 1:
        raise ValueError("lookback_days must be >= 1")
    our_pack_d = D(our_pack)
    if our_unit not in SUPPORTED_UNITS:
        return SeriesAlignment(
            observations=(), trailing_run=0, days_at_or_above_threshold=0,
            current_gap_pct=None, current_gap_exact_num=None, current_gap_exact_den=None,
            current_competitor_discount_pct=None, latest_own=None, latest_comp=None,
            future_rows_ignored=0, duplicates_deduped=0,
            quarantine_reason="UNSUPPORTED_UNIT",
            quarantine_detail=f"unsupported unit {our_unit!r}; supported: {sorted(SUPPORTED_UNITS)}",
        )
    if not our_pack_d.is_finite() or our_pack_d <= 0:
        return SeriesAlignment(
            observations=(), trailing_run=0, days_at_or_above_threshold=0,
            current_gap_pct=None, current_gap_exact_num=None, current_gap_exact_den=None,
            current_competitor_discount_pct=None, latest_own=None, latest_comp=None,
            future_rows_ignored=0, duplicates_deduped=0,
            quarantine_reason="INVALID_PACK_SIZE",
            quarantine_detail=f"our pack_size must be positive, got {our_pack_d}",
        )

    own_by_date, own_fut, own_dup = _dedupe_by_date(
        own_rows, kind="our_price", as_of=as_of, default_unit=our_unit, default_pack=our_pack_d
    )
    comp_by_date, comp_fut, comp_dup = _dedupe_by_date(
        comp_rows, kind="competitor_price", as_of=as_of, default_unit=our_unit
    )
    future_ignored = own_fut + comp_fut
    deduped = own_dup + comp_dup

    # Validate unit & pack/price integrity across all retained observations
    for kind, mapping in (("our_price", own_by_date), ("competitor_price", comp_by_date)):
        for d, row in sorted(mapping.items()):
            if row["unit"] not in SUPPORTED_UNITS:
                return SeriesAlignment(
                    observations=(), trailing_run=0, days_at_or_above_threshold=0,
                    current_gap_pct=None, current_gap_exact_num=None, current_gap_exact_den=None,
                    current_competitor_discount_pct=None, latest_own=None, latest_comp=None,
                    future_rows_ignored=future_ignored, duplicates_deduped=deduped,
                    quarantine_reason="UNSUPPORTED_UNIT",
                    quarantine_detail=f"{kind} {d.isoformat()} unsupported unit {row['unit']!r}",
                )
            if row["unit"] != our_unit:
                return SeriesAlignment(
                    observations=(), trailing_run=0, days_at_or_above_threshold=0,
                    current_gap_pct=None, current_gap_exact_num=None, current_gap_exact_den=None,
                    current_competitor_discount_pct=None, latest_own=None, latest_comp=None,
                    future_rows_ignored=future_ignored, duplicates_deduped=deduped,
                    quarantine_reason="INCOMPATIBLE_UNIT",
                    quarantine_detail=f"{kind} {d.isoformat()} unit {row['unit']!r} != {our_unit!r}",
                )
            if not row["pack_size"].is_finite() or row["pack_size"] <= 0:
                return SeriesAlignment(
                    observations=(), trailing_run=0, days_at_or_above_threshold=0,
                    current_gap_pct=None, current_gap_exact_num=None, current_gap_exact_den=None,
                    current_competitor_discount_pct=None, latest_own=None, latest_comp=None,
                    future_rows_ignored=future_ignored, duplicates_deduped=deduped,
                    quarantine_reason="INVALID_PACK_SIZE",
                    quarantine_detail=f"{kind} {d.isoformat()} pack_size {row['pack_size']} must be > 0",
                )
            if not row["price"].is_finite() or row["price"] <= 0:
                return SeriesAlignment(
                    observations=(), trailing_run=0, days_at_or_above_threshold=0,
                    current_gap_pct=None, current_gap_exact_num=None, current_gap_exact_den=None,
                    current_competitor_discount_pct=None, latest_own=None, latest_comp=None,
                    future_rows_ignored=future_ignored, duplicates_deduped=deduped,
                    quarantine_reason="INVALID_PRICE",
                    quarantine_detail=f"{kind} {d.isoformat()} price {row['price']} must be > 0",
                )

    start = as_of - timedelta(days=lookback_days - 1)
    observations: list[DatedObservation] = []
    days_ge = 0
    for offset in range(lookback_days):
        d = start + timedelta(days=offset)
        o = own_by_date.get(d)
        c = comp_by_date.get(d)
        if o is None and c is None:
            observations.append(DatedObservation(
                d, None, None, None, None, None, None, None, None, None, "MISSING_BOTH"))
        elif o is None:
            cp_u = unit_price(c["price"], c["pack_size"])
            observations.append(DatedObservation(
                d, None, None, None, c["price"], c["pack_size"], cp_u, None, None, None, "MISSING_OUR_PRICE"))
        elif c is None:
            op_u = unit_price(o["price"], o["pack_size"])
            observations.append(DatedObservation(
                d, o["price"], o["pack_size"], op_u, None, None, None, None, None, None, "MISSING_COMPETITOR_PRICE"))
        else:
            op_u = unit_price(o["price"], o["pack_size"])
            cp_u = unit_price(c["price"], c["pack_size"])
            gap = ((op_u - cp_u) / cp_u * HUNDRED).quantize(PENNY, ROUND_HALF_UP)
            disc = ((op_u - cp_u) / op_u * HUNDRED).quantize(PENNY, ROUND_HALF_UP)
            qualifies = meets_gap_threshold(o["price"], o["pack_size"], c["price"], c["pack_size"], threshold_pct)
            if qualifies:
                days_ge += 1
            observations.append(DatedObservation(
                d, o["price"], o["pack_size"], op_u, c["price"], c["pack_size"], cp_u,
                gap, disc, qualifies, "OK",
            ))

    trailing = 0
    for obs in reversed(observations):
        if obs.status != "OK" or not obs.at_or_above_threshold:
            break
        trailing += 1

    last_obs = observations[-1]
    latest_own = own_by_date.get(as_of)
    latest_comp = comp_by_date.get(as_of)
    exact_num = (
        latest_own["price"] * latest_comp["pack_size"] - latest_comp["price"] * latest_own["pack_size"]
        if last_obs.status == "OK" and latest_own is not None and latest_comp is not None
        else None
    )
    exact_den = (
        latest_comp["price"] * latest_own["pack_size"]
        if last_obs.status == "OK" and latest_own is not None and latest_comp is not None
        else None
    )
    q_reason = None
    q_detail = None
    if latest_own is None:
        q_reason = "MISSING_OWN_PRICE"
        q_detail = f"missing our_price on {as_of.isoformat()}"
    return SeriesAlignment(
        observations=tuple(observations),
        trailing_run=trailing,
        days_at_or_above_threshold=days_ge,
        current_gap_pct=last_obs.gap_pct,
        current_gap_exact_num=exact_num,
        current_gap_exact_den=exact_den,
        current_competitor_discount_pct=last_obs.competitor_discount_pct,
        latest_own=latest_own,
        latest_comp=latest_comp,
        future_rows_ignored=future_ignored,
        duplicates_deduped=deduped,
        quarantine_reason=q_reason,
        quarantine_detail=q_detail,
    )


def compare_competitor_candidates(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Deterministic ordering: higher exact current gap, then longer trailing run, then lower competitor_id."""
    a_num, a_den = D(a["gap_exact_num"]), D(a["gap_exact_den"])
    b_num, b_den = D(b["gap_exact_num"]), D(b["gap_exact_den"])
    # Cross-multiply exact positive denominators: a_num/a_den > b_num/b_den
    lhs, rhs = a_num * b_den, b_num * a_den
    if lhs != rhs:
        return lhs > rhs
    if a["persist_days"] != b["persist_days"]:
        return int(a["persist_days"]) > int(b["persist_days"])
    return str(a["competitor_id"]) < str(b["competitor_id"])


def price_point_at_or_below(price: Decimal) -> Decimal:
    """Largest retail price ending in 9p that is <= price (min 0.09). 1.85 -> 1.79."""
    p = ((D(price) + PENNY) / TENTH).to_integral_value(ROUND_FLOOR) * TENTH - PENNY
    return max(p, Decimal("0.09")).quantize(PENNY)


@dataclass(frozen=True)
class OptionImpact:
    name: str
    new_price: Decimal
    margin_pct: Decimal                                     # rounded 2dp display margin %
    units: tuple[Decimal, Decimal, Decimal]                 # P10, P50, P90 over the horizon
    revenue: tuple[Decimal, Decimal, Decimal]
    gross_margin: tuple[Decimal, Decimal, Decimal]          # total = sku_gross_margin + halo_contribution
    cost: Decimal | None = None
    sku_gross_margin: tuple[Decimal, Decimal, Decimal] | None = None
    halo_contribution: tuple[Decimal, Decimal, Decimal] | None = None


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
    """Simulate HOLD / MATCH / BEAT. Same elasticity draws for every option (common random numbers).

    Separates pure SKU gross profit from assumed extra KVI basket halo contribution.
    """
    our_price, our_pack_d, cost = D(our_price), D(our_pack), D(cost)
    comp_price_d, comp_pack_d = D(competitor_price), D(competitor_pack)
    erosion = D(hold_weekly_erosion_pct)
    if (not our_price.is_finite() or our_price <= 0
            or not our_pack_d.is_finite() or our_pack_d <= 0
            or not comp_price_d.is_finite() or comp_price_d <= 0
            or not comp_pack_d.is_finite() or comp_pack_d <= 0
            or not cost.is_finite() or cost < 0):
        raise ValueError("prices and pack sizes must be positive finite values and cost non-negative")
    if baseline_units_per_day < 0 or horizon_days < 1 or draws < 1:
        raise ValueError("invalid simulation settings")
    if not erosion.is_finite() or erosion < 0 or erosion >= 100:
        raise ValueError("hold_weekly_erosion_pct must be in [0, 100)")
    # Use raw source ratio before retail price-point rounding (no premature 4dp quantization)
    raw_match = comp_price_d * our_pack_d / comp_pack_d
    match = price_point_at_or_below(raw_match)
    beat = price_point_at_or_below(raw_match * (1 - D(beat_pct) / HUNDRED))

    candidates: dict[str, Decimal] = {"HOLD": our_price}
    has_undercut = match < our_price
    if has_undercut:
        candidates["MATCH"] = match
        if beat < match:
            candidates["BEAT"] = beat

    rng = np.random.default_rng(seed)
    elasticity = np.minimum(rng.normal(elasticity_mean, elasticity_sd, draws), -0.1)
    base_units = baseline_units_per_day * horizon_days

    if has_undercut and erosion > 0:
        hold_factor = float(np.power(1.0 - float(erosion) / 100.0, np.arange(horizon_days) / 7.0).sum())
        hold_units = np.full(draws, baseline_units_per_day * hold_factor)
    else:
        hold_units = np.full(draws, base_units)

    halo_unit = float(D(halo_margin_per_extra_unit))
    results = []
    for name, price in candidates.items():
        if name == "HOLD":
            units = hold_units
        else:
            units = base_units * (float(price) / float(our_price)) ** elasticity
        sku_profit_arr = units * float(price - cost)
        halo_arr = (units - hold_units) * halo_unit
        total_arr = sku_profit_arr + halo_arr
        results.append(OptionImpact(
            name=name,
            new_price=price,
            margin_pct=((price - cost) / price * HUNDRED).quantize(PENNY, ROUND_HALF_UP),
            units=_pcts(units),
            revenue=_pcts(units * float(price)),
            gross_margin=_pcts(total_arr),
            cost=cost,
            sku_gross_margin=_pcts(sku_profit_arr),
            halo_contribution=_pcts(halo_arr),
        ))
    return results


@dataclass(frozen=True)
class RuleResult:
    rule_id: str
    passed: bool
    detail: str


def check_exact_price_constraints(
    *,
    current_price: Decimal,
    proposed_price: Decimal,
    cost: Decimal,
    margin_floor_pct: Decimal,
    max_price_step_pct: Decimal,
) -> list[RuleResult]:
    """Exact Decimal constraint checks on source values before any display rounding.

    Margin floor: (proposed - cost) * 100 >= margin_floor_pct * proposed
    Max step:     (current - proposed) * 100 <= max_price_step_pct * current
    """
    curr = D(current_price)
    prop = D(proposed_price)
    c = D(cost)
    floor = D(margin_floor_pct)
    cap = D(max_price_step_pct)
    if (not curr.is_finite() or not prop.is_finite() or not c.is_finite()
            or not floor.is_finite() or not cap.is_finite()
            or curr <= 0 or prop <= 0 or c < 0):
        raise ValueError("current_price and proposed_price must be positive and cost non-negative")

    margin_lhs = (prop - c) * HUNDRED
    margin_rhs = floor * prop
    margin_ok = margin_lhs >= margin_rhs
    exact_margin = ((prop - c) / prop * HUNDRED).quantize(Decimal("0.0001"), ROUND_HALF_UP)
    disp_margin = ((prop - c) / prop * HUNDRED).quantize(PENNY, ROUND_HALF_UP)
    if margin_ok:
        margin_detail = f"margin {disp_margin}% (exact {exact_margin}%) vs floor {floor}%"
    else:
        margin_detail = (
            f"margin {exact_margin}% (displays {disp_margin}%) vs floor {floor}% — "
            f"exact check failed: ({prop}-{c})*100={margin_lhs} < {floor}*{prop}={margin_rhs}"
        )

    step_lhs = (curr - prop) * HUNDRED
    step_rhs = cap * curr
    step_ok = step_lhs <= step_rhs
    exact_step = ((curr - prop) / curr * HUNDRED).quantize(Decimal("0.0001"), ROUND_HALF_UP)
    disp_step = ((curr - prop) / curr * HUNDRED).quantize(PENNY, ROUND_HALF_UP)
    if step_ok:
        step_detail = f"price cut {disp_step}% (exact {exact_step}%) vs max {cap}%"
    else:
        step_detail = (
            f"price cut {exact_step}% (displays {disp_step}%) vs max {cap}% — "
            f"exact check failed: ({curr}-{prop})*100={step_lhs} > {cap}*{curr}={step_rhs}"
        )

    return [
        RuleResult("MARGIN_FLOOR", margin_ok, margin_detail),
        RuleResult("MAX_PRICE_STEP", step_ok, step_detail),
    ]


def check_option(option: OptionImpact, current_price: Decimal, *, margin_floor_pct: Decimal,
                 max_price_step_pct: Decimal, cost: Decimal | None = None) -> list[RuleResult]:
    """Hard guardrails every option must pass (policy rules, DP-1).

    Uses exact Decimal cross-multiplication on source price/cost values before rounding.
    """
    src_cost = D(cost) if cost is not None else option.cost
    if src_cost is not None:
        return check_exact_price_constraints(
            current_price=current_price,
            proposed_price=option.new_price,
            cost=src_cost,
            margin_floor_pct=margin_floor_pct,
            max_price_step_pct=max_price_step_pct,
        )
    # Fallback only if a caller constructed a bare OptionImpact without source cost
    curr = D(current_price)
    if not curr.is_finite() or not option.new_price.is_finite() or curr <= 0 or option.new_price <= 0:
        raise ValueError("prices must be positive")
    step_lhs = (curr - option.new_price) * HUNDRED
    step_rhs = D(max_price_step_pct) * curr
    step_disp = ((curr - option.new_price) / curr * HUNDRED).quantize(PENNY, ROUND_HALF_UP)
    return [
        RuleResult("MARGIN_FLOOR", option.margin_pct >= D(margin_floor_pct),
                   f"margin {option.margin_pct}% vs floor {margin_floor_pct}%"),
        RuleResult("MAX_PRICE_STEP", step_lhs <= step_rhs,
                   f"price cut {step_disp}% vs max {max_price_step_pct}%"),
    ]


@dataclass(frozen=True)
class SelectionResult:
    chosen: OptionImpact
    checks: dict[str, list[RuleResult]]
    feasible_options: tuple[str, ...]
    has_feasible_option: bool
    blocked_reason: str | None


def choose_option_result(options: Sequence[OptionImpact], current_price: Decimal, *,
                         margin_floor_pct: Decimal, max_price_step_pct: Decimal,
                         cost: Decimal | None = None) -> SelectionResult:
    """Evaluate all options with exact constraints and distinguish feasible vs infeasible fallback HOLD."""
    if not options:
        raise ValueError("no options to choose from")
    checks = {
        o.name: check_option(
            o, current_price,
            margin_floor_pct=margin_floor_pct,
            max_price_step_pct=max_price_step_pct,
            cost=cost,
        )
        for o in options
    }
    feasible = [o for o in options if all(r.passed for r in checks[o.name])]
    if feasible:
        best = max(feasible, key=lambda o: (o.gross_margin[1], o.new_price))
        return SelectionResult(
            chosen=best,
            checks=checks,
            feasible_options=tuple(o.name for o in feasible),
            has_feasible_option=True,
            blocked_reason=None,
        )
    fallback_pool = [o for o in options if o.name == "HOLD"] or list(options)
    best = max(fallback_pool, key=lambda o: (o.gross_margin[1], o.new_price))
    failed_summary = "; ".join(
        f"{o.name}: " + ", ".join(r.detail for r in checks[o.name] if not r.passed)
        for o in options
    )
    return SelectionResult(
        chosen=best,
        checks=checks,
        feasible_options=(),
        has_feasible_option=False,
        blocked_reason=f"no permitted options pass hard policy constraints ({failed_summary})",
    )


def choose_option(options: Sequence[OptionImpact], current_price: Decimal, *,
                  margin_floor_pct: Decimal, max_price_step_pct: Decimal,
                  cost: Decimal | None = None
                  ) -> tuple[OptionImpact, dict[str, list[RuleResult]]]:
    """Backwards-compatible wrapper. Pick highest P50 gross margin among permitted options;
    falls back to HOLD as a diagnostic when no option passes."""
    sel = choose_option_result(
        options, current_price,
        margin_floor_pct=margin_floor_pct,
        max_price_step_pct=max_price_step_pct,
        cost=cost,
    )
    return sel.chosen, sel.checks


REQUIRED_RULES = frozenset({"MARGIN_FLOOR", "MAX_PRICE_STEP"})


def confidence(persist_days: int, gap_pct: Decimal) -> float:
    """Heuristic gap-strength score in [0.5, 0.95] (NOT probability of profit)."""
    score = 0.5 + 0.05 * min(max(persist_days, 0), 6) + 0.01 * min(float(gap_pct), 15)
    return round(min(score, 0.95), 2)
