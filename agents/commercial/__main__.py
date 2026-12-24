"""CLI entry point for the Commercial Decision Agent: `python -m agents.commercial`."""
import argparse
from datetime import date
from decimal import Decimal
import json

from agents.commercial.graph import run_commercial_agent


def main() -> None:
    ap = argparse.ArgumentParser(description="Run Commercial Decision Agent (dry-run estimate only).")
    ap.add_argument("--as-of", type=date.fromisoformat, required=True)
    ap.add_argument("--sku", default="SNK-004")
    ap.add_argument("--category", default="snacks")
    ap.add_argument("--world-version", default="w1-44d77103e6")
    ap.add_argument("--dry-run", action="store_true", default=True)
    args = ap.parse_args()

    st = run_commercial_agent(
        sku=args.sku, category=args.category, world_version=args.world_version,
        origin_date=args.as_of,
        current_price=Decimal("2.00"), match_price=Decimal("1.80"), unit_cost=Decimal("1.20"),
        hold_demand=85, match_demand=125, available_inventory=90,
        transfer_qty=40, transfer_cost_low=Decimal("4.80"), transfer_cost_high=Decimal("12.80"),
        kvi_halo_margin_per_extra_unit=Decimal("0.30"),
    )
    print(json.dumps({
        "run_id": str(st["run_id"]),
        "status": st["status"],
        "dry_run": args.dry_run,
        "execution_status": "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
        "recommendation": st["recommendation"].model_dump(mode="json"),
    }, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
