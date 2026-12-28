"""CLI entry point for the Commodity Intelligence Agent: `python -m agents.commodity`."""
import argparse
from datetime import date
import json
import os

from agents.commodity.data import load_commodity_evidence
from agents.commodity.graph import run_commodity_agent
from infra import commodity_recommendation_store
from infra.db import get_engine
from infra.settings import get_settings


def main() -> None:
    ap = argparse.ArgumentParser(description="Run Commodity Intelligence Agent using PostgreSQL evidence.")
    ap.add_argument("--as-of", type=date.fromisoformat, required=True)
    ap.add_argument("--commodity", required=True)
    ap.add_argument("--sku", required=True)
    ap.add_argument("--world-version", default="w1-44d77103e6")
    ap.add_argument("--scenario", default="baseline")
    ap.add_argument("--persist", action="store_true", default=False)
    args = ap.parse_args()

    db_url = os.environ.get("DATABASE_URL") or get_settings().database_url
    eng = get_engine(db_url)
    with eng.connect() as conn:
        ev = load_commodity_evidence(
            conn,
            commodity_id=args.commodity,
            sku=args.sku,
            world_version=args.world_version,
            business_date=args.as_of,
        )

    if ev.previous_unit_cost is None:
        print(json.dumps({
            "status": "INSUFFICIENT_EVIDENCE",
            "commodity_id": args.commodity,
            "sku": args.sku,
            "missing_reasons": list(ev.missing_reasons),
            "execution_status": "DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED",
        }, indent=2, sort_keys=True))
        return

    st = run_commodity_agent(
        sku=args.sku,
        commodity_id=args.commodity,
        world_version=args.world_version,
        scenario_id=args.scenario,
        business_date=args.as_of,
        previous_unit_cost=ev.previous_unit_cost,
        retail_price=ev.retail_price,
        quotes=ev.quotes,
        exposure=ev.exposure,
        source_quote_ids=ev.source_quote_ids,
        fx_quote_id=ev.fx_quote_id,
    )
    rec = st["recommendation"]
    persisted = None
    if args.persist:
        with eng.begin() as conn:
            commodity_recommendation_store.persist_agent_run(
                conn, run_id=st["run_id"], agent_version=rec.agent_version,
                world_version=rec.world_version, scenario_id=rec.scenario_id,
                business_date=rec.business_date, status=st["status"],
                recommendation_count=1, policy_version=rec.policy_version,
            )
            outcome, rid = commodity_recommendation_store.persist_recommendation(
                conn, rec, idempotency_key=f"cli-comm-intel:{rec.world_version}:{rec.scenario_id}:{rec.evidence_fingerprint}"
            )
            persisted = {"outcome": outcome, "recommendation_id": str(rid)}

    print(json.dumps({
        "run_id": str(st["run_id"]),
        "status": st["status"],
        "persisted": persisted,
        "missing_reasons": list(ev.missing_reasons),
        "execution_status": "DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED",
        "recommendation": rec.model_dump(mode="json"),
    }, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
