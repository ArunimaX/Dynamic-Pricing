"""Reproducible end-to-end 3-agent acceptance runner (Competitive -> Inventory -> Commercial -> Human Approval).

Usage:
    python -m scripts.run_multi_agent_acceptance --as-of 2026-11-29
"""
import argparse
from datetime import date
from decimal import Decimal
import json
import os

from sqlalchemy import text

from agents.commercial.graph import run_commercial_agent
from agents.competitive import graph as comp_graph
from agents.inventory.graph import run_allocation_agent
from contracts.inventory_recommendations import DonorLocationState, RecipientDemandState
from infra import audit, commercial_decision_store, inventory_recommendation_store
from infra.db import get_engine
from infra.settings import get_settings


def main() -> None:
    ap = argparse.ArgumentParser(description="Run end-to-end 3-agent acceptance check against PostgreSQL.")
    ap.add_argument("--as-of", type=date.fromisoformat, default=date(2026, 11, 29))
    args = ap.parse_args()

    db_url = os.environ.get("DATABASE_URL") or get_settings().database_url
    eng = get_engine(db_url)

    with eng.connect() as conn:
        stock_before = int(conn.execute(text("SELECT SUM(on_hand) FROM facts.stock_snapshot")).scalar_one())
        prices_before = int(conn.execute(text("SELECT COUNT(*) FROM facts.our_price")).scalar_one())

    # 1. Competitive Agent
    comp_res = comp_graph.run(args.as_of, db_url=db_url, llm=None)
    comp_rec_id = None
    with eng.connect() as conn:
        comp_row = conn.execute(text(
            "SELECT id FROM recs.recommendation ORDER BY created_at DESC LIMIT 1"
        )).scalar()
        comp_rec_id = str(comp_row) if comp_row else None

    # 2. Inventory Allocation Agent (INV-S5 scenario)
    donor = DonorLocationState(
        location_id="WH-1", physical_stock=60, reserved_stock=10, safety_stock=10,
        transfer_cost_per_unit_low=Decimal("0.12"), transfer_cost_per_unit_high=Decimal("0.32"),
    )
    north = RecipientDemandState(
        location_id="ST-N01", physical_stock=120, reserved_stock=20,
        safety_stock=10, scenario_demand=125, unit_contribution_margin=Decimal("0.80"),
    )
    inv_st = run_allocation_agent(
        sku="SNK-004", world_version="w1-44d77103e6", origin_date=args.as_of,
        donors=[donor], recipients=[north], case_pack_qty=10,
    )
    inv_rec = inv_st["recommendations"][0]
    with eng.begin() as conn:
        inventory_recommendation_store.persist_agent_run(
            conn, run_id=inv_st["run_id"], agent_version=inv_rec.agent_version,
            world_version=inv_rec.world_version, scenario_id=inv_rec.scenario_id,
            origin_date=inv_rec.origin_date, status="COMPLETED",
            opportunity_count=1, recommendation_count=1, policy_version=inv_rec.policy_version,
        )
        inv_out, inv_rec_id = inventory_recommendation_store.persist_recommendation(
            conn, inv_rec, idempotency_key=f"accept-inv-{inv_rec.recommendation_id}"
        )

    # 3. Commercial Decision Agent consolidating specialist evidence
    comm_st = run_commercial_agent(
        sku="SNK-004", category="snacks", world_version="w1-44d77103e6",
        origin_date=args.as_of,
        current_price=Decimal("2.00"), match_price=Decimal("1.80"), unit_cost=Decimal("1.20"),
        hold_demand=85, match_demand=125, available_inventory=90,
        transfer_qty=inv_rec.proposed_qty,
        transfer_cost_low=inv_rec.impact.estimated_transfer_cost_low,
        transfer_cost_high=inv_rec.impact.estimated_transfer_cost_high,
        kvi_halo_margin_per_extra_unit=Decimal("0.30"),
        inventory_ref_id=inv_rec_id,
    )
    comm_rec = comm_st["recommendation"]
    with eng.begin() as conn:
        commercial_decision_store.persist_agent_run(
            conn, run_id=comm_st["run_id"], agent_version=comm_rec.agent_version,
            world_version=comm_rec.world_version, scenario_id=comm_rec.scenario_id,
            origin_date=comm_rec.origin_date, status="COMPLETED",
            recommendation_count=1, policy_version=comm_rec.policy_version,
        )
        comm_out, comm_rec_id = commercial_decision_store.persist_recommendation(
            conn, comm_rec, idempotency_key=f"accept-comm-{comm_rec.recommendation_id}"
        )

    # 4. Simulated human decision (execution strictly DISABLED)
    decision = commercial_decision_store.decide_recommendation(
        eng, recommendation_id=comm_rec_id, outcome="APPROVED",
        actor_id="demo.pricing.manager", actor_role="pricing_manager",
        reason="End-to-end multi-agent acceptance test",
        shown_checksum=comm_rec.content_checksum,
        acknowledge_unvalidated_assumptions=True,
    )

    with eng.connect() as conn:
        stock_after = int(conn.execute(text("SELECT SUM(on_hand) FROM facts.stock_snapshot")).scalar_one())
        prices_after = int(conn.execute(text("SELECT COUNT(*) FROM facts.our_price")).scalar_one())
        audit_ok = audit.verify_chain(conn)["valid"]

    assert stock_before == stock_after
    assert prices_before == prices_after
    assert audit_ok is True

    print(json.dumps({
        "as_of": args.as_of.isoformat(),
        "competitive_rec_id": comp_rec_id,
        "inventory_run_id": str(inv_st["run_id"]),
        "inventory_rec_id": str(inv_rec_id),
        "inventory_outcome": inv_out,
        "commercial_run_id": str(comm_st["run_id"]),
        "commercial_rec_id": str(comm_rec_id),
        "commercial_outcome": comm_out,
        "commercial_selected_action": comm_rec.selected_action.value,
        "human_decision": decision,
        "stock_before": stock_before,
        "stock_after": stock_after,
        "prices_before": prices_before,
        "prices_after": prices_after,
        "audit_chain_valid": audit_ok,
    }, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
