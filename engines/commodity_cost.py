"""Pure commodity-to-product cost decomposition & supplier pass-through engine (Phase 3B).

Formulas (exact Decimal):
- effective_input_qty = material_qty_per_unit / yield_factor
- market_exposed_fraction = max(0, exposure_fraction - hedged_fraction - fixed_price_fraction)
- raw_material_saving_per_unit = effective_input_qty * market_exposed_fraction * (old_price - new_price)
- effective_saving_per_unit = raw_material_saving_per_unit * supplier_pass_through
- projected_unit_cost = previous_unit_cost - effective_saving_per_unit
"""
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from contracts.commodity import CostDecomposition, ProductExposure

COST_ENGINE_VERSION = "comm-cost@1.0.0"


def _q4(v: Decimal) -> Decimal:
    return v.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def compute_product_cost_impact(
    *,
    exposure: ProductExposure,
    previous_unit_cost: Decimal,
    old_commodity_price_gbp: Decimal | None,
    new_commodity_price_gbp: Decimal | None,
    as_of_date: date,
    inventory_coverage_days: int = 0,
    pass_through_override: Decimal | None = None,
) -> CostDecomposition:
    """Compute projected unit cost change for one SKU-commodity mapping."""
    if previous_unit_cost < Decimal("0"):
        raise ValueError("previous_unit_cost must be >= 0")
    eff_qty = _q4(exposure.material_qty_per_unit / exposure.yield_factor)
    protected = min(Decimal("1.0"), exposure.hedged_fraction + exposure.fixed_price_fraction)
    # Market-exposed fraction is bounded within [0, 1] without double-counting protected share
    exposed_frac = max(Decimal("0.0"), min(Decimal("1.0") - protected, exposure.exposure_fraction))
    pt = exposure.supplier_pass_through if pass_through_override is None else pass_through_override
    if pt < Decimal("0") or pt > Decimal("1"):
        raise ValueError("supplier_pass_through must be in [0, 1]")

    earliest = as_of_date + timedelta(days=max(exposure.procurement_lag_days, inventory_coverage_days))
    reasons: list[str] = []

    if old_commodity_price_gbp is None or new_commodity_price_gbp is None:
        return CostDecomposition(
            sku=exposure.sku,
            commodity_id=exposure.commodity_id,
            effective_input_qty=eff_qty,
            market_exposed_fraction=exposed_frac,
            protected_fraction=protected,
            previous_unit_cost=_q4(previous_unit_cost),
            projected_unit_cost=_q4(previous_unit_cost),
            raw_material_saving_per_unit=Decimal("0.0000"),
            effective_saving_per_unit=Decimal("0.0000"),
            cost_change_pct=None,
            earliest_applicable_date=earliest,
            supplier_pass_through=pt,
            inventory_coverage_days=inventory_coverage_days,
            other_non_commodity_cost=max(Decimal("0.0000"), _q4(previous_unit_cost)),
            cost_status="INSUFFICIENT_EVIDENCE",
            reason_codes=("MISSING_COMMODITY_PRICE_EVIDENCE",),
        )

    if protected >= Decimal("1.0") or exposed_frac == Decimal("0.0"):
        reasons.append("FULLY_PROTECTED_CONTRACT_EXPOSURE")
    if exposure.procurement_lag_days > 0:
        reasons.append(f"PROCUREMENT_LAG_{exposure.procurement_lag_days}D")
    if inventory_coverage_days > 0:
        reasons.append(f"INVENTORY_LAYER_DELAY_{inventory_coverage_days}D")
    if pt == Decimal("0"):
        reasons.append("ZERO_SUPPLIER_PASS_THROUGH")

    price_drop = old_commodity_price_gbp - new_commodity_price_gbp
    raw_saving = _q4(eff_qty * exposed_frac * price_drop)
    eff_saving = _q4(raw_saving * pt)
    proj_cost = max(Decimal("0.0000"), _q4(previous_unit_cost - eff_saving))
    non_comm = max(Decimal("0.0000"), _q4(previous_unit_cost - eff_qty * old_commodity_price_gbp))

    chg_pct: Decimal | None = None
    if previous_unit_cost > Decimal("0"):
        chg_pct = _q4((proj_cost - previous_unit_cost) / previous_unit_cost * Decimal("100"))

    return CostDecomposition(
        sku=exposure.sku,
        commodity_id=exposure.commodity_id,
        effective_input_qty=eff_qty,
        market_exposed_fraction=exposed_frac,
        protected_fraction=protected,
        previous_unit_cost=_q4(previous_unit_cost),
        projected_unit_cost=proj_cost,
        raw_material_saving_per_unit=raw_saving,
        effective_saving_per_unit=eff_saving,
        cost_change_pct=chg_pct,
        earliest_applicable_date=earliest,
        supplier_pass_through=pt,
        inventory_coverage_days=inventory_coverage_days,
        other_non_commodity_cost=non_comm,
        cost_status="ESTIMATE",
        reason_codes=tuple(reasons),
    )
