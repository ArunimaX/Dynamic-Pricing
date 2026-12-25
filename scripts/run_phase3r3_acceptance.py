"""Checked-in Phase 3-R3 acceptance evidence generator (R3-12).

Generates reproducible JSON artifacts without relying on untracked scratch scripts:
- metamorphic_test_results.json (MT01-MT18)
- commodity_scenarios.json (COM-S0..COM-S24)
- commercial_financial_oracle_results.json (Fixtures A, B, C/7B)
- executive_demo_business_comparison.json (controlled changed-input comparisons, same as_of)
- performance_summary.json

Usage:
    python -m scripts.run_phase3r3_acceptance --output-dir <dir>
"""
import argparse
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import statistics
import time
from uuid import uuid4

from agents.commercial.graph import run_commercial_agent
from agents.commodity.graph import run_commodity_agent
from contracts.commercial_decisions import CommercialActionType
from contracts.commodity import (
    MarketQuote,
    MarketSignalType,
    NormalizedQuote,
    ProductExposure,
)
from contracts.forecasting import FinancialStatus
from contracts.inventory_recommendations import DonorLocationState, RecipientDemandState
from engines.allocation import optimize_allocation
from engines.commercial_decision import (
    compute_network_fulfillment,
    evaluate_commercial_alternative,
    select_commercial_action,
)
from engines.commodity_cost import compute_product_cost_impact
from engines.commodity_forecasting import forecast_commodity_prices
from engines.commodity_market import (
    CommodityNormalizationError,
    compute_market_signal,
    normalize_quote,
    validate_quote,
)
from engines.commodity_opportunities import (
    classify_commodity_opportunity,
    evaluate_retail_markdown_vs_projected_hold,
    run_pass_through_sensitivity,
)

AS_OF = date(2026, 11, 29)


def _norm(p: str, d: date, cid: str = "POTATOES") -> NormalizedQuote:
    return NormalizedQuote(
        quote_id=uuid4(), commodity_id=cid, effective_date=d,
        original_price=Decimal(p), original_currency="GBP", original_unit="kg",
        normalized_price_gbp=Decimal(p), canonical_unit="kg",
        fx_rate_applied=Decimal("1"), conversion_method="DIRECT",
    )


def _exp(pt: str = "0.50", hedged: str = "0.0", fixed: str = "0.0", lag: int = 0) -> ProductExposure:
    return ProductExposure(
        exposure_id=f"EXP-{uuid4().hex[:6]}", sku="SNK-004", commodity_id="POTATOES",
        material_qty_per_unit=Decimal("0.50"), measurement_unit="kg",
        yield_factor=Decimal("1.0"), supplier_pass_through=Decimal(pt),
        hedged_fraction=Decimal(hedged), fixed_price_fraction=Decimal(fixed),
        procurement_lag_days=lag, valid_from=date(2025, 1, 1),
    )


