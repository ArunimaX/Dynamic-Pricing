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
    transfer_cost_low: Decimal | None = Decimal("0.00"),
    transfer_cost_high: Decimal | None = Decimal("0.00"),
    incremental_handling_cost: Decimal = Decimal("0.00"),
    incremental_holding_cost: Decimal = Decimal("0.00"),
    donor_opportunity_cost: Decimal = Decimal("0.00"),
    min_gross_margin_pct: Decimal = Decimal("10.0"),
    requires_transfer_cost: bool = False,
) -> CommercialAlternative:
    """Evaluate one commercial alternative against the common HOLD baseline."""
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
    net_low = _q2(delta_c + incremental_halo_margin - c_hi - extra_costs)
    net_high = _q2(delta_c + incremental_halo_margin - c_lo - extra_costs)

    if net_high < Decimal("0"):
        fin_status = FinancialStatus.FINANCIALLY_UNFAVORABLE
        codes.append("NEGATIVE_NET_CONTRIBUTION")
    elif net_low >= Decimal("0"):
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
                if any(a.financial_status == FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE for a in uncertain_or_unfav):
                    codes.append("INTERVENTION_INSUFFICIENT_FINANCIAL_EVIDENCE_REVIEW_REQUIRED")
                if any(a.financial_status == FinancialStatus.FINANCIALLY_UNFAVORABLE for a in uncertain_or_unfav):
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
