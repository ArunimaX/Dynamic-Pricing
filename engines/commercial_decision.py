"""Pure Commercial Decision Agent scenario, financial & policy engine (Phase 2E, TCS FR-4.06).

Financial formulas (exact Decimal, zero double-counting of acquisition cost or sales):
- R_s = price_s * fulfilled_s
- C_s = (price_s - unit_cost) * fulfilled_s
- Delta_C = C_s - C_hold
- Delta_Net = Delta_C + halo_margin - transfer_cost - handling_cost - holding_cost - donor_opp_cost
"""
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json

from contracts.commercial_decisions import (
    CommercialActionType,
    CommercialAlternative,
)
from contracts.forecasting import FinancialStatus

COMMERCIAL_ENGINE_VERSION = "comm-engine@1.0.0"


def _q2(v: Decimal) -> Decimal:
    return v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def compute_comm_fp(payload: dict[str, object]) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def evaluate_commercial_alternative(
    *,
    action_type: CommercialActionType,
    price: Decimal,
    unit_cost: Decimal,
    expected_demand_units: int,
    available_inventory_units: int,
    hold_product_contribution: Decimal,
    incremental_halo_margin: Decimal = Decimal("0.00"),
    verified_funding: Decimal = Decimal("0.00"),
    transfer_cost_low: Decimal | None = Decimal("0.00"),
    transfer_cost_high: Decimal | None = Decimal("0.00"),
    incremental_handling_cost: Decimal = Decimal("0.00"),
    incremental_holding_cost: Decimal = Decimal("0.00"),
    donor_opportunity_cost: Decimal = Decimal("0.00"),
    min_gross_margin_pct: Decimal = Decimal("10.0"),
    min_incremental_benefit_gbp: Decimal = Decimal("0.00"),
    requires_transfer_cost: bool = False,
) -> CommercialAlternative:
    """Evaluate one commercial alternative against the common HOLD baseline."""
    for name, val in (
        ("price", price),
        ("unit_cost", unit_cost),
        ("incremental_halo_margin", incremental_halo_margin),
        ("verified_funding", verified_funding),
        ("transfer_cost_low", transfer_cost_low),
        ("transfer_cost_high", transfer_cost_high),
        ("incremental_handling_cost", incremental_handling_cost),
        ("incremental_holding_cost", incremental_holding_cost),
        ("donor_opportunity_cost", donor_opportunity_cost),
    ):
        if val is not None and not val.is_finite():
            raise ValueError(f"NON_FINITE_VALUE: {name}={val!r}")
    if price <= 0:
        raise ValueError(f"INVALID_PRICE: price must be > 0, got {price!r}")
    if unit_cost < 0:
        raise ValueError(f"INVALID_UNIT_COST: unit_cost must be >= 0, got {unit_cost!r}")
    if verified_funding < 0:
        raise ValueError(f"INVALID_VERIFIED_FUNDING: verified_funding must be >= 0, got {verified_funding!r}")
    if expected_demand_units < 0 or available_inventory_units < 0:
        raise ValueError("INVALID_UNITS: demand and available inventory must be >= 0")
    if transfer_cost_low is not None and transfer_cost_low < 0:
        raise ValueError(f"INVALID_COST_INTERVAL: transfer_cost_low must be >= 0, got {transfer_cost_low!r}")
    if transfer_cost_high is not None and transfer_cost_high < 0:
        raise ValueError(f"INVALID_COST_INTERVAL: transfer_cost_high must be >= 0, got {transfer_cost_high!r}")
    if (
        transfer_cost_low is not None
        and transfer_cost_high is not None
        and transfer_cost_low > transfer_cost_high
    ):
        raise ValueError(
            f"INVALID_COST_INTERVAL: transfer_cost_low ({transfer_cost_low}) > transfer_cost_high ({transfer_cost_high})"
        )
    fulfilled = min(expected_demand_units, available_inventory_units)
    lost = max(0, expected_demand_units - fulfilled)
    rev = _q2(price * fulfilled)
    contrib = _q2((price - unit_cost) * fulfilled)
    delta_c = _q2(contrib - hold_product_contribution)
    stock_feasible = lost == 0
    margin_pct = ((price - unit_cost) / price * Decimal("100")) if price > 0 else Decimal("0")

    codes: list[str] = []
    admissible = True
    if margin_pct < min_gross_margin_pct:
        admissible = False
        codes.append("BELOW_MARGIN_FLOOR")
    if not stock_feasible:
        codes.append("INVENTORY_SHORTAGE")

    if requires_transfer_cost and (transfer_cost_low is None or transfer_cost_high is None):
        return CommercialAlternative(
            action_type=action_type, price=price, unit_cost=unit_cost,
            expected_demand_units=expected_demand_units,
            available_inventory_units=available_inventory_units,
            expected_fulfilled_units=fulfilled, expected_lost_units=lost,
            expected_revenue=rev, expected_product_contribution=contrib,
            incremental_contribution_vs_hold=delta_c,
            incremental_halo_margin=_q2(incremental_halo_margin),
            transfer_cost_low=None, transfer_cost_high=None,
            incremental_handling_cost=_q2(incremental_handling_cost),
            incremental_holding_cost=_q2(incremental_holding_cost),
            donor_opportunity_cost=_q2(donor_opportunity_cost),
            net_incremental_impact_low=None, net_incremental_impact_high=None,
            stock_feasible=stock_feasible, admissible=admissible,
            financial_status=FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE,
            reason_codes=tuple(codes + ["MISSING_TRANSFER_COST"]),
        )

    c_lo = transfer_cost_low if transfer_cost_low is not None else Decimal("0.00")
    c_hi = transfer_cost_high if transfer_cost_high is not None else Decimal("0.00")
    extra_costs = incremental_handling_cost + incremental_holding_cost + donor_opportunity_cost
    # High transfer cost -> low net impact; low transfer cost -> high net impact
    net_low = _q2(delta_c + incremental_halo_margin + verified_funding - c_hi - extra_costs)
    net_high = _q2(delta_c + incremental_halo_margin + verified_funding - c_lo - extra_costs)

    # Phase 3-R3 (R3-01): require STRICTLY positive incremental benefit above materiality floor
    # for FINANCIALLY_BENEFICIAL. Zero-gain / neutral / no-op interventions never beat HOLD.
    if net_high < Decimal("0"):
        fin_status = FinancialStatus.FINANCIALLY_UNFAVORABLE
        codes.append("NEGATIVE_NET_CONTRIBUTION")
    elif action_type != CommercialActionType.HOLD_CURRENT_PRICE and net_low == Decimal("0") and net_high == Decimal("0"):
        fin_status = FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE
        codes.append("NEUTRAL_OR_NOOP_INTERVENTION")
    elif net_low > min_incremental_benefit_gbp:
        fin_status = FinancialStatus.FINANCIALLY_BENEFICIAL
    elif action_type == CommercialActionType.HOLD_CURRENT_PRICE and net_low >= Decimal("0"):
        fin_status = FinancialStatus.FINANCIALLY_BENEFICIAL
    else:
        fin_status = FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE
        codes.append("COST_INTERVAL_CROSSES_BREAKEVEN")

    return CommercialAlternative(
        action_type=action_type, price=price, unit_cost=unit_cost,
        expected_demand_units=expected_demand_units,
        available_inventory_units=available_inventory_units,
        expected_fulfilled_units=fulfilled, expected_lost_units=lost,
        expected_revenue=rev, expected_product_contribution=contrib,
        incremental_contribution_vs_hold=delta_c,
        incremental_halo_margin=_q2(incremental_halo_margin),
        transfer_cost_low=_q2(c_lo), transfer_cost_high=_q2(c_hi),
        incremental_handling_cost=_q2(incremental_handling_cost),
        incremental_holding_cost=_q2(incremental_holding_cost),
        donor_opportunity_cost=_q2(donor_opportunity_cost),
        net_incremental_impact_low=net_low, net_incremental_impact_high=net_high,
        stock_feasible=stock_feasible, admissible=admissible,
        financial_status=fin_status,
        reason_codes=tuple(codes),
    )


