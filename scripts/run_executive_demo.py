"""Reproducible Executive Demonstration CLI for TCS x HITK UC4 (Phase 3-R6).

Runs executive demonstration cases deterministically using pure domain engines,
grounded agent graphs, and (for Demos 4 & 5 when DATABASE_URL/--database-url is set)
the real connected PostgreSQL + event outbox + FastAPI HTTP approval & stale-evidence path.
Never emits hardcoded fake HTTP outcomes when no database is configured.

Usage:
    python -m scripts.run_executive_demo --scenario all --as-of 2026-11-29 --database-url <url> --output-dir <temp>
"""
import argparse
from datetime import date, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
from uuid import uuid4

from agents.commercial.graph import run_commercial_agent
from agents.commodity.graph import run_commodity_agent
from agents.inventory.graph import run_allocation_agent
from contracts.commercial_decisions import CommercialActionType
from contracts.commodity import NormalizedQuote, ProductExposure
from contracts.inventory_recommendations import DonorLocationState, RecipientDemandState
from engines.commercial_decision import (
    compute_network_fulfillment,
    evaluate_commercial_alternative,
    select_commercial_action,
)
from engines.commodity_cost import compute_product_cost_impact
from engines.commodity_opportunities import evaluate_retail_markdown_vs_projected_hold
from scripts.run_four_agent_acceptance import run_connected_four_agent_acceptance


def _demo_1_competitive(as_of: date) -> dict[str, object]:
    hold = evaluate_commercial_alternative(
        action_type=CommercialActionType.HOLD_CURRENT_PRICE,
        price=Decimal("2.00"), unit_cost=Decimal("1.20"),
        expected_demand_units=85, available_inventory_units=200,
        hold_product_contribution=Decimal("68.00"),
    )
    match = evaluate_commercial_alternative(
        action_type=CommercialActionType.MATCH_COMPETITOR,
        price=Decimal("1.80"), unit_cost=Decimal("1.20"),
        expected_demand_units=125, available_inventory_units=200,
        hold_product_contribution=Decimal("68.00"),
    )
    chosen, esc, codes = select_commercial_action([hold, match])
    return {
        "demo": "DEMO_1_COMPETITIVE_PRICE_PRESSURE",
        "mode": "STANDALONE_ENGINE_DEMO",
        "as_of": as_of.isoformat(),
        "selected_action": chosen.action_type.value,
        "escalation_required": esc,
        "reason_codes": list(codes),
        "hold_contribution": str(hold.expected_product_contribution),
        "match_contribution": str(match.expected_product_contribution),
        "execution_status": "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
    }


def _demo_2_inventory(as_of: date) -> dict[str, object]:
    donor_short = DonorLocationState(
        location_id="WH-1", physical_stock=50, reserved_stock=10, safety_stock=10,
        transfer_cost_per_unit_low=Decimal("0.12"), transfer_cost_per_unit_high=Decimal("0.32"),
    )
    donor_ok = DonorLocationState(
        location_id="WH-1", physical_stock=60, reserved_stock=10, safety_stock=10,
        transfer_cost_per_unit_low=Decimal("0.12"), transfer_cost_per_unit_high=Decimal("0.32"),
    )
    north = RecipientDemandState(
        location_id="ST-N01", physical_stock=120, reserved_stock=20,
        safety_stock=10, scenario_demand=125, unit_contribution_margin=Decimal("0.80"),
    )
    st_short = run_allocation_agent(
        sku="SNK-004", world_version="w1-44d77103e6", origin_date=as_of,
        donors=[donor_short], recipients=[north], case_pack_qty=10,
        allowed_edges={("WH-1", "ST-N01")},
    )
    st_ok = run_allocation_agent(
        sku="SNK-004", world_version="w1-44d77103e6", origin_date=as_of,
        donors=[donor_ok], recipients=[north], case_pack_qty=10,
        allowed_edges={("WH-1", "ST-N01")},
    )
    r_short, r_ok = st_short["recommendations"][0], st_ok["recommendations"][0]
    conservation = compute_network_fulfillment(
        location_stock={"A": 100, "B": 0}, location_demand={"A": 50, "B": 50},
        transfers=[("A", "B", 50, True)],
    )
    return {
        "demo": "DEMO_2_INVENTORY_CONSTRAINED_OPPORTUNITY",
        "mode": "STANDALONE_ENGINE_DEMO",
        "as_of": as_of.isoformat(),
        "insufficient_donor": {"allocated": r_short.proposed_qty, "shortage": r_short.residual_shortage_qty, "feasible": r_short.stock_feasible},
        "feasible_donor": {
            "allocated": r_ok.proposed_qty, "shortage": r_ok.residual_shortage_qty,
            "feasible": r_ok.stock_feasible,
            "cost_low": str(r_ok.impact.estimated_transfer_cost_low),
            "cost_high": str(r_ok.impact.estimated_transfer_cost_high),
        },
        "network_conservation_fulfilled": conservation["total_fulfilled"],
        "execution_status": "DISABLED_NO_STOCK_MOVED",
    }


