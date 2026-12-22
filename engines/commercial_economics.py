"""Pure deterministic commercial economics and transfer profitability engine (Phase 2A-BV).

Zero database, LLM, network, or mockworld imports. All monetary calculations use exact
`Decimal` arithmetic with explicit rounding and horizon checks. Analysis-only: never
executes price changes or stock transfers.
"""
import math
import re
from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal
import numpy as np

from contracts.commercial_economics import (
    BreakEvenClassification,
    EstimateKind,
    OptionEconomicsResult,
    TransferEconomicsClassification,
    TransferEconomicsResult,
)

MONEY_Q = Decimal("0.01")
UNIT_Q = Decimal("0.0001")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


def _q_money(v: Decimal) -> Decimal:
    return v.quantize(MONEY_Q, rounding=ROUND_HALF_UP)


def _q_unit(v: Decimal) -> Decimal:
    return v.quantize(UNIT_Q, rounding=ROUND_HALF_UP)


def _require_finite(val: Decimal, name: str) -> Decimal:
    if not isinstance(val, Decimal) or not val.is_finite():
        raise ValueError(f"{name} must be a finite Decimal, got {val!r}")
    return val


def _require_non_negative_cost(val: Decimal | None, name: str) -> Decimal | None:
    if val is None:
        return None
    d = _require_finite(val, name)
    if d < 0:
        raise ValueError(f"{name} (ordinary cost) must be >= 0, got {d}")
    return d


def _require_int(val: int, name: str, *, min_value: int = 0) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name} must be an integer (not bool), got {val!r}")
    if val < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {val}")
    return val


def _require_currency(currency: str) -> str:
    if not isinstance(currency, str) or not _CURRENCY_RE.match(currency):
        raise ValueError(f"invalid ISO currency code: {currency!r}")
    return currency


def sku_gross_profit(selling_price: Decimal, unit_cost: Decimal, expected_units: Decimal) -> Decimal:
    """SKU_GM = (selling_price - unit_cost) * expected_units."""
    sp = _require_finite(selling_price, "selling_price")
    uc = _require_finite(unit_cost, "unit_cost")
    eu = _require_finite(expected_units, "expected_units")
    if sp <= 0:
        raise ValueError("selling_price must be > 0")
    if uc < 0:
        raise ValueError("unit_cost must be >= 0")
    if eu < 0:
        raise ValueError("expected_units must be >= 0")
    return _q_money((sp - uc) * eu)