def compute_network_fulfillment(
    *,
    location_stock: dict[str, int],
    location_demand: dict[str, int],
    transfers: list[tuple[str, str, int, bool]] | None = None,
) -> dict[str, object]:
    """Location-level inventory conservation model for network fulfillment (Phase 3-0D).

    Each transfer tuple is `(source_loc, dest_loc, qty, arrives_in_time)`.
    Physical inventory before sales is strictly conserved: transfers deduct from donor
    and credit recipient ONLY when `arrives_in_time=True` (otherwise stock is in transit).
    """
    # One simultaneous plan. A receipt cannot fund another outbound leg
    # without explicit sequencing and a second availability check.
    outgoing: dict[str, int] = {}
    for src, dst, qty, in_time in transfers or ():
        if type(qty) is not int or qty <= 0 or type(in_time) is not bool:
            raise ValueError("INVALID_TRANSFER_LINE: positive integer units and boolean arrival required")
        outgoing[src] = outgoing.get(src, 0) + qty
    for src, needed in outgoing.items():
        if needed > location_stock.get(src, 0):
            raise ValueError(f"transfer {needed} from {src} exceeds available donor stock {location_stock.get(src, 0)}")
    stock = {}
    for k, v in location_stock.items():
        if type(v) is not int:
            raise ValueError("NON_INTEGER_STOCK")
        iv = int(v)
        if iv < 0:
            raise ValueError(f"negative stock {iv} at location {k}")
        stock[k] = iv
    for k, v in location_demand.items():
        if type(v) is not int:
            raise ValueError("NON_INTEGER_DEMAND")
        if int(v) < 0:
            raise ValueError(f"negative demand {v} at location {k}")
    total_before = sum(stock.values())
    in_transit = 0
    executed_transfers: list[dict[str, object]] = []

    for src, dst, qty, in_time in (transfers or []):
        q = int(qty)
        if q < 0:
            raise ValueError(f"transfer quantity must be >= 0, got {q}")
        if src == dst:
            raise ValueError(f"self-transfer not allowed for location {src}")
        avail = stock.get(src, 0)
        if q > avail:
            raise ValueError(f"transfer {q} from {src} exceeds available donor stock {avail}")
        stock[src] = avail - q
        if in_time:
            stock[dst] = stock.get(dst, 0) + q
        else:
            in_transit += q
        executed_transfers.append({
            "source": src, "destination": dst, "qty": q, "arrives_in_time": bool(in_time),
        })

    total_after_transfers = sum(stock.values()) + in_transit
    assert total_after_transfers == total_before

    all_locs = sorted(set(stock) | set(location_demand))
    fulfilled_by_loc = {loc: min(max(0, stock.get(loc, 0)), max(0, int(location_demand.get(loc, 0)))) for loc in all_locs}
    lost_by_loc = {loc: max(0, int(location_demand.get(loc, 0)) - fulfilled_by_loc[loc]) for loc in all_locs}
    return {
        "total_physical_before_sales": total_before,
        "in_transit_qty": in_transit,
        "post_transfer_stock": stock,
        "fulfilled_by_location": fulfilled_by_loc,
        "lost_by_location": lost_by_loc,
        "total_fulfilled": sum(fulfilled_by_loc.values()),
        "total_lost": sum(lost_by_loc.values()),
        "transfers": executed_transfers,
    }


