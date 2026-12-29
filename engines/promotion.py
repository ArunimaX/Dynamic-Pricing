"""Pure deterministic financial, break-even, constraint, grid, and portfolio engines (Phase 5-R2).

All money is Decimal. Full input precision is preserved until final money quantization.
Zero I/O, zero database access, zero LLM calls.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
import hashlib
import json
from pathlib import Path
from typing import Any

from contracts.promotion import (
    DiscountBasis,
    FundingTerms,
    HalfOpenWindow,
    PromotionAction,
    PromotionCandidate,
    PromotionEconomics,
    PromotionMechanic,
    PromotionPlanResult,
)

CALCULATION_VERSION = "promotion-engine@2.0.0"
_CENT = Decimal("0.01")
_MONEY4 = Decimal("0.0001")
_HUNDRED = Decimal("100")


def load_promotion_policy(path: Path | None = None) -> tuple[dict[str, Any], str]:
    p = path or (Path(__file__).resolve().parent.parent / "policy" / "promotion_optimization.v1.json")
    raw = p.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    return json.loads(raw.decode("utf-8")), digest


def _q2(v: Decimal) -> Decimal:
    return v.quantize(_CENT, rounding=ROUND_HALF_UP)


def _ceil_div_int(num: Decimal, den: Decimal) -> int:
    if den <= Decimal("0"):
        raise ValueError("denominator must be > 0 for ceiling division")
    if num <= Decimal("0"):
        return 0
    q = (num / den).to_integral_value(rounding=ROUND_CEILING)
    # Guard against Decimal division rounding edge cases: ensure q * den >= num and (q-1) * den < num
    qi = int(q)
    while Decimal(qi) * den < num:
        qi += 1
    while qi > 0 and Decimal(qi - 1) * den >= num:
        qi -= 1
    return qi


def _scopes_overlap(scope_a: str, scope_b: str) -> bool:
    sa, sb = scope_a.strip().upper(), scope_b.strip().upper()
    if sa == sb:
        return True
    return sa == "ALL" or sb == "ALL"


def _ending_allowed(price: Decimal, allowed_endings: tuple[str, ...]) -> bool:
    if price != _q2(price):
        return False
    frac = price - price.to_integral_value(rounding=ROUND_FLOOR)
    frac_s = f"{frac:.2f}"
    return frac_s in allowed_endings


def compute_funding_applied(funding: FundingTerms, fulfilled_units: int, currency: str) -> Decimal:
    """Apply ONLY verified funding matching currency, capped by cap_amount (unrounded intermediate precision)."""
    if not funding.verified or fulfilled_units <= 0:
        return Decimal("0.00")
    if funding.currency != currency:
        raise ValueError(f"CURRENCY_MISMATCH: funding currency {funding.currency} != {currency}")
    raw = funding.per_unit_funding * Decimal(fulfilled_units)
    if funding.cap_amount is not None:
        raw = min(raw, funding.cap_amount)
    return raw


def _net_contribution_exact(
    q: int,
    *,
    promo_price: Decimal,
    unit_cost: Decimal,
    funding: FundingTerms,
    currency: str,
    incremental_fixed_cost: Decimal,
    incremental_logistics_cost: Decimal,
    cannibalization_cost: Decimal,
    post_event_displacement_cost: Decimal,
    evidenced_halo_benefit: Decimal,
) -> Decimal:
    """Single exact Decimal cash-flow function shared by expected, downside, upside, and break-even."""
    fc = compute_funding_applied(funding, q, currency)
    return (
        (promo_price - unit_cost) * Decimal(q)
        + fc
        + evidenced_halo_benefit
        - incremental_fixed_cost
        - incremental_logistics_cost
        - cannibalization_cost
        - post_event_displacement_cost
    )


def _solve_piecewise_thresholds(
    *,
    base_contrib: Decimal,
    promo_price: Decimal,
    unit_cost: Decimal,
    funding: FundingTerms,
    currency: str,
    incremental_fixed_cost: Decimal,
    incremental_logistics_cost: Decimal,
    cannibalization_cost: Decimal,
    post_event_displacement_cost: Decimal,
    evidenced_halo_benefit: Decimal,
) -> tuple[int | None, int | None]:
    """Exact piecewise-linear solver for whole-unit break-even (nc >= base) and first strictly profitable (nc > base).

    Preserves full Decimal precision (no premature rounding). Handles:
    - uncapped funding
    - capped funding with zero or negative base unit margin (before cap slope may be positive!)
    - exact cap boundaries
    - flat or negative slopes (returns None when unreachable)
    """
    fixed_needed = (
        base_contrib
        + incremental_fixed_cost
        + incremental_logistics_cost
        + cannibalization_cost
        + post_event_displacement_cost
        - evidenced_halo_benefit
    )
    m_base = promo_price - unit_cost  # exact unrounded unit contribution
    has_active_funding = funding.verified and funding.per_unit_funding > Decimal("0")
    if has_active_funding and funding.currency != currency:
        raise ValueError(f"CURRENCY_MISMATCH: funding currency {funding.currency} != {currency}")

    def _find_first(strict: bool) -> int | None:
        def _ok(q: int) -> bool:
            nc = _net_contribution_exact(
                q,
                promo_price=promo_price,
                unit_cost=unit_cost,
                funding=funding,
                currency=currency,
                incremental_fixed_cost=incremental_fixed_cost,
                incremental_logistics_cost=incremental_logistics_cost,
                cannibalization_cost=cannibalization_cost,
                post_event_displacement_cost=post_event_displacement_cost,
                evidenced_halo_benefit=evidenced_halo_benefit,
            )
            return nc > base_contrib if strict else nc >= base_contrib

        def _min_int_in_interval(slope: Decimal, rhs: Decimal, q_lo: int, q_hi: int | None) -> int | None:
            # Find smallest integer q in [q_lo, q_hi] such that slope * q >= rhs (or > rhs if strict).
            if slope <= Decimal("0"):
                # Non-increasing: best chance is q_lo
                return q_lo if _ok(q_lo) else None
            q_est = _ceil_div_int(rhs, slope)
            if strict and Decimal(q_est) * slope == rhs:
                q_est += 1
            q_cand = max(q_lo, q_est)
            if q_hi is not None and q_cand > q_hi:
                return None
            return q_cand if _ok(q_cand) else None

        if not has_active_funding:
            return _min_int_in_interval(m_base, fixed_needed, 0, None)

        if funding.cap_amount is None:
            return _min_int_in_interval(m_base + funding.per_unit_funding, fixed_needed, 0, None)

        # Piecewise: [0, q_knot] with slope m_base + f, and [q_knot + 1, inf) with slope m_base & +cap_amount
        # Knot is largest integer where per_unit_funding * q <= cap_amount
        q_knot = int((funding.cap_amount / funding.per_unit_funding).to_integral_value(rounding=ROUND_FLOOR))
        cand_pre = _min_int_in_interval(m_base + funding.per_unit_funding, fixed_needed, 0, q_knot)
        if cand_pre is not None:
            return cand_pre
        return _min_int_in_interval(m_base, fixed_needed - funding.cap_amount, q_knot + 1, None)

    return _find_first(strict=False), _find_first(strict=True)


def evaluate_promotion_economics(
    *,
    regular_price: Decimal,
    promo_price: Decimal,
    unit_cost: Decimal,
    baseline_fulfilled_units: int,
    expected_demand_units: int,
    available_stock_units: int,
    incremental_fixed_cost: Decimal = Decimal("0.00"),
    incremental_logistics_cost: Decimal = Decimal("0.00"),
    cannibalization_cost: Decimal = Decimal("0.00"),
    post_event_displacement_cost: Decimal = Decimal("0.00"),
    evidenced_halo_benefit: Decimal = Decimal("0.00"),
    funding: FundingTerms | None = None,
    currency: str = "GBP",
    conservative_demand_units: int | None = None,
    upside_demand_units: int | None = None,
) -> PromotionEconomics:
    """Evaluate a single promotion alternative against one no-promotion baseline over identical horizon."""
    for name, val in (
        ("regular_price", regular_price),
        ("promo_price", promo_price),
        ("unit_cost", unit_cost),
        ("incremental_fixed_cost", incremental_fixed_cost),
        ("incremental_logistics_cost", incremental_logistics_cost),
        ("cannibalization_cost", cannibalization_cost),
        ("post_event_displacement_cost", post_event_displacement_cost),
        ("evidenced_halo_benefit", evidenced_halo_benefit),
    ):
        if isinstance(val, bool) or not isinstance(val, Decimal) or not val.is_finite():
            raise ValueError(f"INVALID_DECIMAL: {name}={val!r}")
    if regular_price <= Decimal("0") or promo_price <= Decimal("0") or unit_cost < Decimal("0"):
        raise ValueError("INVALID_PRICE_OR_COST: prices must be > 0 and unit_cost must be >= 0")
    for name, val in (
        ("incremental_fixed_cost", incremental_fixed_cost),
        ("incremental_logistics_cost", incremental_logistics_cost),
        ("cannibalization_cost", cannibalization_cost),
        ("post_event_displacement_cost", post_event_displacement_cost),
        ("evidenced_halo_benefit", evidenced_halo_benefit),
    ):
        if val < Decimal("0"):
            raise ValueError(f"NEGATIVE_COST_OR_ADJUSTMENT: {name} must be >= 0, got {val}")
    for uname, uval in (
        ("baseline_fulfilled_units", baseline_fulfilled_units),
        ("expected_demand_units", expected_demand_units),
        ("available_stock_units", available_stock_units),
    ):
        if isinstance(uval, bool) or not isinstance(uval, int) or uval < 0:
            raise ValueError(f"INVALID_UNITS: {uname}={uval!r} must be a non-negative integer")
    if baseline_fulfilled_units > available_stock_units:
        raise ValueError(
            f"IMPOSSIBLE_BASELINE_EXCEEDS_STOCK: baseline_fulfilled_units ({baseline_fulfilled_units}) "
            f"> available_stock_units ({available_stock_units})"
        )
    if conservative_demand_units is not None:
        if isinstance(conservative_demand_units, bool) or not isinstance(conservative_demand_units, int):
            raise ValueError(f"INVALID_SCENARIO_ORDER: conservative_demand_units={conservative_demand_units!r} must be an integer")
        if conservative_demand_units < 0 or conservative_demand_units > expected_demand_units:
            raise ValueError(
                f"INVALID_SCENARIO_ORDER: conservative_demand_units ({conservative_demand_units}) "
                f"must satisfy 0 <= conservative <= expected ({expected_demand_units})"
            )
    if upside_demand_units is not None:
        if isinstance(upside_demand_units, bool) or not isinstance(upside_demand_units, int):
            raise ValueError(f"INVALID_SCENARIO_ORDER: upside_demand_units={upside_demand_units!r} must be an integer")
        if upside_demand_units < expected_demand_units:
            raise ValueError(
                f"INVALID_SCENARIO_ORDER: upside_demand_units ({upside_demand_units}) "
                f"must be >= expected ({expected_demand_units})"
            )

    f_terms = funding or FundingTerms(currency=currency)
    if currency != "GBP":
        raise ValueError(f"UNSUPPORTED_CURRENCY: policy thresholds are denominated in GBP, got {currency}")
    if f_terms.currency != currency:
        raise ValueError(f"CURRENCY_MISMATCH: funding currency {f_terms.currency} != {currency}")

    # Preserve exact precision for baseline & net contribution, rounding only at output boundary
    base_rev_exact = regular_price * Decimal(baseline_fulfilled_units)
    base_contrib_exact = (regular_price - unit_cost) * Decimal(baseline_fulfilled_units)

    fulfilled = min(expected_demand_units, available_stock_units)
    unmet = max(0, expected_demand_units - fulfilled)
    unit_contrib_exact = promo_price - unit_cost

    promo_rev_exact = promo_price * Decimal(fulfilled)
    var_cogs_exact = unit_cost * Decimal(fulfilled)
    gross_contrib_exact = promo_rev_exact - var_cogs_exact
    funding_exact = compute_funding_applied(f_terms, fulfilled, currency)
    net_exact = _net_contribution_exact(
        fulfilled,
        promo_price=promo_price,
        unit_cost=unit_cost,
        funding=f_terms,
        currency=currency,
        incremental_fixed_cost=incremental_fixed_cost,
        incremental_logistics_cost=incremental_logistics_cost,
        cannibalization_cost=cannibalization_cost,
        post_event_displacement_cost=post_event_displacement_cost,
        evidenced_halo_benefit=evidenced_halo_benefit,
    )
    delta_exact = net_exact - base_contrib_exact

    # Budget exposure includes fixed campaign spend + markdown cost (never double-deducted from profit!)
    markdown_exact = max(Decimal("0"), regular_price - promo_price) * Decimal(fulfilled)
    budget_exposure_exact = incremental_fixed_cost + markdown_exact

    be_units, first_prof = _solve_piecewise_thresholds(
        base_contrib=base_contrib_exact,
        promo_price=promo_price,
        unit_cost=unit_cost,
        funding=f_terms,
        currency=currency,
        incremental_fixed_cost=incremental_fixed_cost,
        incremental_logistics_cost=incremental_logistics_cost,
        cannibalization_cost=cannibalization_cost,
        post_event_displacement_cost=post_event_displacement_cost,
        evidenced_halo_benefit=evidenced_halo_benefit,
    )

    c_dem = conservative_demand_units if conservative_demand_units is not None else expected_demand_units
    u_dem = upside_demand_units if upside_demand_units is not None else expected_demand_units
    c_ful = min(c_dem, available_stock_units)
    u_ful = min(u_dem, available_stock_units)

    c_net_exact = _net_contribution_exact(
        c_ful, promo_price=promo_price, unit_cost=unit_cost, funding=f_terms, currency=currency,
        incremental_fixed_cost=incremental_fixed_cost, incremental_logistics_cost=incremental_logistics_cost,
        cannibalization_cost=cannibalization_cost, post_event_displacement_cost=post_event_displacement_cost,
        evidenced_halo_benefit=evidenced_halo_benefit,
    )
    u_net_exact = _net_contribution_exact(
        u_ful, promo_price=promo_price, unit_cost=unit_cost, funding=f_terms, currency=currency,
        incremental_fixed_cost=incremental_fixed_cost, incremental_logistics_cost=incremental_logistics_cost,
        cannibalization_cost=cannibalization_cost, post_event_displacement_cost=post_event_displacement_cost,
        evidenced_halo_benefit=evidenced_halo_benefit,
    )

    return PromotionEconomics(
        regular_price=_q2(regular_price),
        promo_price=_q2(promo_price),
        unit_cost=_q2(unit_cost),
        currency=currency,
        baseline_fulfilled_units=baseline_fulfilled_units,
        expected_demand_units=expected_demand_units,
        available_stock_units=available_stock_units,
        fulfilled_units=fulfilled,
        unmet_demand_units=unmet,
        baseline_revenue=_q2(base_rev_exact),
        baseline_contribution=_q2(base_contrib_exact),
        promo_revenue=_q2(promo_rev_exact),
        variable_cogs=_q2(var_cogs_exact),
        gross_contribution_before_adjustments=_q2(gross_contrib_exact),
        verified_funding_applied=_q2(funding_exact),
        incremental_fixed_cost=_q2(incremental_fixed_cost),
        markdown_cost=_q2(markdown_exact),
        budget_exposure=_q2(budget_exposure_exact),
        incremental_logistics_cost=_q2(incremental_logistics_cost),
        cannibalization_cost=_q2(cannibalization_cost),
        post_event_displacement_cost=_q2(post_event_displacement_cost),
        evidenced_halo_benefit=_q2(evidenced_halo_benefit),
        net_contribution=_q2(net_exact),
        delta_vs_baseline=_q2(delta_exact),
        conservative_delta=_q2(c_net_exact - base_contrib_exact),
        upside_delta=_q2(u_net_exact - base_contrib_exact),
        unit_contribution_at_promo=_q2(unit_contrib_exact),
        break_even_units=be_units,
        first_strictly_profitable_units=first_prof,
    )


def evaluate_candidate_eligibility(
    *,
    candidate_id: str,
    sku: str,
    category: str,
    store_scope: str,
    window: HalfOpenWindow,
    regular_price: Decimal,
    promo_price: Decimal,
    unit_cost: Decimal,
    baseline_fulfilled_units: int,
    expected_demand_units: int,
    available_stock_units: int,
    incremental_fixed_cost: Decimal = Decimal("0.00"),
    incremental_logistics_cost: Decimal = Decimal("0.00"),
    cannibalization_cost: Decimal = Decimal("0.00"),
    post_event_displacement_cost: Decimal = Decimal("0.00"),
    evidenced_halo_benefit: Decimal = Decimal("0.00"),
    funding: FundingTerms | None = None,
    currency: str = "GBP",
    mechanic: PromotionMechanic = PromotionMechanic.TPR,
    discount_basis: DiscountBasis = DiscountBasis.PERCENT_OFF_REGULAR,
    price_match_active: bool = False,
    policy: dict[str, Any] | None = None,
    conservative_demand_units: int | None = None,
    upside_demand_units: int | None = None,
) -> PromotionCandidate:
    """Validate and evaluate one candidate against all hard policy constraints and margin/stock/hurdle rules."""
    if not candidate_id.strip() or not sku.strip() or not category.strip() or not store_scope.strip():
        raise ValueError("BLANK_IDENTIFIER: candidate_id, sku, category, store_scope must be non-blank")
    if mechanic == PromotionMechanic.TPR and promo_price >= regular_price:
        raise ValueError(f"NOT_A_PRICE_REDUCTION: TPR requires promo_price ({promo_price}) < regular_price ({regular_price})")

    pol, _ = (policy, "") if policy is not None else load_promotion_policy()
    assm = pol["assumptions"]
    allowed_endings = tuple(str(x) for x in assm["PR-08_allowed_price_endings"]["value"])
    if not _ending_allowed(promo_price, allowed_endings):
        raise ValueError(f"DISALLOWED_PRICE_ENDING: promo_price {promo_price} not in allowed endings {allowed_endings}")

    min_margin_pct = Decimal(str(assm["PR-01_min_margin_pct"]["value"]))
    max_disc_pct = Decimal(str(assm["PR-02_max_discount_pct"]["value"]))
    min_cons_delta = Decimal(str(assm["PR-03_min_conservative_delta_gbp"]["value"]))
    allow_stack = bool(assm["PR-05_allow_stacking_with_price_match"]["value"])
    esc_budget = Decimal(str(assm["PR-07_director_escalation_budget_gbp"]["value"]))

    econ = evaluate_promotion_economics(
        regular_price=regular_price,
        promo_price=promo_price,
        unit_cost=unit_cost,
        baseline_fulfilled_units=baseline_fulfilled_units,
        expected_demand_units=expected_demand_units,
        available_stock_units=available_stock_units,
        incremental_fixed_cost=incremental_fixed_cost,
        incremental_logistics_cost=incremental_logistics_cost,
        cannibalization_cost=cannibalization_cost,
        post_event_displacement_cost=post_event_displacement_cost,
        evidenced_halo_benefit=evidenced_halo_benefit,
        funding=funding,
        currency=currency,
        conservative_demand_units=conservative_demand_units,
        upside_demand_units=upside_demand_units,
    )
    # Compare UNROUNDED discount_pct before display quantization
    disc_pct_exact = (regular_price - promo_price) / regular_price * _HUNDRED
    disc_pct_display = disc_pct_exact.quantize(_MONEY4, rounding=ROUND_HALF_UP)
    margin_pct_exact = ((promo_price - unit_cost) / promo_price * _HUNDRED) if promo_price > Decimal("0") else Decimal("-100")

    vetoes: list[str] = []
    if disc_pct_exact > max_disc_pct:
        vetoes.append("DISCOUNT_EXCEEDS_POLICY_MAX")
    if margin_pct_exact < min_margin_pct:
        vetoes.append("MARGIN_BELOW_POLICY_FLOOR")
    if price_match_active and not allow_stack:
        vetoes.append("STACKING_WITH_PRICE_MATCH_FORBIDDEN")
    if econ.unmet_demand_units > 0 and econ.delta_vs_baseline <= Decimal("0"):
        vetoes.append("STOCK_CONSTRAINED_NON_PROFITABLE")
    if econ.conservative_delta <= min_cons_delta:
        vetoes.append("CONSERVATIVE_DELTA_NOT_STRICTLY_ABOVE_HURDLE")

    eligible = len(vetoes) == 0
    requires_esc = eligible and (econ.budget_exposure > esc_budget or econ.delta_vs_baseline > esc_budget)
    return PromotionCandidate(
        candidate_id=candidate_id,
        sku=sku,
        category=category,
        store_scope=store_scope,
        window=window,
        mechanic=mechanic,
        discount_basis=discount_basis,
        discount_pct=disc_pct_display,
        funding=funding or FundingTerms(currency=currency),
        economics=econ,
        eligible=eligible,
        veto_reasons=tuple(vetoes),
        requires_escalation=requires_esc,
    )


def _snap_to_allowed_ending(raw_price: Decimal, allowed_endings: tuple[str, ...]) -> Decimal:
    """Snap a computed price downward to the closest allowed ending <= raw_price (preserving margin check downstream)."""
    floored_int = raw_price.to_integral_value(rounding=ROUND_FLOOR)
    best: Decimal | None = None
    for end_str in allowed_endings:
        end_d = Decimal(end_str)
        cand = floored_int + end_d
        if cand > raw_price:
            cand -= Decimal("1")
        if cand > Decimal("0") and (best is None or cand > best):
            best = cand
    return _q2(best if best is not None else raw_price)


def generate_promotion_grid(
    *,
    sku: str,
    category: str,
    store_scope: str,
    start_dates: tuple[date, ...],
    regular_price: Decimal,
    unit_cost: Decimal,
    baseline_fulfilled_units: int,
    expected_demand_by_discount: dict[Decimal, int] | None = None,
    available_stock_units: int,
    incremental_fixed_cost: Decimal = Decimal("0.00"),
    cannibalization_cost: Decimal = Decimal("0.00"),
    funding: FundingTerms | None = None,
    currency: str = "GBP",
    price_match_active: bool = False,
    policy: dict[str, Any] | None = None,
    campaign_prefix: str = "GRID",
    expected_demand_by_duration_discount: dict[tuple[int, Decimal], int] | None = None,
    demand_duration_days: int | None = None,
) -> list[PromotionCandidate]:
    """Enumerate bounded (start_date, duration, discount_pct) grid snapped to PR-08 approved endings.

    R04: Never reuse a single-duration demand estimate across different campaign durations.
    When `expected_demand_by_duration_discount` is supplied, look up strictly by `(duration_days, discount_pct)`.
    When only unscoped `expected_demand_by_discount` is supplied, bind it strictly to `demand_duration_days`
    (defaulting to the shortest policy duration, e.g. 7 days) so longer windows are never silently fabricated.
    """
    pol, _ = (policy, "") if policy is not None else load_promotion_policy()
    assm = pol["assumptions"]
    allowed_endings = tuple(str(x) for x in assm["PR-08_allowed_price_endings"]["value"])
    discounts = [Decimal(str(d)) for d in assm["PR-11_discount_grid_pct"]["value"]]
    durations = [int(d) for d in assm["PR-12_duration_grid_days"]["value"]]
    max_disc = Decimal(str(assm["PR-02_max_discount_pct"]["value"]))

    norm_dur_demand: dict[tuple[int, Decimal], int] = {}
    if expected_demand_by_duration_discount is not None:
        for (raw_dur, raw_k), raw_v in expected_demand_by_duration_discount.items():
            if isinstance(raw_dur, bool) or not isinstance(raw_dur, int) or raw_dur <= 0:
                raise ValueError(f"INVALID_GRID_DURATION: {raw_dur!r}")
            dk = Decimal(str(raw_k)).normalize()
            if not dk.is_finite() or dk <= Decimal("0"):
                raise ValueError(f"INVALID_GRID_DISCOUNT: {raw_k!r}")
            if isinstance(raw_v, bool) or not isinstance(raw_v, int) or raw_v < 0:
                raise ValueError(f"INVALID_GRID_DEMAND: duration={raw_dur}, discount={raw_k!r}, demand={raw_v!r}")
            key = (raw_dur, dk)
            if key in norm_dur_demand and norm_dur_demand[key] != raw_v:
                raise ValueError(f"CONFLICTING_DUPLICATE_DISCOUNT_KEY: {key!r}")
            norm_dur_demand[key] = raw_v
    else:
        bound_dur = demand_duration_days if demand_duration_days is not None else min(durations)
        for raw_k, raw_v in (expected_demand_by_discount or {}).items():
            dk = Decimal(str(raw_k)).normalize()
            if not dk.is_finite() or dk <= Decimal("0"):
                raise ValueError(f"INVALID_GRID_DISCOUNT: {raw_k!r}")
            if isinstance(raw_v, bool) or not isinstance(raw_v, int) or raw_v < 0:
                raise ValueError(f"INVALID_GRID_DEMAND: discount={raw_k!r}, demand={raw_v!r}")
            key = (bound_dur, dk)
            if key in norm_dur_demand and norm_dur_demand[key] != raw_v:
                raise ValueError(f"CONFLICTING_DUPLICATE_DISCOUNT_KEY: {raw_k!r}")
            norm_dur_demand[key] = raw_v

    out: list[PromotionCandidate] = []
    seen_ids: set[str] = set()
    for sd in start_dates:
        for dur in durations:
            win = HalfOpenWindow(start_date=sd, end_date=sd + timedelta(days=dur))
            for disc in discounts:
                if disc > max_disc or disc <= Decimal("0"):
                    continue
                dk = disc.normalize()
                if (dur, dk) not in norm_dur_demand:
                    continue
                raw_p = regular_price * (Decimal("1") - disc / _HUNDRED)
                snapped = _snap_to_allowed_ending(raw_p, allowed_endings)
                if snapped >= regular_price or snapped <= Decimal("0"):
                    continue
                cid = f"{campaign_prefix}-{sku}-{sd.isoformat()}-d{dur}-p{snapped}"
                if cid in seen_ids:
                    continue
                seen_ids.add(cid)
                exp_dem = norm_dur_demand[(dur, dk)]
                out.append(evaluate_candidate_eligibility(
                    candidate_id=cid,
                    sku=sku,
                    category=category,
                    store_scope=store_scope,
                    window=win,
                    regular_price=regular_price,
                    promo_price=snapped,
                    unit_cost=unit_cost,
                    baseline_fulfilled_units=baseline_fulfilled_units,
                    expected_demand_units=exp_dem,
                    available_stock_units=available_stock_units,
                    incremental_fixed_cost=incremental_fixed_cost,
                    cannibalization_cost=cannibalization_cost,
                    funding=funding,
                    currency=currency,
                    price_match_active=price_match_active,
                    policy=pol,
                ))
    return out


def decide_action(selected: PromotionCandidate | None, candidates: list[PromotionCandidate]) -> tuple[PromotionAction, tuple[str, ...]]:
    if selected is not None and selected.eligible:
        if selected.requires_escalation:
            return PromotionAction.ESCALATE_REVIEW, ("PROMOTION_ELIGIBLE_REQUIRES_DIRECTOR_ESCALATION",)
        return PromotionAction.PROPOSE_PROMOTION, ("PROMOTION_CONSERVATIVE_DELTA_POSITIVE",)
    all_vetoes = {v for c in candidates for v in c.veto_reasons}
    if "STOCK_CONSTRAINED_NON_PROFITABLE" in all_vetoes:
        return PromotionAction.VETO_STOCK, tuple(sorted(all_vetoes))
    if "MARGIN_BELOW_POLICY_FLOOR" in all_vetoes:
        return PromotionAction.VETO_MARGIN, tuple(sorted(all_vetoes))
    if "STACKING_WITH_PRICE_MATCH_FORBIDDEN" in all_vetoes or "DISCOUNT_EXCEEDS_POLICY_MAX" in all_vetoes:
        return PromotionAction.VETO_POLICY, tuple(sorted(all_vetoes))
    return PromotionAction.RETAIN_BASELINE, tuple(sorted(all_vetoes)) if all_vetoes else ("NO_ELIGIBLE_CANDIDATE",)


def _windows_conflict(a: HalfOpenWindow, b: HalfOpenWindow, cooldown_days: int) -> bool:
    if a.end_date <= b.start_date:
        return (b.start_date - a.end_date).days < cooldown_days
    if b.end_date <= a.start_date:
        return (a.start_date - b.end_date).days < cooldown_days
    return True


def solve_promotion_portfolio(
    candidates: list[PromotionCandidate],
    *,
    budget_limit: Decimal,
    cooldown_days: int = 14,
    max_exact: int = 12,
) -> PromotionPlanResult:
    """Select an optimal non-conflicting eligible subset under shared budget (fixed + markdown!).

    Raises ValueError on duplicate candidate_ids.
    Enforces store-scope overlap (ALL conflicts with every individual store).
    """
    seen_ids: set[str] = set()
    for c in candidates:
        if c.candidate_id in seen_ids:
            raise ValueError(f"DUPLICATE_CANDIDATE_ID: {c.candidate_id}")
        seen_ids.add(c.candidate_id)

    elig = sorted([c for c in candidates if c.eligible], key=lambda c: c.candidate_id)
    tie_rule = "max(total_delta), max(total_conservative_delta), min(budget_used), min(candidate_ids)"
    if not elig:
        return PromotionPlanResult(
            solver_used="EXACT_ENUMERATION",
            is_optimal_proven=True,
            states_evaluated=1,
            budget_limit=_q2(budget_limit),
            budget_used=Decimal("0.00"),
            tie_break_rule=tie_rule,
            selected_candidate_ids=(),
            total_delta_vs_baseline=Decimal("0.00"),
            total_conservative_delta=Decimal("0.00"),
            fallback_triggered=False,
        )

    def _feasible(subset: tuple[PromotionCandidate, ...]) -> bool:
        cost = sum((c.economics.budget_exposure for c in subset), Decimal("0.00"))
        if cost > budget_limit:
            return False
        for i in range(len(subset)):
            for j in range(i + 1, len(subset)):
                ci, cj = subset[i], subset[j]
                if ci.sku == cj.sku and _scopes_overlap(ci.store_scope, cj.store_scope):
                    if _windows_conflict(ci.window, cj.window, cooldown_days):
                        return False
        return True

    def _score(subset: tuple[PromotionCandidate, ...]) -> tuple[Decimal, Decimal, Decimal, tuple[str, ...]]:
        tot_d = sum((c.economics.delta_vs_baseline for c in subset), Decimal("0.00"))
        tot_c = sum((c.economics.conservative_delta for c in subset), Decimal("0.00"))
        b_used = sum((c.economics.budget_exposure for c in subset), Decimal("0.00"))
        return (tot_d, tot_c, -b_used, tuple(c.candidate_id for c in subset))

    if len(elig) <= max_exact:
        best: tuple[PromotionCandidate, ...] = ()
        best_key = _score(())
        states = 0
        n = len(elig)
        for mask in range(1 << n):
            states += 1
            sub = tuple(elig[i] for i in range(n) if mask & (1 << i))
            if not _feasible(sub):
                continue
            key = _score(sub)
            if (key[0], key[1], key[2]) > (best_key[0], best_key[1], best_key[2]) or (
                (key[0], key[1], key[2]) == (best_key[0], best_key[1], best_key[2]) and key[3] < best_key[3]
            ):
                best = sub
                best_key = key
        used = sum((c.economics.budget_exposure for c in best), Decimal("0.00"))
        return PromotionPlanResult(
            solver_used="EXACT_ENUMERATION",
            is_optimal_proven=True,
            states_evaluated=states,
            budget_limit=_q2(budget_limit),
            budget_used=_q2(used),
            tie_break_rule=tie_rule,
            selected_candidate_ids=tuple(c.candidate_id for c in best),
            total_delta_vs_baseline=_q2(best_key[0]),
            total_conservative_delta=_q2(best_key[1]),
            fallback_triggered=False,
        )

    ordered = sorted(elig, key=lambda c: (-c.economics.delta_vs_baseline, -c.economics.conservative_delta, c.economics.budget_exposure, c.candidate_id))
    chosen: list[PromotionCandidate] = []
    for cand in ordered:
        trial = tuple(chosen + [cand])
        if _feasible(trial):
            chosen.append(cand)
    chosen_t = tuple(sorted(chosen, key=lambda c: c.candidate_id))
    used = sum((c.economics.budget_exposure for c in chosen_t), Decimal("0.00"))
    key = _score(chosen_t)
    return PromotionPlanResult(
        solver_used="DETERMINISTIC_GREEDY_FALLBACK",
        is_optimal_proven=False,
        states_evaluated=len(ordered),
        budget_limit=_q2(budget_limit),
        budget_used=_q2(used),
        tie_break_rule=tie_rule,
        selected_candidate_ids=tuple(c.candidate_id for c in chosen_t),
        total_delta_vs_baseline=_q2(key[0]),
        total_conservative_delta=_q2(key[1]),
        fallback_triggered=True,
    )