def evaluate_option_economics(
    *,
    sku: str,
    option_name: str,
    current_price: Decimal,
    proposed_price: Decimal,
    unit_cost: Decimal | None,
    hold_expected_units: Decimal,
    proposed_expected_units: Decimal,
    assumed_halo_per_extra_unit: Decimal = Decimal("0.30"),
    additional_incremental_costs: Decimal = Decimal("0.00"),
    feasible: bool = True,
    currency: str = "GBP",
    horizon_days: int = 28,
    hold_currency: str | None = None,
    hold_horizon_days: int | None = None,
) -> OptionEconomicsResult:
    """Compute exact incremental SKU GP, basket halo, total contribution, and break-even halo."""
    _require_currency(currency)
    if hold_currency is not None and _require_currency(hold_currency) != currency:
        raise ValueError(f"currency mismatch: {currency} vs {hold_currency}")
    if hold_horizon_days is not None and hold_horizon_days != horizon_days:
        raise ValueError(f"horizon mismatch: {horizon_days}d vs {hold_horizon_days}d")

    cp = _require_finite(current_price, "current_price")
    pp = _require_finite(proposed_price, "proposed_price")
    hu = _require_finite(hold_expected_units, "hold_expected_units")
    pu = _require_finite(proposed_expected_units, "proposed_expected_units")
    halo = _require_finite(assumed_halo_per_extra_unit, "assumed_halo_per_extra_unit")
    add_cost = _require_finite(additional_incremental_costs, "additional_incremental_costs")
    if cp <= 0 or pp <= 0:
        raise ValueError("current_price and proposed_price must be > 0")
    if hu < 0 or pu < 0:
        raise ValueError("expected units must be >= 0")
    if halo < 0 or add_cost < 0:
        raise ValueError("halo and additional costs must be >= 0")

    inc_units = pu - hu

    if unit_cost is None:
        return OptionEconomicsResult(
            sku=sku, option_name=option_name, currency=currency, horizon_days=horizon_days,
            feasible=feasible, current_price=cp, proposed_price=pp, unit_cost=None,
            hold_expected_units=hu, proposed_expected_units=pu, incremental_units=inc_units,
            hold_sku_gm=None, proposed_sku_gm=None, delta_sku_gm=None,
            assumed_halo_per_extra_unit=halo, delta_halo_contribution=None,
            additional_incremental_costs=add_cost, delta_total_contribution=None,
            break_even_halo_per_unit=None,
            classification=BreakEvenClassification.INSUFFICIENT_EVIDENCE,
            estimate_kind=EstimateKind.POINT_ESTIMATE,
            note="unit_cost missing; cannot evaluate gross profit or break-even halo",
        )

    uc = _require_finite(unit_cost, "unit_cost")
    if uc < 0:
        raise ValueError("unit_cost must be >= 0")

    hold_gm = (cp - uc) * hu
    prop_gm = (pp - uc) * pu
    delta_gm = prop_gm - hold_gm
    delta_halo = inc_units * halo
    delta_total = delta_gm + delta_halo - add_cost
    gap_before_halo = add_cost - delta_gm

    if not feasible:
        cls = BreakEvenClassification.COMMERCIALLY_INFEASIBLE
        be_halo: Decimal | None = None
        note = "option violates hard policy constraints"
    elif gap_before_halo <= 0:
        cls = BreakEvenClassification.PROFITABLE_WITHOUT_HALO
        be_halo = Decimal("0.0000")
        note = "incremental SKU gross profit covers additional costs without basket halo"
    elif inc_units <= 0:
        cls = BreakEvenClassification.NO_FINITE_BREAK_EVEN
        be_halo = None
        note = "incremental units <= 0; no finite positive halo can offset SKU margin loss"
    else:
        cls = BreakEvenClassification.HALO_DEPENDENT
        be_halo = _q_unit(gap_before_halo / inc_units)
        note = f"requires >= {currency} {be_halo}/extra unit basket halo to break even (point estimate)"

    return OptionEconomicsResult(
        sku=sku, option_name=option_name, currency=currency, horizon_days=horizon_days,
        feasible=feasible, current_price=cp, proposed_price=pp, unit_cost=uc,
        hold_expected_units=_q_unit(hu), proposed_expected_units=_q_unit(pu),
        incremental_units=_q_unit(inc_units),
        hold_sku_gm=_q_money(hold_gm), proposed_sku_gm=_q_money(prop_gm),
        delta_sku_gm=_q_money(delta_gm),
        assumed_halo_per_extra_unit=halo, delta_halo_contribution=_q_money(delta_halo),
        additional_incremental_costs=_q_money(add_cost),
        delta_total_contribution=_q_money(delta_total),
        break_even_halo_per_unit=be_halo,
        classification=cls,
        estimate_kind=EstimateKind.POINT_ESTIMATE,
        note=note,
    )


def constant_elasticity_units(q0: Decimal, p0: Decimal, p1: Decimal, elasticity: float) -> Decimal:
    """Reference constant-elasticity demand curve: Q1 = Q0 * (P1 / P0) ** epsilon."""
    _require_finite(q0, "q0")
    _require_finite(p0, "p0")
    _require_finite(p1, "p1")
    if q0 < 0 or p0 <= 0 or p1 <= 0:
        raise ValueError("q0 must be >= 0 and prices must be > 0")
    if not math.isfinite(elasticity):
        raise ValueError("elasticity must be finite")
    ratio = float(p1 / p0)
    return _q_unit(q0 * Decimal(str(ratio ** elasticity)))


