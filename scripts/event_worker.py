"""Bounded event outbox worker CLI (Phase 2B Part I).

Not started automatically from FastAPI. Phase 2B Part I registers no live business
consumers; pass `--once` to drain lease recoveries and report idle state cleanly.

Usage:
    python -m scripts.event_worker --once --worker-id worker-1
"""
import argparse
import json

from infra.db import get_engine
from infra.events import DEFAULT_LEASE_SECONDS, run_worker_once
from infra.settings import get_settings


def main() -> None:
    ap = argparse.ArgumentParser(description="Run a bounded event outbox worker pass.")
    ap.add_argument("--once", action="store_true", required=True, help="run a single bounded pass and exit")
    ap.add_argument("--worker-id", default="worker-cli-1")
    ap.add_argument("--batch-size", type=int, default=10)
    ap.add_argument("--lease-seconds", type=int, default=DEFAULT_LEASE_SECONDS)
    args = ap.parse_args()

    engine = get_engine(get_settings().database_url)
    # No live business consumers are registered in Phase 2B Part I (deferred to Phase 2B-4).
    counts = run_worker_once(
        engine,
        worker_id=args.worker_id,
        handlers={},
        batch_size=args.batch_size,
        lease_seconds=args.lease_seconds,
    )
    print(json.dumps({"worker_id": args.worker_id, "counts": counts}, sort_keys=True))


if __name__ == "__main__":
    main()
