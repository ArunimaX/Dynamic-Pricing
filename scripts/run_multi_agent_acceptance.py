"""Reproducible end-to-end 3-agent acceptance runner (Phase 2E-F, F09/F10).

Exercises the real operational pipeline:
1. Registers Phase 2B event subscriptions for Inventory & Commercial agent consumers.
2. Runs Competitive Agent (emits `competitive.recommendation.created.v1` outbox event).
3. Runs `infra.events.consumer.run_worker_once()` so Inventory & Commercial agents consume
   events through PostgreSQL-backed evidence loaders and persist receipts & recommendations.
4. Executes human decision via FastAPI TestClient (verifying director authority on escalations).
5. Verifies SHA-256 hashes of `facts.stock_snapshot` & `facts.our_price` are unchanged
   and the audit hash chain is valid.

Usage:
    python -m scripts.run_multi_agent_acceptance --as-of 2026-11-29
"""
import argparse
from datetime import date
import hashlib
import json
import os

from fastapi.testclient import TestClient
from sqlalchemy import text

from agents.commercial.consumer import (
    COMMERCIAL_CONSUMER_ID,
    handle_commercial_event,
    register_commercial_subscriptions,
)
from agents.competitive import graph as comp_graph
from agents.inventory.consumer import (
    INVENTORY_CONSUMER_ID,
    handle_inventory_event,
    register_inventory_subscriptions,
)
from api.main import create_app
from infra import audit
from infra.db import get_engine
from infra.events.consumer import run_worker_once
from infra.settings import get_settings


def _snapshot_hashes(conn) -> tuple[str, str]:
    stock_rows = conn.execute(text(
        "SELECT sku, store_id, snapshot_date::text, on_hand FROM facts.stock_snapshot "
        "ORDER BY sku, store_id, snapshot_date"
    )).all()
    price_rows = conn.execute(text(
        "SELECT sku, price_date::text, price::text FROM facts.our_price "
        "ORDER BY sku, price_date"
    )).all()
    s_hash = hashlib.sha256(json.dumps([list(r) for r in stock_rows], separators=(",", ":")).encode("utf-8")).hexdigest()
    p_hash = hashlib.sha256(json.dumps([list(r) for r in price_rows], separators=(",", ":")).encode("utf-8")).hexdigest()
    return s_hash, p_hash


def main() -> None:
    ap = argparse.ArgumentParser(description="Run end-to-end 3-agent acceptance check against PostgreSQL.")
    ap.add_argument("--as-of", type=date.fromisoformat, default=date(2026, 11, 29))
    args = ap.parse_args()

    db_url = os.environ.get("DATABASE_URL") or get_settings().database_url
    eng = get_engine(db_url)

    with eng.begin() as conn:
        stock_hash_before, price_hash_before = _snapshot_hashes(conn)
        inv_subs = register_inventory_subscriptions(conn)
        comm_subs = register_commercial_subscriptions(conn)

    # 1. Competitive Agent (writes recommendations + outbox events)
    comp_res = comp_graph.run(args.as_of, db_url=db_url, llm=None)
    with eng.connect() as conn:
        comp_row = conn.execute(text(
            "SELECT id FROM recs.recommendation WHERE agent = 'competitive' AND as_of_date = :d "
            "ORDER BY created_at DESC, id LIMIT 1"
        ), {"d": args.as_of}).scalar()
        comp_rec_id = str(comp_row) if comp_row else None

    # 2. Event worker dispatches to registered Inventory & Commercial consumers
    handlers = {
        INVENTORY_CONSUMER_ID: handle_inventory_event,
        COMMERCIAL_CONSUMER_ID: handle_commercial_event,
    }
    worker_pass_1 = run_worker_once(eng, worker_id="accept-worker-1", handlers=handlers, batch_size=50)
    worker_pass_2 = run_worker_once(eng, worker_id="accept-worker-1", handlers=handlers, batch_size=50)

    with eng.connect() as conn:
        inv_rec_count = int(conn.execute(text("SELECT COUNT(*) FROM inventory.recommendation")).scalar_one())
        comm_row = conn.execute(text("""
            SELECT recommendation_id, content_checksum, selected_action, escalation_required
            FROM commercial.recommendation
            WHERE status = 'PENDING'
            ORDER BY created_at DESC, recommendation_id
            LIMIT 1
        """)).mappings().first()
        receipt_count = int(conn.execute(text(
            "SELECT COUNT(*) FROM events.consumer_receipt WHERE consumer_id IN (:c1, :c2)"
        ), {"c1": INVENTORY_CONSUMER_ID, "c2": COMMERCIAL_CONSUMER_ID}).scalar_one())

    # 3. FastAPI HTTP approval (with director authority enforcement when escalated)
    human_decision = None
    manager_403_verified = None
    if comm_row is not None:
        app = create_app(db_url, auth_mode="demo")
        client = TestClient(app)
        rec_id = comm_row["recommendation_id"]
        chk = comm_row["content_checksum"]
        esc = bool(comm_row["escalation_required"])
        if esc:
            r_mgr = client.post(
                f"/api/commercial/recommendations/{rec_id}/approve",
                headers={"X-UC4-Demo-Principal": "demo.pricing.manager"},
                json={"reason": "Attempted manager approval of escalated decision", "shown_checksum": chk, "acknowledge_unvalidated_assumptions": True},
            )
            manager_403_verified = (r_mgr.status_code == 403)
            approver_header = {"X-UC4-Demo-Principal": "demo.category.director"}
        else:
            approver_header = {"X-UC4-Demo-Principal": "demo.pricing.manager"}
        r_ok = client.post(
            f"/api/commercial/recommendations/{rec_id}/approve",
            headers=approver_header,
            json={"reason": "End-to-end event-driven multi-agent acceptance", "shown_checksum": chk, "acknowledge_unvalidated_assumptions": True},
        )
        assert r_ok.status_code == 200, f"expected 200, got {r_ok.status_code}: {r_ok.text}"
        human_decision = r_ok.json()

    with eng.connect() as conn:
        stock_hash_after, price_hash_after = _snapshot_hashes(conn)
        audit_ok = audit.verify_chain(conn)["valid"]

    assert stock_hash_before == stock_hash_after
    assert price_hash_before == price_hash_after
    assert audit_ok is True

    print(json.dumps({
        "as_of": args.as_of.isoformat(),
        "competitive_rec_id": comp_rec_id,
        "inventory_subscriptions": len(inv_subs),
        "commercial_subscriptions": len(comm_subs),
        "worker_pass_1": worker_pass_1,
        "worker_pass_2": worker_pass_2,
        "consumer_receipt_count": receipt_count,
        "inventory_rec_count": inv_rec_count,
        "commercial_selected_action": comm_row["selected_action"] if comm_row else None,
        "manager_403_verified": manager_403_verified,
        "human_decision": human_decision,
        "stock_sha256_before": stock_hash_before,
        "stock_sha256_after": stock_hash_after,
        "stock_unchanged": stock_hash_before == stock_hash_after,
        "price_sha256_before": price_hash_before,
        "price_sha256_after": price_hash_after,
        "prices_unchanged": price_hash_before == price_hash_after,
        "audit_chain_valid": audit_ok,
    }, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
