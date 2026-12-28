"""Pure safety stock & replenishment policy engine (Phase 2C-6).

All commercial parameters are provisional synthetic assumptions (`policy/replenishment.v1.json`).
All money uses exact `Decimal`. Missing financial inputs return
`INSUFFICIENT_FINANCIAL_EVIDENCE` (never fabricated £0 profitability!).
"""
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import math
from statistics import NormalDist

from contracts.forecasting import (
    FinancialStatus,
    ForecastStatus,
    ReplenishmentEstimate,
)

REPLENISHMENT_VERSION = "replenishment-engine@1.1.0"
_STD_NORMAL = NormalDist(0.0, 1.0)


def service_level_to_z(target_cycle_service_level: Decimal) -> float:
    """Exact inverse standard normal CDF for cycle service level in (0, 1).

    Equivalent Decimal representations (e.g. Decimal('0.90') and Decimal('0.9'))
    yield identical z-scores. Rejects unsupported values instead of silently defaulting.
    """
    if not target_cycle_service_level.is_finite():
        raise ValueError("target_cycle_service_level must be finite")
    p = float(target_cycle_service_level)
    if not (0.0 < p < 1.0):
        raise ValueError(f"target_cycle_service_level must be strictly in (0, 1), got {target_cycle_service_level}")
    return _STD_NORMAL.inv_cdf(p)


