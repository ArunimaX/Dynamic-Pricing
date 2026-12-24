"""CLI entry point for the Inventory Allocation Agent: `python -m agents.inventory`."""
import argparse
from datetime import date
from decimal import Decimal
import json

from agents.inventory.graph import run_allocation_agent
from contracts.inventory_recommendations import DonorLocationState, RecipientDemandState


def main() -> None:
    ap = argparse.ArgumentParser(description="Run Inventory Allocation Agent (dry-run estimate only).")
    ap.add_argument("--as-of", type=date.fromisoformat, required=True)
    ap.add_argument("--sku", default="SNK-004")
    ap.add_argument("--world-version", default="w1-44d77103e6")
    ap.add_argument("--scenario", default="baseline")
    ap.add_argument("--case-pack", type=int, default=10)
    ap.add_argument("--dry-run", action="store_true", default=True)
    args = ap.parse_args()

    # Deterministic example evaluation scope (no mockworld import inside agents/)
    donor = DonorLocationState(
        location_id="WH-1", physical_stock=60, reserved_stock=10, safety_stock=10,
        transfer_cost_per_unit_low=Decimal("0.12"), transfer_cost_per_unit_high=Decimal("0.32"),
    )
    recipient = RecipientDemandState(
        location_id="ST-N01", physical_stock=120, reserved_stock=20,
        safety_stock=10, scenario_demand=125,
    )
    st = run_allocation_agent(
        sku=args.sku,
        world_version=args.world_version,
        scenario_id=args.scenario,
        origin_date=args.as_of,
        donors=[donor],
        recipients=[recipient],
        case_pack_qty=args.case_pack,
    )
    out = {
        "run_id": str(st["run_id"]),
        "status": st["status"],
        "dry_run": args.dry_run,
        "execution_status": "DISABLED_NO_STOCK_MOVED",
        "recommendations": [r.model_dump(mode="json") for r in st["recommendations"]],
    }
    print(json.dumps(out, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
