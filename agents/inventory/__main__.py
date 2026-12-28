"""CLI entry point for the Inventory Allocation Agent: `python -m agents.inventory`."""
import argparse
from datetime import date
import json
import os

from agents.inventory.data import load_allocation_evidence
from agents.inventory.graph import run_allocation_agent
from infra import inventory_recommendation_store
from infra.db import get_engine
from infra.settings import get_settings


def main() -> None:
    ap = argparse.ArgumentParser(description="Run Inventory Allocation Agent using PostgreSQL evidence.")
    ap.add_argument("--as-of", type=date.fromisoformat, required=True)
    ap.add_argument("--sku", required=True)
    ap.add_argument("--world-version", default="w1-44d77103e6")
    ap.add_argument("--scenario", default="baseline")
    ap.add_argument("--donor", action="append", default=None)
    ap.add_argument("--recipient", action="append", default=None)
    ap.add_argument("--case-pack", type=int, default=1)
    ap.add_argument("--safety-stock", type=int, default=0)
    ap.add_argument("--persist", action="store_true", default=False)
    ap.add_argument("--dry-run", action="store_true", default=False)
    args = ap.parse_args()

    db_url = os.environ.get("DATABASE_URL") or get_settings().database_url
    eng = get_engine(db_url)
    with eng.connect() as conn:
        ev = load_allocation_evidence(
            conn,
            sku=args.sku,
            world_version=args.world_version,
            scenario_id=args.scenario,
            origin_date=args.as_of,
            donor_location_ids=args.donor,
            recipient_location_ids=args.recipient,
            safety_stock=args.safety_stock,
            case_pack_qty=args.case_pack,
        )

    if not ev.found:
        print(json.dumps({
            "status": "INSUFFICIENT_EVIDENCE",
            "sku": args.sku,
            "world_version": args.world_version,
            "scenario_id": args.scenario,
            "missing_reasons": list(ev.missing_reasons),
            "execution_status": "DISABLED_NO_STOCK_MOVED",
            "recommendations": [],
        }, indent=2, sort_keys=True))
        return

    st = run_allocation_agent(
        sku=args.sku,
        world_version=args.world_version,
        scenario_id=args.scenario,
        origin_date=args.as_of,
        donors=ev.donors,
        recipients=ev.recipients,
        case_pack_qty=ev.case_pack_qty,
        allowed_edges=ev.allowed_edges,
    )
    persisted: list[dict[str, str]] = []
    if args.persist and not args.dry_run:
        with eng.begin() as conn:
            inventory_recommendation_store.persist_agent_run(
                conn,
                run_id=st["run_id"],
                agent_version=st["recommendations"][0].agent_version if st["recommendations"] else "inv-agent@1.0.0",
                world_version=args.world_version,
                scenario_id=args.scenario,
                origin_date=args.as_of,
                status=st["status"],
                opportunity_count=len(ev.recipients),
                recommendation_count=len(st["recommendations"]),
                policy_version=st["recommendations"][0].policy_version if st["recommendations"] else "inventory_allocation@1.0.0",
            )
            for rec in st["recommendations"]:
                outcome, rid = inventory_recommendation_store.persist_recommendation(
                    conn, rec, idempotency_key=f"cli-inv:{args.world_version}:{args.scenario}:{rec.evidence_fingerprint}"
                )
                persisted.append({"outcome": outcome, "recommendation_id": str(rid)})

    out = {
        "run_id": str(st["run_id"]),
        "status": st["status"],
        "dry_run": args.dry_run or not args.persist,
        "persisted": persisted,
        "missing_reasons": list(ev.missing_reasons),
        "execution_status": "DISABLED_NO_STOCK_MOVED",
        "recommendations": [r.model_dump(mode="json") for r in st["recommendations"]],
    }
    print(json.dumps(out, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