def _q2(v: Decimal) -> Decimal:
    return v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _q4(v: Decimal) -> Decimal:
    return v.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def _fp(payload: dict[str, object]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()


def analytical_safety_stock(
    *,
    daily_std: float,
    lead_time_days: float,
    z_score: float,
    daily_mean: float = 0.0,
    lead_time_std: float = 0.0,
) -> Decimal:
    """Analytical safety stock benchmark: `z * sqrt(E[L]*var_d + E[d]^2*var_L)`."""
    if daily_std < 0 or lead_time_days < 0 or z_score < 0 or lead_time_std < 0:
        raise ValueError("safety stock parameters must be non-negative")
    var_lt = lead_time_days * (daily_std ** 2) + (daily_mean ** 2) * (lead_time_std ** 2)
    return _q4(Decimal(str(z_score * math.sqrt(var_lt))))


def distribution_safety_stock(
    *,
    lead_time_quantile_alpha: Decimal,
    expected_lead_time_demand: Decimal,
) -> Decimal:
    """Distribution-based safety stock: `max(0, Q_alpha(D_LT) - E[D_LT])`."""
    return _q4(max(Decimal("0"), lead_time_quantile_alpha - expected_lead_time_demand))


def round_order_quantity(
    *,
    required_qty: int,
    case_pack_qty: int = 1,
    moq_qty: int = 0,
    max_order_qty: int | None = None,
) -> tuple[int, int, bool, tuple[str, ...]]:
    """Deterministic case-pack rounding with hard MOQ & max-order-quantity constraints.

    Example: required=35, case_pack=10 -> unconstrained=40; if max_order_qty=35 -> 30, shortage=5.
    Returns `(recommended_qty, remaining_shortage_qty, feasible, reason_codes)`.
    """
    if case_pack_qty < 1 or moq_qty < 0 or (max_order_qty is not None and max_order_qty < 0):
        raise ValueError("invalid order rounding constraints")
    if required_qty <= 0:
        return 0, 0, True, ()

    codes: list[str] = []
    # Ceiling to complete case pack
    qty = ((required_qty + case_pack_qty - 1) // case_pack_qty) * case_pack_qty
    if qty < moq_qty:
        # Round MOQ up to case pack boundary
        qty = ((moq_qty + case_pack_qty - 1) // case_pack_qty) * case_pack_qty
        codes.append("RAISED_TO_MOQ")

    if max_order_qty is not None and qty > max_order_qty:
        # Largest complete case pack <= max_order_qty
        capped = (max_order_qty // case_pack_qty) * case_pack_qty
        shortage = max(0, required_qty - capped)
        codes.append("CAPPED_BY_MAX_ORDER_QTY")
        feasible = capped >= moq_qty or capped == 0
        if not feasible:
            codes.append("INFEASIBLE_MOQ_EXCEEDS_MAX")
            return 0, required_qty, False, tuple(codes)
        return capped, shortage, True, tuple(codes)

    return qty, 0, True, tuple(codes)


def calculate_replenishment(
    *,
    world_version: str,
    scenario_id: str = "baseline",
    sku: str,
    location_id: str,
    origin_date: date,
    lead_time_days: int,
    review_period_days: int = 7,
    target_cycle_service_level: Decimal = Decimal("0.95"),
    expected_lead_time_demand: Decimal,
    inventory_position: int,
    order_up_to_level: Decimal | None = None,
    lead_time_quantile_alpha: Decimal | None = None,
    daily_std: float | None = None,
    case_pack_qty: int = 1,
    moq_qty: int = 0,
    max_order_qty: int | None = None,
    unit_cost: Decimal | None = None,
    unit_margin: Decimal | None = None,
    expected_shortage_avoided: Decimal | None = None,
    holding_cost_per_unit_period: Decimal | None = None,
    policy_version: str = "replenishment@1.0.0",
) -> ReplenishmentEstimate:
    """Compute transparent safety stock, ROP, order-up-to, constrained order qty & financials."""
    if lead_time_days < 1 or review_period_days < 0:
        raise ValueError("invalid lead_time_days or review_period_days")

    if lead_time_quantile_alpha is not None:
        ss = distribution_safety_stock(
            lead_time_quantile_alpha=lead_time_quantile_alpha,
            expected_lead_time_demand=expected_lead_time_demand,
        )
        ss_method = "DISTRIBUTION_QUANTILE"
    elif daily_std is not None:
        z = service_level_to_z(target_cycle_service_level)
        ss = analytical_safety_stock(daily_std=daily_std, lead_time_days=float(lead_time_days), z_score=z)
        ss_method = "ANALYTICAL_BENCHMARK"
    else:
        ss = Decimal("0")
        ss_method = "INSUFFICIENT_EVIDENCE"

    rop = _q4(expected_lead_time_demand + ss)
    eff_s = _q4(order_up_to_level) if order_up_to_level is not None else rop
    prelim_req = max(0, int(math.ceil(float(eff_s) - inventory_position)))
    rec_qty, shortage_qty, feasible, r_codes = round_order_quantity(
        required_qty=prelim_req,
        case_pack_qty=case_pack_qty,
        moq_qty=moq_qty,
        max_order_qty=max_order_qty,
    )

    codes = list(r_codes)
    if ss_method == "INSUFFICIENT_EVIDENCE":
        codes.append("NO_UNCERTAINTY_INPUT_FOR_SAFETY_STOCK")

    acq_cost: Decimal | None = None
    carry_cost: Decimal | None = None
    short_cost: Decimal | None = None
    lost_margin: Decimal | None = None
    net_impact: Decimal | None = None
    fin_status = FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE

    if unit_cost is not None:
        acq_cost = _q2(unit_cost * rec_qty)
    if holding_cost_per_unit_period is not None:
        carry_cost = _q2(holding_cost_per_unit_period * rec_qty)
    if unit_margin is not None and expected_shortage_avoided is not None:
        lost_margin = _q2(unit_margin * expected_shortage_avoided)
        short_cost = lost_margin
    if acq_cost is not None and carry_cost is not None and short_cost is not None:
        net_impact = _q2(short_cost - carry_cost)
        fin_status = (
            FinancialStatus.FINANCIALLY_BENEFICIAL
            if net_impact >= Decimal("0")
            else FinancialStatus.FINANCIALLY_UNFAVORABLE
        )

    ev_fp = _fp({
        "wv": world_version, "sc": scenario_id, "sku": sku, "loc": location_id,
        "origin": origin_date.isoformat(), "lt": lead_time_days, "r": review_period_days,
        "s": str(eff_s), "ip": inventory_position, "rec": rec_qty, "pack": case_pack_qty,
    })

    return ReplenishmentEstimate(
        world_version=world_version,
        scenario_id=scenario_id,
        sku=sku,
        location_id=location_id,
        origin_date=origin_date,
        lead_time_days=lead_time_days,
        review_period_days=review_period_days,
        target_cycle_service_level=target_cycle_service_level,
        expected_lead_time_demand=_q4(expected_lead_time_demand),
        safety_stock_units=ss,
        safety_stock_method=ss_method,  # type: ignore[arg-type]
        reorder_point_units=rop,
        order_up_to_level=eff_s,
        inventory_position=inventory_position,
        preliminary_required_qty=prelim_req,
        recommended_order_qty=rec_qty,
        remaining_shortage_qty=shortage_qty,
        case_pack_qty=case_pack_qty,
        moq_qty=moq_qty,
        max_order_qty=max_order_qty,
        feasible=feasible,
        acquisition_cost=acq_cost,
        carrying_cost_estimate=carry_cost,
        shortage_cost_estimate=short_cost,
        lost_margin_exposure=lost_margin,
        net_commercial_impact=net_impact,
        financial_status=fin_status,
        status=ForecastStatus.ESTIMATE,
        policy_version=policy_version,
        calculation_version=REPLENISHMENT_VERSION,
        evidence_fingerprint=ev_fp,
        reason_codes=tuple(codes),
    )