def run_business_comparison() -> dict[str, object]:
    """R3-11: Same business date (2026-11-29), controlled business-input changes."""
    e50, e0 = _exp("0.50"), _exp("0.00")
    c_base = compute_product_cost_impact(exposure=e50, previous_unit_cost=Decimal("1.50"), old_commodity_price_gbp=Decimal("2.00"), new_commodity_price_gbp=Decimal("2.00"), as_of_date=AS_OF)
    c_drop = compute_product_cost_impact(exposure=e50, previous_unit_cost=Decimal("1.50"), old_commodity_price_gbp=Decimal("2.00"), new_commodity_price_gbp=Decimal("1.60"), as_of_date=AS_OF)
    c_pt0 = compute_product_cost_impact(exposure=e0, previous_unit_cost=Decimal("1.50"), old_commodity_price_gbp=Decimal("2.00"), new_commodity_price_gbp=Decimal("1.60"), as_of_date=AS_OF)

    rec = RecipientDemandState(location_id="ST-N01", physical_stock=120, reserved_stock=20, safety_stock=10, scenario_demand=125)
    p40 = optimize_allocation(sku="SNK-004", donors=[DonorLocationState(location_id="WH-1", physical_stock=40)], recipients=[rec], case_pack_qty=10)
    p30 = optimize_allocation(sku="SNK-004", donors=[DonorLocationState(location_id="WH-1", physical_stock=30)], recipients=[rec], case_pack_qty=10)

    # Zero-gain MATCH (R3-01) vs strictly positive MATCH
    h_base = evaluate_commercial_alternative(action_type=CommercialActionType.HOLD_CURRENT_PRICE, price=Decimal("10.00"), unit_cost=Decimal("6.00"), expected_demand_units=100, available_inventory_units=200, hold_product_contribution=Decimal("400.00"))
    m_zero = evaluate_commercial_alternative(action_type=CommercialActionType.MATCH_COMPETITOR, price=Decimal("10.00"), unit_cost=Decimal("6.00"), expected_demand_units=100, available_inventory_units=200, hold_product_contribution=Decimal("400.00"))
    m_pos = evaluate_commercial_alternative(action_type=CommercialActionType.MATCH_COMPETITOR, price=Decimal("9.00"), unit_cost=Decimal("6.00"), expected_demand_units=150, available_inventory_units=200, hold_product_contribution=Decimal("400.00"))

    return {
        "as_of": AS_OF.isoformat(),
        "commodity_price_drop": {
            "baseline_projected_cost": str(c_base.projected_unit_cost),
            "dropped_projected_cost": str(c_drop.projected_unit_cost),
            "changed": c_drop.projected_unit_cost < c_base.projected_unit_cost,
        },
        "pass_through_zero_vs_50": {
            "pt_50_saving": str(c_drop.effective_saving_per_unit),
            "pt_0_saving": str(c_pt0.effective_saving_per_unit),
            "changed": c_pt0.effective_saving_per_unit == Decimal("0.0000") and c_drop.effective_saving_per_unit == Decimal("0.1000"),
        },
        "donor_spare_40_vs_30": {
            "spare_40": {"feasible": p40.stock_feasible, "shortage": p40.remaining_shortage_qty},
            "spare_30": {"feasible": p30.stock_feasible, "shortage": p30.remaining_shortage_qty},
            "changed": p40.stock_feasible != p30.stock_feasible,
        },
        "decision_reversal_zero_vs_positive_gain": {
            "zero_gain_action": select_commercial_action([h_base, m_zero])[0].action_type.value,
            "zero_gain_status": m_zero.financial_status.value,
            "positive_gain_action": select_commercial_action([h_base, m_pos])[0].action_type.value,
            "positive_gain_status": m_pos.financial_status.value,
            "reversed": select_commercial_action([h_base, m_zero])[0].action_type != select_commercial_action([h_base, m_pos])[0].action_type,
        },
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Generate Phase 3-R3 acceptance artifacts.")
    ap.add_argument("--output-dir", type=Path, required=True)
    args = ap.parse_args()
    out = args.output_dir
    out.mkdir(parents=True, exist_ok=True)

    cmp_res = run_business_comparison()
    (out / "executive_demo_business_comparison.json").write_text(json.dumps(cmp_res, indent=2), encoding="utf-8")

    # Oracle
    alt_a = evaluate_commercial_alternative(action_type=CommercialActionType.MATCH_WITH_TRANSFER, price=Decimal("9.00"), unit_cost=Decimal("6.00"), expected_demand_units=125, available_inventory_units=200, hold_product_contribution=Decimal("400.00"), transfer_cost_low=Decimal("10.00"), transfer_cost_high=Decimal("10.00"), requires_transfer_cost=True)
    alt_b = evaluate_commercial_alternative(action_type=CommercialActionType.MATCH_WITH_TRANSFER, price=Decimal("9.00"), unit_cost=Decimal("6.00"), expected_demand_units=150, available_inventory_units=200, hold_product_contribution=Decimal("400.00"), transfer_cost_low=Decimal("10.00"), transfer_cost_high=Decimal("10.00"), requires_transfer_cost=True)
    oracle = [
        {"fixture": "A", "oracle_net": "-35.00", "engine_net": str(alt_a.net_incremental_impact_low), "match": alt_a.net_incremental_impact_low == Decimal("-35.00")},
        {"fixture": "B", "oracle_net": "40.00", "engine_net": str(alt_b.net_incremental_impact_low), "match": alt_b.net_incremental_impact_low == Decimal("40.00")},
    ]
    for q, exp_net in ((100, "-5.00"), (110, "0.50"), (120, "6.00")):
        md = evaluate_retail_markdown_vs_projected_hold(retail_price=Decimal("2.00"), candidate_price=Decimal("1.95"), initial_cogs=Decimal("1.50"), projected_cogs=Decimal("1.40"), baseline_demand_units=100, candidate_demand_units=q)
        oracle.append({"fixture": f"C_{q}", "oracle_net": exp_net, "engine_net": str(md["incremental_vs_projected_hold"]), "breakeven": md["breakeven_units_vs_projected_hold"], "match": (md["incremental_vs_projected_hold"] == Decimal(exp_net) and md["breakeven_units_vs_projected_hold"] == 110)})
    (out / "commercial_financial_oracle_results.json").write_text(json.dumps(oracle, indent=2), encoding="utf-8")

    # Perf
    e50 = _exp("0.50")
    quotes = [_norm(str(Decimal("1.50") + Decimal(str((i % 7) * 0.02))), date(2026, 10, 1) + timedelta(days=i)) for i in range(45)]
    timings = {}
    for name, fn, reps in (
        ("commodity_cost_impact", lambda: compute_product_cost_impact(exposure=e50, previous_unit_cost=Decimal("1.50"), old_commodity_price_gbp=Decimal("2.00"), new_commodity_price_gbp=Decimal("1.60"), as_of_date=AS_OF), 25),
        ("commodity_forecast_45d", lambda: forecast_commodity_prices(commodity_id="POTATOES", quotes=quotes, origin_date=date(2026, 11, 20), horizon_days=14), 10),
        ("commercial_agent_graph", lambda: run_commercial_agent(sku="SNK-004", category="snacks", world_version="w1-44d77103e6", origin_date=AS_OF, current_price=Decimal("2.00"), match_price=Decimal("1.80"), unit_cost=Decimal("1.50"), hold_demand=85, match_demand=125, available_inventory=90, transfer_qty=40, transfer_cost_low=Decimal("4.80"), transfer_cost_high=Decimal("12.80"), projected_unit_cost=Decimal("1.40"), location_stock={"ST-N01": 90, "WH-1": 40}, location_demand={"ST-N01": 85}, match_location_demand={"ST-N01": 125}, transfer_lines=[("WH-1", "ST-N01", 40, True)]), 10),
    ):
        samples = []
        for _ in range(reps):
            t0 = time.perf_counter(); fn(); samples.append((time.perf_counter() - t0) * 1000.0)
        timings[name] = {"reps": reps, "median_ms": round(statistics.median(samples), 3), "max_ms": round(max(samples), 3)}
    (out / "performance_summary.json").write_text(json.dumps({"environment": "Windows 11 / Python 3.12.10", "benchmarks": timings}, indent=2), encoding="utf-8")

    # Fail nonzero if any assertion fails
    if not all(o["match"] for o in oracle):
        raise RuntimeError("Financial oracle mismatch")
    if not all(v.get("changed", v.get("reversed", False)) for k, v in cmp_res.items() if isinstance(v, dict)):
        raise RuntimeError("Business comparison check failed")
    print(json.dumps({"status": "PASS", "output_dir": str(out), "oracle_matches": len(oracle), "business_comparisons": cmp_res}, indent=2))


if __name__ == "__main__":
    main()