def _demo_3_commodity(as_of: date) -> dict[str, object]:
    exp = ProductExposure(
        exposure_id="EXP-DEMO3", sku="SNK-004", commodity_id="POTATOES",
        material_qty_per_unit=Decimal("0.50"), measurement_unit="kg",
        yield_factor=Decimal("1.0"), supplier_pass_through=Decimal("0.50"),
        valid_from=date(2025, 1, 1),
    )
    cost = compute_product_cost_impact(
        exposure=exp, previous_unit_cost=Decimal("1.50"),
        old_commodity_price_gbp=Decimal("2.00"), new_commodity_price_gbp=Decimal("1.60"),
        as_of_date=as_of,
    )
    md_100 = evaluate_retail_markdown_vs_projected_hold(
        retail_price=Decimal("2.00"), candidate_price=Decimal("1.95"),
        initial_cogs=Decimal("1.50"), projected_cogs=cost.projected_unit_cost,
        baseline_demand_units=100, candidate_demand_units=100,
    )
    md_110 = evaluate_retail_markdown_vs_projected_hold(
        retail_price=Decimal("2.00"), candidate_price=Decimal("1.95"),
        initial_cogs=Decimal("1.50"), projected_cogs=cost.projected_unit_cost,
        baseline_demand_units=100, candidate_demand_units=110,
    )
    return {
        "demo": "DEMO_3_COMMODITY_COST_OPPORTUNITY",
        "mode": "STANDALONE_ENGINE_DEMO",
        "as_of": as_of.isoformat(),
        "raw_saving_per_unit": str(cost.raw_material_saving_per_unit),
        "effective_saving_per_unit": str(cost.effective_saving_per_unit),
        "projected_unit_cost": str(cost.projected_unit_cost),
        "breakeven_units_vs_projected_hold": md_100["breakeven_units_vs_projected_hold"],
        "incremental_at_100_units": str(md_100["incremental_vs_projected_hold"]),
        "incremental_at_110_units": str(md_110["incremental_vs_projected_hold"]),
        "execution_status": "DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED",
    }


def _demo_4_four_agent(as_of: date, connected: dict[str, object] | None) -> dict[str, object]:
    if connected is not None:
        cc = connected["connected_commercial_recommendation"]
        return {
            "demo": "DEMO_4_FOUR_AGENT_COLLABORATION",
            "mode": "CONNECTED_POSTGRES_OUTBOX_HTTP",
            "as_of": as_of.isoformat(),
            "scenario_id": connected["scenario_id"],
            "commercial_recommendation_id": cc["recommendation_id"],
            "competitive_ref_id": cc["competitive_ref_id"],
            "inventory_ref_id": cc["inventory_ref_id"],
            "commodity_ref_id": cc["commodity_ref_id"],
            "commercial_selected_action": cc["selected_action"],
            "commercial_approve_status": connected["http_outcomes"]["commercial_approve_status"],
            "consumer_receipts": connected["consumer_receipts"],
            "execution_status": connected["http_outcomes"]["commercial_approval"]["execution_status"],
        }
    return {
        "demo": "DEMO_4_FOUR_AGENT_COLLABORATION",
        "mode": "UNEXECUTED_REQUIRES_DATABASE_URL",
        "as_of": as_of.isoformat(),
        "detail": "Supply --database-url or DATABASE_URL to execute the live connected 4-agent DB/outbox/HTTP flow.",
    }


