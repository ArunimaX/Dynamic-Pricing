"""Bounded event outbox worker CLI with shared business consumer registry (Phase 3-R4 Gate 1.5).

Usage:
    python -m scripts.event_worker --once --worker-id worker-1
    python -m scripts.event_worker --once --maintenance-only --worker-id maint-1
"""
import argparse
import json

from agents.commercial.consumer import (
    COMMERCIAL_CONSUMER_ID,
    handle_commercial_event,
    register_commercial_subscriptions,
)
from agents.commodity.consumer import (
    COMMODITY_CONSUMER_ID,
    handle_commodity_event,
    register_commodity_subscriptions,
)
from agents.inventory.consumer import (
    INVENTORY_CONSUMER_ID,
    handle_inventory_event,
    register_inventory_subscriptions,
)
from agents.promotion.consumer import (
    PROMOTION_CONSUMER_ID,
    handle_promotion_event,
    register_promotion_subscriptions,
)
from infra.db import get_engine
from infra.events import DEFAULT_LEASE_SECONDS, run_worker_once
from infra.settings import get_settings


def build_default_consumer_handlers() -> dict:
    """Shared registry of all operational business event consumers."""
    return {
        COMMODITY_CONSUMER_ID: handle_commodity_event,
        INVENTORY_CONSUMER_ID: handle_inventory_event,
        PROMOTION_CONSUMER_ID: handle_promotion_event,
        COMMERCIAL_CONSUMER_ID: handle_commercial_event,
    }


def register_all_subscriptions(conn) -> dict[str, list[str]]:
    """Idempotently register subscriptions for all operational business consumers."""
    return {
        COMMODITY_CONSUMER_ID: register_commodity_subscriptions(conn),
        INVENTORY_CONSUMER_ID: register_inventory_subscriptions(conn),
        PROMOTION_CONSUMER_ID: register_promotion_subscriptions(conn),
        COMMERCIAL_CONSUMER_ID: register_commercial_subscriptions(conn),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Run a bounded event outbox worker pass.")
    ap.add_argument("--once", action="store_true", required=True, help="run a single bounded pass and exit")
    ap.add_argument("--worker-id", default="worker-cli-1")
    ap.add_argument("--batch-size", type=int, default=10)
    ap.add_argument("--lease-seconds", type=int, default=DEFAULT_LEASE_SECONDS)
    ap.add_argument("--maintenance-only", action="store_true", default=False, help="recover expired leases only (no business consumers)")
    args = ap.parse_args()

    engine = get_engine(get_settings().database_url)
    if args.maintenance_only:
        handlers = {}
    else:
        handlers = build_default_consumer_handlers()
        if not handlers:
            raise RuntimeError("business worker mode requires at least one registered consumer handler")
        with engine.begin() as conn:
            register_all_subscriptions(conn)

    counts = run_worker_once(
        engine,
        worker_id=args.worker_id,
        handlers=handlers,
        batch_size=args.batch_size,
        lease_seconds=args.lease_seconds,
    )
    print(json.dumps({
        "worker_id": args.worker_id,
        "mode": "maintenance_only" if args.maintenance_only else "business",
        "registered_consumers": sorted(handlers.keys()),
        "counts": counts,
    }, sort_keys=True))


if __name__ == "__main__":
    main()
