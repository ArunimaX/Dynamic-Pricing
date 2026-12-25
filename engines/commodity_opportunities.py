"""Pure commodity commercial opportunity, break-even & sensitivity engine (Phase 3D).

Key invariant (Section 7B):
- Always compare a retail price reduction against the comparable **projected-cost HOLD**
  baseline, NEVER double-counting the commodity saving as part of markdown benefit.
- Required quantity to match projected HOLD = ceil(projected_hold_total_contrib / candidate_unit_contrib).
"""
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
import hashlib
import json

from contracts.commodity import CommoditySignal, CostDecomposition, MarketSignalType, ProductExposure
from contracts.commodity_recommendations import CommodityActionType, CommodityAlternative
from engines.commodity_cost import compute_product_cost_impact

OPPORTUNITY_ENGINE_VERSION = "comm-opp@1.0.0"


def _q2(v: Decimal) -> Decimal:
    return v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def compute_comm_intel_fp(payload: dict[str, object]) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def evaluate_retail_markdown_vs_projected_hold(
    *,
    retail_price: Decimal,
    candidate_price: Decimal,
    initial_cogs: Decimal,
    projected_cogs: Decimal,
    baseline_demand_units: int,
    candidate_demand_units: int,
    available_inventory_units: int | None = None,
    min_margin_pct: Decimal = Decimal("10.0"),
) -> dict[str, object]:
    """Exact Decimal commercial fixture arithmetic (Section 7B)."""
    if retail_price <= Decimal("0") or candidate_price <= Decimal("0"):
        raise ValueError("prices must be > 0")
    if baseline_demand_units < 0 or candidate_demand_units < 0:
        raise ValueError("demand units must be >= 0")

    init_unit_c = _q2(retail_price - initial_cogs)
    proj_hold_unit_c = _q2(retail_price - projected_cogs)
    init_total_c = _q2(init_unit_c * baseline_demand_units)
    proj_hold_total_c = _q2(proj_hold_unit_c * baseline_demand_units)

    cand_unit_c = _q2(candidate_price - projected_cogs)
    cand_margin_pct = _q2(cand_unit_c / candidate_price * Decimal("100"))
    fulfilled = (
        candidate_demand_units
        if available_inventory_units is None
        else min(candidate_demand_units, max(0, available_inventory_units))
    )
    cand_rev = _q2(candidate_price * fulfilled)
    cand_total_c = _q2(cand_unit_c * fulfilled)
    incr_vs_proj_hold = _q2(cand_total_c - proj_hold_total_c)

    breakeven_units: int | None = None
    reasons: list[str] = []
    admissible = True

    if cand_unit_c <= Decimal("0"):
        admissible = False
        reasons.append("NON_POSITIVE_CANDIDATE_UNIT_CONTRIBUTION")
    else:
        breakeven_units = int((proj_hold_total_c / cand_unit_c).to_integral_value(rounding=ROUND_CEILING))
    if cand_margin_pct < min_margin_pct:
        admissible = False
        reasons.append("BELOW_MARGIN_FLOOR")
    if available_inventory_units is not None and candidate_demand_units > available_inventory_units:
        reasons.append("INVENTORY_CONSTRAINED")

    return {
        "initial_unit_contribution": init_unit_c,
        "projected_hold_unit_contribution": proj_hold_unit_c,
        "initial_total_contribution": init_total_c,
        "projected_hold_total_contribution": proj_hold_total_c,
        "candidate_unit_contribution": cand_unit_c,
        "candidate_margin_pct": cand_margin_pct,
        "candidate_fulfilled_units": fulfilled,
        "candidate_revenue": cand_rev,
        "candidate_total_contribution": cand_total_c,
        "incremental_vs_projected_hold": incr_vs_proj_hold,
        "breakeven_units_vs_projected_hold": breakeven_units,
        "admissible": admissible,
        "reason_codes": tuple(reasons),
    }