def _demo_5_safety(as_of: date, connected: dict[str, object] | None) -> dict[str, object]:
    if connected is not None:
        http = connected["http_outcomes"]
        imm = connected["physical_immutability"]
        return {
            "demo": "DEMO_5_SAFETY_AND_HUMAN_OVERSIGHT",
            "mode": "CONNECTED_POSTGRES_OUTBOX_HTTP",
            "as_of": as_of.isoformat(),
            "default_auth_deny_status": http["default_auth_deny_status"],
            "escalated_manager_status": http["escalated_manager_status"],
            "missing_risk_ack_status": http["missing_risk_ack_status"],
            "commercial_approve_status": http["commercial_approve_status"],
            "duplicate_approve_status": http["duplicate_approve_status"],
            "stale_forecast_approve_status": http["stale_forecast_approve_status"],
            "stale_forecast_detail": http["stale_forecast_detail"],
            "stale_eta_approve_status": http["stale_eta_approve_status"],
            "stale_eta_detail": http["stale_eta_detail"],
            "physical_immutability": imm,
            "audit_chain_valid": connected["audit_chain_valid"],
        }
    return {
        "demo": "DEMO_5_SAFETY_AND_HUMAN_OVERSIGHT",
        "mode": "UNEXECUTED_REQUIRES_DATABASE_URL",
        "as_of": as_of.isoformat(),
        "detail": "Supply --database-url or DATABASE_URL to execute real HTTP 403/409/422 safety proofs.",
    }


def run_demo(scenario: str, as_of: date, *, database_url: str | None = None) -> dict[str, object]:
    connected: dict[str, object] | None = None
    if database_url and scenario in ("all", "demo4", "demo5"):
        connected = run_connected_four_agent_acceptance(db_url=database_url, as_of=as_of)
    demos = {
        "demo1": lambda d: _demo_1_competitive(d),
        "demo2": lambda d: _demo_2_inventory(d),
        "demo3": lambda d: _demo_3_commodity(d),
        "demo4": lambda d: _demo_4_four_agent(d, connected),
        "demo5": lambda d: _demo_5_safety(d, connected),
    }
    if scenario == "all":
        results = {k: fn(as_of) for k, fn in demos.items()}
    else:
        if scenario not in demos:
            raise ValueError(f"unknown scenario: {scenario}")
        results = {scenario: demos[scenario](as_of)}
    return {
        "as_of": as_of.isoformat(),
        "scenario": scenario,
        "data_classification": "SYNTHETIC_ESTIMATE",
        "results": results,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Run UC4 Phase 3-R6 Executive Demonstration.")
    ap.add_argument("--scenario", default="all", choices=["all", "demo1", "demo2", "demo3", "demo4", "demo5"])
    ap.add_argument("--as-of", type=date.fromisoformat, default=date(2026, 11, 29))
    ap.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--output-dir", type=Path, default=None)
    ap.add_argument("--dry-run", action="store_true", default=True)
    args = ap.parse_args()

    out = run_demo(args.scenario, args.as_of, database_url=args.database_url)
    text_out = json.dumps(out, indent=2, sort_keys=True, default=str)
    if args.output_dir is not None:
        args.output_dir.mkdir(parents=True, exist_ok=True)
        (args.output_dir / "executive_demo_summary.json").write_text(text_out + "\n", encoding="utf-8")
    print(text_out)


if __name__ == "__main__":
    main()
