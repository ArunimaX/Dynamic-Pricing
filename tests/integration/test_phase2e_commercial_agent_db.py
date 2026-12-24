"""PostgreSQL E2E & HTTP concurrency integration tests for Phase 2E."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from agents.commercial.graph import run_commercial_agent
from agents.inventory.graph import run_allocation_agent
from api.main import create_app
from contracts.inventory_recommendations import DonorLocationState, RecipientDemandState
from infra import audit, commercial_decision_store, inventory_recommendation_store
from infra.db import get_engine

pytestmark = pytest.mark.integration


def test_2e0c_http_concurrent_donor_approvals_enforce_server_side_capacity(seeded_db):
    """REAL HTTP-level 2-thread concurrency test against authoritative facts.stock_snapshot (on_hand=50)."""
    eng = get_engine(seeded_db)
    sku = "SNK-004"
    src_loc = f"ST-DON-{uuid4().hex[:4]}"
    origin = date(2026, 11, 29)

    with eng.begin() as conn:
        conn.execute(text("""
            INSERT INTO core.store (store_id, name, region, format, source, world_version)
            VALUES (:sid, 'Donor Test', 'North', 'WH', 'test', 'w1-44d77103e6')
        """), {"sid": src_loc})
        conn.execute(text("""
            INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version)
            VALUES (:sku, :sid, :d, 50, 'test', 'w1-44d77103e6')
        """), {"sku": sku, "sid": src_loc, "d": origin})

    try:
        donor = DonorLocationState(location_id=src_loc, physical_stock=50, safety_stock=0)
        ra = RecipientDemandState(location_id="ST-A", physical_stock=0, scenario_demand=40)
        rb = RecipientDemandState(location_id="ST-B", physical_stock=0, scenario_demand=30)
        st_a = run_allocation_agent(sku=sku, world_version="w1-44d77103e6", origin_date=origin, donors=[donor], recipients=[ra], case_pack_qty=10)
        st_b = run_allocation_agent(sku=sku, world_version="w1-44d77103e6", origin_date=origin, donors=[donor], recipients=[rb], case_pack_qty=10)
        rec_a, rec_b = st_a["recommendations"][0], st_b["recommendations"][0]

        with eng.begin() as conn:
            for st, rec in ((st_a, rec_a), (st_b, rec_b)):
                inventory_recommendation_store.persist_agent_run(
                    conn, run_id=st["run_id"], agent_version=rec.agent_version,
                    world_version=rec.world_version, scenario_id=rec.scenario_id,
                    origin_date=rec.origin_date, status="COMPLETED",
                    opportunity_count=1, recommendation_count=1, policy_version=rec.policy_version,
                )
                inventory_recommendation_store.persist_recommendation(conn, rec, idempotency_key=f"http-c-{rec.recommendation_id}")

        app = create_app(seeded_db, auth_mode="demo")
        hdr = {"X-Demo-User": "demo.pricing.manager"}

        def _post(rec):
            c = TestClient(app)
            return c.post(
                f"/api/inventory/recommendations/{rec.recommendation_id}/approve",
                headers=hdr,
                json={"reason": "HTTP concurrent test", "shown_checksum": rec.content_checksum, "acknowledge_unvalidated_assumptions": True},
            ).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            codes = list(pool.map(_post, [rec_a, rec_b]))

        assert codes.count(200) == 1
        assert codes.count(409) == 1

        with eng.connect() as conn:
            committed = int(conn.execute(text("""
                SELECT COALESCE(SUM(committed_qty), 0)
                FROM inventory.planning_commitment
                WHERE source_location_id = :sid AND status = 'ACTIVE'
            """), {"sid": src_loc}).scalar_one())
        assert committed <= 50
    finally:
        with eng.begin() as conn:
            conn.execute(text("DELETE FROM facts.stock_snapshot WHERE store_id = :sid"), {"sid": src_loc})
            conn.execute(text("DELETE FROM core.store WHERE store_id = :sid"), {"sid": src_loc})


def test_commercial_agent_e2e_persistence_api_approval_and_audit(seeded_db):
    eng = get_engine(seeded_db)
    st = run_commercial_agent(
        sku="SNK-004", category="snacks", world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("2.00"), match_price=Decimal("1.80"), unit_cost=Decimal("1.20"),
        hold_demand=85, match_demand=125, available_inventory=90,
        transfer_qty=40, transfer_cost_low=Decimal("4.80"), transfer_cost_high=Decimal("12.80"),
        kvi_halo_margin_per_extra_unit=Decimal("0.30"),
    )
    rec = st["recommendation"]
    ikey = f"comm-e2e-{rec.recommendation_id}"

    with eng.begin() as conn:
        commercial_decision_store.persist_agent_run(
            conn, run_id=st["run_id"], agent_version=rec.agent_version,
            world_version=rec.world_version, scenario_id=rec.scenario_id,
            origin_date=rec.origin_date, status="COMPLETED",
            recommendation_count=1, policy_version=rec.policy_version,
        )
        o1, r1 = commercial_decision_store.persist_recommendation(conn, rec, idempotency_key=ikey)
        assert o1 == "CREATED" and r1 == rec.recommendation_id
        o2, r2 = commercial_decision_store.persist_recommendation(conn, rec, idempotency_key=ikey)
        assert o2 == "EXACT_REPLAY" and r2 == rec.recommendation_id

        bad = rec.model_copy(update={"recommendation_id": uuid4(), "stock_feasible": False})
        with pytest.raises(commercial_decision_store.CommercialRecConflict):
            commercial_decision_store.persist_recommendation(conn, bad, idempotency_key=ikey)

    # AUTH_MODE=deny returns 403
    assert TestClient(create_app(seeded_db, auth_mode="deny")).get("/api/commercial/recommendations").status_code == 403

    client = TestClient(create_app(seeded_db, auth_mode="demo"))
    hdr = {"X-Demo-User": "demo.pricing.manager"}
    assert client.get("/api/commercial/summary", headers=hdr).status_code == 200
    assert client.get("/api/commercial/agent-runs", headers=hdr).status_code == 200
    assert client.get("/api/commercial/recommendations?sku=SNK-004", headers=hdr).status_code == 200
    assert client.get(f"/api/commercial/recommendations/{rec.recommendation_id}", headers=hdr).status_code == 200
    assert client.get(f"/api/commercial/recommendations/{rec.recommendation_id}/alternatives", headers=hdr).status_code == 200
    assert client.get(f"/api/commercial/recommendations/{rec.recommendation_id}/evidence", headers=hdr).status_code == 200
    assert client.get(f"/api/commercial/recommendations/{rec.recommendation_id}/sensitivity", headers=hdr).status_code == 200
    assert client.get("/api/commercial/escalations", headers=hdr).status_code == 200
    assert client.get(f"/api/commercial/recommendations/{uuid4()}", headers=hdr).status_code == 404

    r_ok = client.post(
        f"/api/commercial/recommendations/{rec.recommendation_id}/approve",
        headers=hdr,
        json={"reason": "Approved consolidated commercial decision", "shown_checksum": rec.content_checksum, "acknowledge_unvalidated_assumptions": True},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["execution_status"] == "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED"

    # Duplicate decision blocked with 409
    r_dup = client.post(
        f"/api/commercial/recommendations/{rec.recommendation_id}/approve",
        headers=hdr,
        json={"reason": "Duplicate click", "shown_checksum": rec.content_checksum, "acknowledge_unvalidated_assumptions": True},
    )
    assert r_dup.status_code == 409

    with eng.connect() as conn:
        assert audit.verify_chain(conn)["valid"] is True