def select_commercial_action(
    alternatives: list[CommercialAlternative],
    *,
    high_value_escalation_gbp: Decimal = Decimal("25.00"),
) -> tuple[CommercialAlternative, bool, tuple[str, ...]]:
    """Select the best admissible commercial alternative (HOLD remains comparable baseline).

    Phase 2E-F (F01/F02):
    - A financially unfavorable or financially uncertain intervention NEVER wins over HOLD
      merely because HOLD has a stock shortage.
    - Returns `(selected_alternative, escalation_required, reason_codes)`.
    """
    if not alternatives:
        raise ValueError("alternatives must not be empty")
    hold = next(
        (a for a in alternatives if a.action_type == CommercialActionType.HOLD_CURRENT_PRICE),
        None,
    )
    beneficial_interventions = [
        a for a in alternatives
        if a.action_type != CommercialActionType.HOLD_CURRENT_PRICE
        and a.admissible
        and a.stock_feasible
        and a.financial_status == FinancialStatus.FINANCIALLY_BENEFICIAL
    ]
    uncertain_or_unfav = [
        a for a in alternatives
        if a.action_type != CommercialActionType.HOLD_CURRENT_PRICE
        and a.admissible
        and a.stock_feasible
        and a.financial_status in (
            FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE,
            FinancialStatus.FINANCIALLY_UNFAVORABLE,
        )
    ]

    if not beneficial_interventions:
        if hold is not None:
            codes = list(hold.reason_codes)
            if uncertain_or_unfav:
                # Phase 3-R4 (Gate 2.4): neutral/no-op interventions cleanly prefer HOLD without
                # spurious escalation unless an independent policy or uncertainty reason exists.
                has_noop = any("NEUTRAL_OR_NOOP_INTERVENTION" in a.reason_codes for a in uncertain_or_unfav)
                has_real_uncertain = any(
                    a.financial_status == FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE
                    and "NEUTRAL_OR_NOOP_INTERVENTION" not in a.reason_codes
                    for a in uncertain_or_unfav
                )
                has_unfav = any(a.financial_status == FinancialStatus.FINANCIALLY_UNFAVORABLE for a in uncertain_or_unfav)
                if has_noop and not has_real_uncertain and not has_unfav:
                    codes.append("NEUTRAL_INTERVENTION_HOLD_PREFERRED")
                    return hold, False, tuple(codes)
                if has_real_uncertain:
                    codes.append("INTERVENTION_INSUFFICIENT_FINANCIAL_EVIDENCE_REVIEW_REQUIRED")
                if has_unfav:
                    codes.append("INTERVENTION_FINANCIALLY_UNFAVORABLE_REVIEW_REQUIRED")
                return hold, True, tuple(codes)
            codes.append("NO_FULLY_FEASIBLE_ADMISSIBLE_ACTION_ESCALATED")
            return hold, True, tuple(codes)
        return alternatives[0], True, ("NO_FULLY_FEASIBLE_ADMISSIBLE_ACTION_ESCALATED",)

    chosen = sorted(
        beneficial_interventions,
        key=lambda a: (
            a.net_incremental_impact_low if a.net_incremental_impact_low is not None else Decimal("-999999"),
            a.action_type.value,
        ),
        reverse=True,
    )[0]
    esc = (
        chosen.net_incremental_impact_high is not None
        and abs(chosen.net_incremental_impact_high) >= high_value_escalation_gbp
    )
    codes = list(chosen.reason_codes)
    if esc:
        codes.append("HIGH_VALUE_ESCALATION_REQUIRED")
    return chosen, esc, tuple(codes)