def compounded_hold_erosion_units(q0: Decimal, weekly_erosion_pct: Decimal, weeks: Decimal) -> Decimal:
    """Diagnostic compounded erosion: Q_hold(t) = Q0 * (1 - e)^t."""
    _require_finite(q0, "q0")
    e_pct = _require_finite(weekly_erosion_pct, "weekly_erosion_pct")
    t = _require_finite(weeks, "weeks")
    if q0 < 0 or t < 0:
        raise ValueError("q0 and weeks must be >= 0")
    if e_pct < 0 or e_pct >= 100:
        raise ValueError("weekly_erosion_pct must be in [0, 100)")
    factor = float(Decimal("1") - e_pct / Decimal("100")) ** float(t)
    return _q_unit(q0 * Decimal(str(factor)))


def evaluate_transfer_economics(
    *,
    sku: str,
    recipient_shortage: int,
    case_pack_units: int,
    donor_spare: int,
    expected_recovered_units: int | None = None,
    unit_sales_contribution: Decimal | None = None,
    unit_transfer_cost: Decimal | None = None,
    handling_cost_total: Decimal | None = None,
    donor_opportunity_loss: Decimal | None = None,
    incremental_holding_cost: Decimal | None = None,
    lane_capacity_units: int | None = None,
    arrives_within_window: bool = True,
    currency: str = "GBP",
) -> TransferEconomicsResult:
    """Deterministic transfer feasibility + profitability check (never double-counts acquisition cost)."""
    _require_currency(currency)
    recipient_shortage = _require_int(recipient_shortage, "recipient_shortage", min_value=0)
    case_pack_units = _require_int(case_pack_units, "case_pack_units", min_value=1)
    donor_spare = _require_int(donor_spare, "donor_spare", min_value=0)
    if lane_capacity_units is not None:
        lane_capacity_units = _require_int(lane_capacity_units, "lane_capacity_units", min_value=1)

    if unit_sales_contribution is not None:
        # Legitimate negative unit contribution (e.g. loss leader) is allowed, but must be finite.
        unit_sales_contribution = _require_finite(unit_sales_contribution, "unit_sales_contribution")
    unit_transfer_cost = _require_non_negative_cost(unit_transfer_cost, "unit_transfer_cost")
    handling_cost_total = _require_non_negative_cost(handling_cost_total, "handling_cost_total")
    donor_opportunity_loss = _require_non_negative_cost(donor_opportunity_loss, "donor_opportunity_loss")
    incremental_holding_cost = _require_non_negative_cost(incremental_holding_cost, "incremental_holding_cost")

    min_transfer = (
        0 if recipient_shortage == 0
        else ((recipient_shortage + case_pack_units - 1) // case_pack_units) * case_pack_units
    )
    cap_ok = lane_capacity_units is None or min_transfer <= lane_capacity_units
    stock_feasible = arrives_within_window and cap_ok and donor_spare >= min_transfer

    if expected_recovered_units is None:
        recovered = min(recipient_shortage, min_transfer)
    else:
        recovered = _require_int(expected_recovered_units, "expected_recovered_units", min_value=0)
    recovered = min(recovered, recipient_shortage)
    excess = max(0, min_transfer - recovered)

    missing: list[str] = []
    if unit_sales_contribution is None:
        missing.append("unit_sales_contribution")
    if unit_transfer_cost is None:
        missing.append("unit_transfer_cost")
    if handling_cost_total is None:
        missing.append("handling_cost_total")
    if donor_opportunity_loss is None:
        missing.append("donor_opportunity_loss")
    if incremental_holding_cost is None:
        missing.append("incremental_holding_cost")

    tc_total = _q_money(Decimal(min_transfer) * _require_finite(unit_transfer_cost, "unit_transfer_cost")) if unit_transfer_cost is not None else None
    rec_contrib = _q_money(Decimal(recovered) * _require_finite(unit_sales_contribution, "unit_sales_contribution")) if unit_sales_contribution is not None else None

    be_unit: Decimal | None = None
    be_units: Decimal | None = None
    if tc_total is not None and recovered > 0:
        be_unit = _q_unit(tc_total / Decimal(recovered))
    if tc_total is not None and unit_sales_contribution is not None and unit_sales_contribution > 0:
        be_units = _q_unit(tc_total / unit_sales_contribution)

    net_contrib: Decimal | None = None
    if not missing:
        assert rec_contrib is not None and tc_total is not None
        assert handling_cost_total is not None and donor_opportunity_loss is not None and incremental_holding_cost is not None
        net_contrib = _q_money(
            rec_contrib - tc_total - handling_cost_total - donor_opportunity_loss - incremental_holding_cost
        )

    if not stock_feasible:
        cls = TransferEconomicsClassification.OPERATIONALLY_INFEASIBLE
        note = "transfer blocked by donor stock, lane capacity, or arrival window"
    elif missing:
        cls = TransferEconomicsClassification.INSUFFICIENT_FINANCIAL_EVIDENCE
        note = f"stock feasible; missing cost input(s): {missing} (transport-only break-even is NOT full profitability)"
    elif net_contrib is not None and net_contrib > 0:
        cls = TransferEconomicsClassification.FINANCIALLY_PROFITABLE
        note = "stock feasible and net incremental contribution > 0"
    else:
        cls = TransferEconomicsClassification.STOCK_FEASIBLE
        note = "stock feasible, but net incremental contribution <= 0"

    return TransferEconomicsResult(
        sku=sku,
        currency=currency,
        recipient_shortage=recipient_shortage,
        case_pack_units=case_pack_units,
        minimum_case_pack_transfer=min_transfer,
        donor_spare=donor_spare,
        lane_capacity_units=lane_capacity_units,
        arrives_within_window=arrives_within_window,
        stock_feasible=stock_feasible,
        expected_recovered_units=recovered,
        excess_transferred_units=excess,
        unit_sales_contribution=unit_sales_contribution,
        recovered_sales_contribution=rec_contrib,
        transfer_cost_total=tc_total,
        handling_cost_total=handling_cost_total,
        donor_opportunity_loss=donor_opportunity_loss,
        incremental_holding_cost=incremental_holding_cost,
        net_incremental_contribution=net_contrib,
        transport_only_break_even_unit_contribution=be_unit,
        transport_only_break_even_units=be_units,
        classification=cls,
        missing_cost_inputs=missing,
        note=note,
    )


def summarize_paired_deltas(
    proposed_draws: Sequence[float] | np.ndarray,
    hold_draws: Sequence[float] | np.ndarray,
    *,
    additional_incremental_costs: float = 0.0,
    break_even_eps: float = 1e-9,
) -> dict[str, object]:
    """Compute paired incremental contribution statistics (never difference of marginal medians).

    For each paired draw i:
        delta_i = proposed_draws[i] - hold_draws[i] - additional_incremental_costs

    Downside metrics:
    - expected_downside_contribution: E[min(delta_i, 0)] over all draws
    - conditional_mean_loss: E[delta_i | delta_i < -break_even_eps] (None if no loss draws)
    """
    prop = np.asarray(proposed_draws, dtype=float)
    hold = np.asarray(hold_draws, dtype=float)
    if prop.ndim != 1 or hold.ndim != 1 or prop.shape != hold.shape or prop.size == 0:
        raise ValueError("proposed_draws and hold_draws must be non-empty 1D arrays of equal length")
    if not np.all(np.isfinite(prop)) or not np.all(np.isfinite(hold)):
        raise ValueError("simulation draws must be finite")
    if not math.isfinite(additional_incremental_costs) or additional_incremental_costs < 0:
        raise ValueError("additional_incremental_costs must be finite and >= 0")

    delta = prop - hold - float(additional_incremental_costs)
    n = float(delta.size)
    pos_mask = delta > break_even_eps
    neg_mask = delta < -break_even_eps
    be_mask = ~(pos_mask | neg_mask)

    p10, p50, p90 = np.percentile(delta, [10, 50, 90])
    cond_mean_loss = float(delta[neg_mask].mean()) if np.any(neg_mask) else None
    exp_downside = float(np.minimum(delta, 0.0).mean())
    diff_of_medians = float(np.percentile(prop, 50) - np.percentile(hold, 50))

    return {
        "draws": int(delta.size),
        "quantile_convention": "numpy_linear_percentile",
        "mean_delta_gbp": f"{float(delta.mean()):.2f}",
        "p10_delta_gbp": f"{float(p10):.2f}",
        "p50_delta_gbp": f"{float(p50):.2f}",
        "p90_delta_gbp": f"{float(p90):.2f}",
        "diff_of_marginal_medians_gbp": f"{diff_of_medians:.2f}",
        "prob_positive": round(float(pos_mask.sum()) / n, 6),
        "prob_negative": round(float(neg_mask.sum()) / n, 6),
        "prob_break_even": round(float(be_mask.sum()) / n, 6),
        "conditional_mean_loss_gbp": f"{cond_mean_loss:.2f}" if cond_mean_loss is not None else None,
        "expected_downside_contribution_gbp": f"{exp_downside:.2f}",
        "estimate_kind": "MODEL_BASED_SIMULATION_ESTIMATE",
    }


def simulate_paired_option_delta(
    *,
    our_price: Decimal,
    our_pack: Decimal,
    proposed_price: Decimal,
    cost: Decimal,
    baseline_units_per_day: float,
    elasticity_mean: float,
    elasticity_sd: float,
    horizon_days: int = 28,
    draws: int = 1000,
    seed: int = 42,
    halo_margin_per_extra_unit: Decimal = Decimal("0"),
    hold_weekly_erosion_pct: Decimal = Decimal("0"),
    additional_incremental_costs: Decimal = Decimal("0"),
    has_undercut: bool = True,
) -> dict[str, object]:
    """Reproduce the competitive CRN elasticity draw sequence for paired HOLD vs option deltas."""
    _require_non_negative_cost(additional_incremental_costs, "additional_incremental_costs")
    op = _require_finite(our_price, "our_price")
    pp = _require_finite(proposed_price, "proposed_price")
    uc = _require_non_negative_cost(cost, "cost")
    assert uc is not None
    halo = _require_non_negative_cost(halo_margin_per_extra_unit, "halo_margin_per_extra_unit")
    assert halo is not None
    erosion = _require_finite(hold_weekly_erosion_pct, "hold_weekly_erosion_pct")
    if op <= 0 or pp <= 0:
        raise ValueError("our_price and proposed_price must be > 0")
    if our_pack <= 0 or not our_pack.is_finite():
        raise ValueError("our_pack must be positive finite")

    rng = np.random.default_rng(seed)
    elasticity = np.minimum(rng.normal(elasticity_mean, elasticity_sd, draws), -0.1)
    base_units = baseline_units_per_day * horizon_days
    if has_undercut and erosion > 0:
        hold_factor = float(np.power(1.0 - float(erosion) / 100.0, np.arange(horizon_days) / 7.0).sum())
        hold_units = np.full(draws, baseline_units_per_day * hold_factor)
    else:
        hold_units = np.full(draws, base_units)

    if pp == op:
        prop_units = hold_units
    else:
        prop_units = base_units * (float(pp) / float(op)) ** elasticity

    hold_total = hold_units * float(op - uc)
    prop_total = prop_units * float(pp - uc) + (prop_units - hold_units) * float(halo)
    summary = summarize_paired_deltas(
        prop_total,
        hold_total,
        additional_incremental_costs=float(additional_incremental_costs),
    )
    summary["seed"] = int(seed)
    summary["horizon_days"] = int(horizon_days)
    summary["currency"] = "GBP"
    return summary