def classify_commodity_opportunity(
    *,
    cost: CostDecomposition,
    signal: CommoditySignal,
    retail_price: Decimal | None = None,
    estimated_volume: int = 100,
    material_cost_change_pct: Decimal = Decimal("2.0"),
    high_value_escalation_gbp: Decimal = Decimal("25.00"),
    candidate_markdown_price: Decimal | None = None,
    candidate_demand_units: int | None = None,
    min_margin_pct: Decimal = Decimal("10.0"),
) -> tuple[CommodityActionType, tuple[CommodityAlternative, ...], bool, tuple[str, ...]]:
    """Classify deterministic commodity action across all 9 required action types."""
    reasons = list(cost.reason_codes)
    alts: list[CommodityAlternative] = []
    esc = False

    if cost.cost_status == "INSUFFICIENT_EVIDENCE" or signal.signal_type == MarketSignalType.INSUFFICIENT_DATA:
        return CommodityActionType.INSUFFICIENT_EVIDENCE, (), True, tuple(reasons + ["MISSING_REQUIRED_EVIDENCE"])
    if signal.is_stale:
        return CommodityActionType.MONITOR_MARKET, (), False, tuple(reasons + ["STALE_MARKET_DATA"])
    if signal.signal_type == MarketSignalType.SUDDEN_PRICE_SHOCK:
        return CommodityActionType.PROCUREMENT_PRICE_REVIEW, (), True, tuple(reasons + ["SUDDEN_PRICE_SHOCK_ESCALATED"])

    total_saving = _q2(cost.effective_saving_per_unit * estimated_volume)
    if abs(total_saving) >= high_value_escalation_gbp:
        esc = True
        reasons.append("HIGH_VALUE_ESCALATION_REQUIRED")

    chg_pct = cost.cost_change_pct if cost.cost_change_pct is not None else Decimal("0")

    if retail_price is not None and candidate_markdown_price is not None and candidate_demand_units is not None:
        md = evaluate_retail_markdown_vs_projected_hold(
            retail_price=retail_price,
            candidate_price=candidate_markdown_price,
            initial_cogs=cost.previous_unit_cost,
            projected_cogs=cost.projected_unit_cost,
            baseline_demand_units=estimated_volume,
            candidate_demand_units=candidate_demand_units,
            min_margin_pct=min_margin_pct,
        )
        alts.append(CommodityAlternative(
            action_type=CommodityActionType.RETAIL_PRICE_REDUCTION_REVIEW,
            candidate_price=candidate_markdown_price,
            projected_unit_cost=cost.projected_unit_cost,
            unit_contribution=md["candidate_unit_contribution"],  # type: ignore[arg-type]
            contribution_margin_pct=md["candidate_margin_pct"],  # type: ignore[arg-type]
            expected_demand_units=candidate_demand_units,
            expected_revenue=md["candidate_revenue"],  # type: ignore[arg-type]
            expected_total_contribution=md["candidate_total_contribution"],  # type: ignore[arg-type]
            incremental_contribution_vs_projected_hold=md["incremental_vs_projected_hold"],  # type: ignore[arg-type]
            breakeven_units_vs_projected_hold=md["breakeven_units_vs_projected_hold"],  # type: ignore[arg-type]
            admissible=bool(md["admissible"]),
            reason_codes=md["reason_codes"],  # type: ignore[arg-type]
        ))

    if "FULLY_PROTECTED_CONTRACT_EXPOSURE" in cost.reason_codes:
        return CommodityActionType.HOLD, tuple(alts), False, tuple(reasons)

    if chg_pct <= -material_cost_change_pct:
        if alts and alts[0].admissible and (alts[0].incremental_contribution_vs_projected_hold or Decimal("0")) > Decimal("0"):
            action = CommodityActionType.RETAIL_PRICE_REDUCTION_REVIEW
            reasons.append("MARKDOWN_POSITIVE_VS_PROJECTED_HOLD")
        elif cost.supplier_pass_through < Decimal("1"):
            action = CommodityActionType.SUPPLIER_RENEGOTIATION_OPPORTUNITY
            reasons.append("PARTIAL_PASS_THROUGH_RENEGOTIATION")
        else:
            action = CommodityActionType.POTENTIAL_MARGIN_EXPANSION
    elif chg_pct >= material_cost_change_pct:
        if retail_price is not None and retail_price > Decimal("0"):
            proj_margin = (retail_price - cost.projected_unit_cost) / retail_price * Decimal("100")
            if proj_margin < min_margin_pct:
                action = CommodityActionType.MARGIN_COMPRESSION_RISK
                esc = True
                reasons.append("PROJECTED_MARGIN_BELOW_FLOOR")
            else:
                action = CommodityActionType.COST_INCREASE_RISK
        else:
            action = CommodityActionType.COST_INCREASE_RISK
    else:
        action = CommodityActionType.HOLD

    return action, tuple(alts), esc, tuple(reasons)


def run_pass_through_sensitivity(
    *,
    exposure: ProductExposure,
    signal: CommoditySignal,
    previous_unit_cost: Decimal,
    old_commodity_price_gbp: Decimal,
    new_commodity_price_gbp: Decimal,
    as_of_date,
    retail_price: Decimal | None = None,
    estimated_volume: int = 100,
) -> dict[str, object]:
    """Evaluate 0%, 50%, 100% pass-through counterfactuals and detect decision reversals."""
    results: dict[str, dict[str, object]] = {}
    actions: set[str] = set()
    for pt in (Decimal("0.0"), Decimal("0.5"), Decimal("1.0")):
        c = compute_product_cost_impact(
            exposure=exposure,
            previous_unit_cost=previous_unit_cost,
            old_commodity_price_gbp=old_commodity_price_gbp,
            new_commodity_price_gbp=new_commodity_price_gbp,
            as_of_date=as_of_date,
            pass_through_override=pt,
        )
        act, _, esc, rcodes = classify_commodity_opportunity(
            cost=c, signal=signal, retail_price=retail_price, estimated_volume=estimated_volume,
        )
        actions.add(act.value)
        results[f"pt_{int(pt * 100)}pct"] = {
            "pass_through": str(pt),
            "projected_unit_cost": str(c.projected_unit_cost),
            "effective_saving_per_unit": str(c.effective_saving_per_unit),
            "action": act.value,
            "escalation_required": esc,
            "reason_codes": list(rcodes),
        }
    return {
        "assumption_sensitive": len(actions) > 1,
        "distinct_actions": sorted(actions),
        "scenarios": results,
    }
