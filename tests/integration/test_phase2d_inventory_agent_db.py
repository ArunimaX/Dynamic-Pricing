"""PostgreSQL E2E integration tests for Phase 2D Inventory Allocation Agent."""
from datetime import date
from decimal import Decimal
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from agents.inventory.graph import run_allocation_agent
from api.main import create_app
from contracts.inventory_recommendations import DonorLocationState, RecipientDemandState
from infra import audit
from infra.db import get_engine
from infra.inventory_recommendation_store import (
    InventoryRecConflict,
    persist_agent_run,
    persist_recommendation,
)

pytestmark = pytest.mark.integration


def test_inventory_agent_e2e_persistence_approval_audit_and_no_stock_moved(seeded_db):
    eng = get_engine(seeded_db)
    # Seed authoritative donor stock evidence for WH-1 (F04 fail-closed requires it)
    with eng.begin() as conn:
        conn.execute(text("""
            INSERT INTO core.store (store_id, name, region, format, source, world_version)
            VALUES ('WH-1', 'Warehouse 1 Test', 'Central', 'WH', 'test', 'w1-44d77103e6')
            ON CONFLICT (store_id) DO NOTHING
        """))
        conn.execute(text("""
            INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version)
            VALUES ('SNK-004', 'WH-1', '2026-11-29', 60, 'test', 'w1-44d77103e6')
            ON CONFLICT (sku, store_id, snapshot_date) DO UPDATE SET on_hand = 60
        """))
        stock_before = int(conn.execute(text("SELECT SUM(on_hand) FROM facts.stock_snapshot")).scalar_one())

    try:
        donor = DonorLocationState(
            location_id="WH-1", physical_stock=60, reserved_stock=10, safety_stock=10,
            transfer_cost_per_unit_low=Decimal("0.12"), transfer_cost_per_unit_high=Decimal("0.32"),
        )
        north = RecipientDemandState(
            location_id="ST-N01", physical_stock=120, reserved_stock=20,
            safety_stock=10, scenario_demand=125, unit_contribution_margin=Decimal("0.80"),
        )
        st = run_allocation_agent(
            sku="SNK-004", world_version="w1-44d77103e6", origin_date=date(2026, 11, 29),
            donors=[donor], recipients=[north], case_pack_qty=10,
        )
        rec = st["recommendations"][0]
        ikey = f"inv-e2e-{rec.recommendation_id}"

        with eng.begin() as conn:
            persist_agent_run(
                conn, run_id=st["run_id"], agent_version=rec.agent_version,
                world_version=rec.world_version, scenario_id=rec.scenario_id,
                origin_date=rec.origin_date, status="COMPLETED",
                opportunity_count=1, recommendation_count=1, policy_version=rec.policy_version,
            )
            out1, rid1 = persist_recommendation(conn, rec, idempotency_key=ikey)
            assert out1 == "CREATED" and rid1 == rec.recommendation_id

            # Exact replay harmless
            out2, rid2 = persist_recommendation(conn, rec, idempotency_key=ikey)
            assert out2 == "EXACT_REPLAY" and rid2 == rec.recommendation_id

            # Conflicting replay rejected
            bad = rec.model_copy(update={"recommendation_id": uuid4(), "proposed_qty": 99})
            with pytest.raises(InventoryRecConflict):
                persist_recommendation(conn, bad, idempotency_key=ikey)

        # AUTH_MODE=deny blocks access with 403
        deny = TestClient(create_app(seeded_db, auth_mode="deny"))
        assert deny.get("/api/inventory/recommendations").status_code == 403

        # Demo mode fetch + approve
        client = TestClient(create_app(seeded_db, auth_mode="demo"))
        hdr = {"X-UC4-Demo-Principal": "demo.pricing.manager"}
        r_list = client.get("/api/inventory/recommendations?status=PENDING", headers=hdr)
        assert r_list.status_code == 200 and r_list.json()["data_classification"] == "ESTIMATE"

        r_det = client.get(f"/api/inventory/recommendations/{rec.recommendation_id}", headers=hdr)
        assert r_det.status_code == 200
        chk = r_det.json()["content_checksum"]

        # Wrong checksum rejected with 409
        r_bad = client.post(
            f"/api/inventory/recommendations/{rec.recommendation_id}/approve",
            headers=hdr,
            json={"reason": "Bad checksum", "shown_checksum": "0" * 64},
        )
        assert r_bad.status_code == 409

        # Valid approval records decision with DISABLED_NO_STOCK_MOVED
        r_ok = client.post(
            f"/api/inventory/recommendations/{rec.recommendation_id}/approve",
            headers=hdr,
            json={"reason": "Approved INV-S5 transfer estimate", "shown_checksum": chk, "acknowledge_unvalidated_assumptions": True},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["outcome"] == "APPROVED"
        assert r_ok.json()["execution_status"] == "DISABLED_NO_STOCK_MOVED"

        # Duplicate approval blocked with 409
        r_dup = client.post(
            f"/api/inventory/recommendations/{rec.recommendation_id}/approve",
            headers=hdr,
            json={"reason": "Second attempt", "shown_checksum": chk, "acknowledge_unvalidated_assumptions": True},
        )
        assert r_dup.status_code == 409

        # Stock balances unchanged & audit chain valid
        with eng.connect() as conn:
            assert int(conn.execute(text("SELECT SUM(on_hand) FROM facts.stock_snapshot")).scalar_one()) == stock_before
            assert audit.verify_chain(conn)["valid"] is True
            ev_cnt = conn.execute(text(
                "SELECT COUNT(*) FROM events.outbox WHERE event_type IN ('inventory.recommendation.created.v1', 'inventory.recommendation.decided.v1')"
            )).scalar_one()
            assert ev_cnt >= 2
    finally:
        with eng.begin() as conn:
            conn.execute(text("DELETE FROM facts.stock_snapshot WHERE store_id = 'WH-1'"))
            conn.execute(text("DELETE FROM core.store WHERE store_id = 'WH-1'"))

    # Summary endpoint works
    r_sum = client.get("/api/inventory/summary", headers=hdr)
    assert r_sum.status_code == 200
    assert r_sum.json()["active_committed_units"] >= 40


def test_r08_concurrent_donor_approvals_never_oversubscribe(seeded_db):
    """Donor spare = 50; Rec A = 40, Rec B = 30 -> simultaneously approved -> exactly 1 succeeds!"""
    from concurrent.futures import ThreadPoolExecutor
    from infra.inventory_recommendation_store import decide_recommendation

    eng = get_engine(seeded_db)
    sku = f"CONC-{uuid4().hex[:6]}"
    donor = DonorLocationState(location_id="WH-CONC", physical_stock=60, safety_stock=10)
    r_a = RecipientDemandState(location_id="ST-A", physical_stock=0, scenario_demand=40)
    r_b = RecipientDemandState(location_id="ST-B", physical_stock=0, scenario_demand=30)

    st_a = run_allocation_agent(sku=sku, world_version="w1-44d77103e6", origin_date=date(2026, 11, 29), donors=[donor], recipients=[r_a], case_pack_qty=10)
    st_b = run_allocation_agent(sku=sku, world_version="w1-44d77103e6", origin_date=date(2026, 11, 29), donors=[donor], recipients=[r_b], case_pack_qty=10)
    rec_a = st_a["recommendations"][0]
    rec_b = st_b["recommendations"][0]

    with eng.begin() as conn:
        for st, rec in ((st_a, rec_a), (st_b, rec_b)):
            persist_agent_run(
                conn, run_id=st["run_id"], agent_version=rec.agent_version,
                world_version=rec.world_version, scenario_id=rec.scenario_id,
                origin_date=rec.origin_date, status="COMPLETED",
                opportunity_count=1, recommendation_count=1, policy_version=rec.policy_version,
            )
            persist_recommendation(conn, rec, idempotency_key=f"conc-{rec.recommendation_id}")

    def _try_approve(rec):
        try:
            decide_recommendation(
                eng, recommendation_id=rec.recommendation_id, outcome="APPROVED",
                actor_id="demo.pricing.manager", actor_role="pricing_manager",
                reason="Concurrent donor allocation test",
                shown_checksum=rec.content_checksum,
                acknowledge_unvalidated_assumptions=True,
                donor_available_qty=50,
            )
            return "APPROVED"
        except InventoryRecConflict:
            return "CONFLICT"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(_try_approve, [rec_a, rec_b]))

    assert outcomes.count("APPROVED") == 1
    assert outcomes.count("CONFLICT") == 1

    with eng.connect() as conn:
        total_committed = int(conn.execute(text("""
            SELECT COALESCE(SUM(committed_qty), 0)
            FROM inventory.planning_commitment
            WHERE sku = :sku AND source_location_id = 'WH-CONC' AND status = 'ACTIVE'
        """), {"sku": sku}).scalar_one())
    assert total_committed <= 50
