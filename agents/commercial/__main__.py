"""CLI entry point for the Commercial Decision Agent: `python -m agents.commercial`."""
import argparse
from datetime import date
import json
import os

from agents.commercial.data import load_commercial_evidence
from agents.commercial.graph import run_commercial_agent
from infra import commercial_decision_store
from infra.db import get_engine
from infra.settings import get_settings


def main() -> None:
    ap = argparse.ArgumentParser(description="Run Commercial Decision Agent using PostgreSQL evidence.")
    ap.add_argument("--as-of", type=date.fromisoformat, required=True)
    ap.add_argument("--sku", required=True)
    ap.add_argument("--world-version", default="w1-44d77103e6")
    ap.add_argument("--scenario", default="baseline")
    ap.add_argument("--location-scope", default="NATIONAL")
    ap.add_argument("--persist", action="store_true", default=False)
    ap.add_argument("--dry-run", action="store_true", default=False)
    args = ap.parse_args()

    db_url = os.environ.get("DATABASE_URL") or get_settings().database_url
    eng = get_engine(db_url)
    with eng.connect() as conn:
        ev = load_commercial_evidence(
            conn,
            sku=args.sku,
            world_version=args.world_version,
            scenario_id=args.scenario,
            origin_date=args.as_of,
            location_scope=args.location_scope,
        )

    if not ev.found or ev.category is None or ev.current_price is None or ev.match_price is None or ev.unit_cost is None or ev.available_inventory is None:
        print(json.dumps({
            "status": "INSUFFICIENT_EVIDENCE",
            "sku": args.sku,
            "world_version": args.world_version,
            "scenario_id": args.scenario,
            "missing_reasons": list(ev.missing_reasons),
            "execution_status": "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
            "recommendation": None,
        }, indent=2, sort_keys=True))
        return

    st = run_commercial_agent(
        sku=ev.sku,
        category=ev.category,
        world_version=ev.world_version,
        scenario_id=ev.scenario_id,
        location_scope=ev.location_scope,
        origin_date=ev.origin_date,
        current_price=ev.current_price,
        match_price=ev.match_price,
        unit_cost=ev.unit_cost,
        hold_demand=ev.hold_demand or 0,
        match_demand=ev.match_demand or 0,
        available_inventory=ev.available_inventory,
        transfer_qty=ev.transfer_qty,
        transfer_cost_low=ev.transfer_cost_low,
        transfer_cost_high=ev.transfer_cost_high,
        competitive_ref_id=ev.competitive_ref_id,
        inventory_ref_id=ev.inventory_ref_id,
    )
    rec = st["recommendation"]
    persisted = None
    if args.persist and not args.dry_run:
        with eng.begin() as conn:
            commercial_decision_store.persist_agent_run(
                conn,
                run_id=st["run_id"],
                agent_version=rec.agent_version,
                world_version=rec.world_version,
                scenario_id=rec.scenario_id,
                origin_date=rec.origin_date,
                status=st["status"],
                recommendation_count=1,
                policy_version=rec.policy_version,
            )
            outcome, rid = commercial_decision_store.persist_recommendation(
                conn, rec, idempotency_key=f"cli-comm:{rec.world_version}:{rec.scenario_id}:{rec.evidence_fingerprint}"
            )
            persisted = {"outcome": outcome, "recommendation_id": str(rid)}

    print(json.dumps({
        "run_id": str(st["run_id"]),
        "status": st["status"],
        "dry_run": args.dry_run or not args.persist,
        "persisted": persisted,
        "missing_reasons": list(ev.missing_reasons),
        "execution_status": "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
        "recommendation": rec.model_dump(mode="json"),
    }, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
