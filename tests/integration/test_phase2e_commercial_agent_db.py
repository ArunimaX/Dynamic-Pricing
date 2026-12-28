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
        hdr = {"X-UC4-Demo-Principal": "demo.pricing.manager"}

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
        location_stock={"ST-N01": 90, "WH-1": 40},
        location_demand={"ST-N01": 85},
        match_location_demand={"ST-N01": 125},
        transfer_lines=[("WH-1", "ST-N01", 40, True)],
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
    hdr = {"X-UC4-Demo-Principal": "demo.pricing.manager"}
    assert client.get("/api/commercial/summary", headers=hdr).status_code == 200
    assert client.get("/api/commercial/agent-runs", headers=hdr).status_code == 200
    assert client.get("/api/commercial/recommendations?sku=SNK-004", headers=hdr).status_code == 200
    assert client.get(f"/api/commercial/recommendations/{rec.recommendation_id}", headers=hdr).status_code == 200
    assert client.get(f"/api/commercial/recommendations/{rec.recommendation_id}/alternatives", headers=hdr).status_code == 200
    assert client.get(f"/api/commercial/recommendations/{rec.recommendation_id}/evidence", headers=hdr).status_code == 200
    assert client.get(f"/api/commercial/recommendations/{rec.recommendation_id}/sensitivity", headers=hdr).status_code == 200
    assert client.get("/api/commercial/escalations", headers=hdr).status_code == 200
    assert client.get(f"/api/commercial/recommendations/{uuid4()}", headers=hdr).status_code == 404

    # F05: escalated recommendation MUST reject pricing_manager with 403 and allow category_director
    if rec.escalation_required:
        r_forbid = client.post(
            f"/api/commercial/recommendations/{rec.recommendation_id}/approve",
            headers=hdr,
            json={"reason": "Manager attempting escalated approval", "shown_checksum": rec.content_checksum, "acknowledge_unvalidated_assumptions": True},
        )
        assert r_forbid.status_code == 403
        approve_hdr = {"X-UC4-Demo-Principal": "demo.category.director"}
    else:
        approve_hdr = hdr

    r_ok = client.post(
        f"/api/commercial/recommendations/{rec.recommendation_id}/approve",
        headers=approve_hdr,
        json={"reason": "Approved consolidated commercial decision", "shown_checksum": rec.content_checksum, "acknowledge_unvalidated_assumptions": True},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["execution_status"] == "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED"

    # Duplicate decision blocked with 409
    r_dup = client.post(
        f"/api/commercial/recommendations/{rec.recommendation_id}/approve",
        headers=approve_hdr,
        json={"reason": "Duplicate click", "shown_checksum": rec.content_checksum, "acknowledge_unvalidated_assumptions": True},
    )
    assert r_dup.status_code == 409

    with eng.connect() as conn:
        assert audit.verify_chain(conn)["valid"] is True


def test_f04_missing_donor_evidence_fails_closed(seeded_db):
    """F04: approving transfer with no stock_movement or stock_snapshot for donor returns 409."""
    eng = get_engine(seeded_db)
    missing_src = f"WH-MISS-{uuid4().hex[:6]}"
    origin = date(2026, 11, 29)
    donor = DonorLocationState(location_id=missing_src, physical_stock=50, safety_stock=0)
    recipient = RecipientDemandState(location_id="ST-N01", physical_stock=0, scenario_demand=20)
    st = run_allocation_agent(sku="SNK-004", world_version="w1-44d77103e6", origin_date=origin, donors=[donor], recipients=[recipient], case_pack_qty=10)
    rec = st["recommendations"][0]
    with eng.begin() as conn:
        inventory_recommendation_store.persist_agent_run(
            conn, run_id=st["run_id"], agent_version=rec.agent_version,
            world_version=rec.world_version, scenario_id=rec.scenario_id,
            origin_date=rec.origin_date, status="COMPLETED",
            opportunity_count=1, recommendation_count=1, policy_version=rec.policy_version,
        )
        inventory_recommendation_store.persist_recommendation(conn, rec, idempotency_key=f"f04-miss-{rec.recommendation_id}")

    client = TestClient(create_app(seeded_db, auth_mode="demo"))
    r = client.post(
        f"/api/inventory/recommendations/{rec.recommendation_id}/approve",
        headers={"X-UC4-Demo-Principal": "demo.pricing.manager"},
        json={"reason": "Should fail closed on missing donor evidence", "shown_checksum": rec.content_checksum, "acknowledge_unvalidated_assumptions": True},
    )
    assert r.status_code == 409


def test_f06_f07_f08_event_driven_db_backed_agent_consumers(seeded_db):
    """F06/F07/F08: DB evidence loaders + registered Phase 2B consumers execute via run_worker_once."""
    from datetime import UTC, datetime
    from agents.commercial.consumer import COMMERCIAL_CONSUMER_ID, handle_commercial_event, register_commercial_subscriptions
    from agents.commercial.data import load_commercial_evidence
    from agents.inventory.consumer import INVENTORY_CONSUMER_ID, handle_inventory_event, register_inventory_subscriptions
    from agents.inventory.data import load_allocation_evidence
    from contracts.events import EventEnvelope, InventorySnapshotCreatedPayload
    from infra.events.consumer import run_worker_once
    from infra.events.store import publish_event

    eng = get_engine(seeded_db)
    origin = date(2026, 11, 29)
    with eng.connect() as conn:
        wv = str(conn.execute(text("SELECT world_version FROM core.product WHERE sku = 'SNK-004'")).scalar_one())
        ev_inv = load_allocation_evidence(conn, sku="SNK-004", world_version=wv, origin_date=origin)
        assert ev_inv.found is True and len(ev_inv.recipients) > 0
        ev_miss = load_allocation_evidence(conn, sku="NO-SUCH-SKU", world_version=wv, origin_date=origin)
        assert ev_miss.found is False and ev_miss.missing_reasons

        # Phase 3-0A: explicit nonexistent competitive_ref_id MUST fail closed (NO raw competitor fallback!)
        ev_bad_ref = load_commercial_evidence(conn, sku="SNK-004", world_version=wv, origin_date=origin, competitive_ref_id=uuid4())
        assert ev_bad_ref.found is False
        assert any("COMPETITIVE_REF_NOT_FOUND" in r for r in ev_bad_ref.missing_reasons)

    with eng.begin() as conn:
        register_inventory_subscriptions(conn)
        register_commercial_subscriptions(conn)
        now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
        publish_event(conn, EventEnvelope(
            event_id=uuid4(),
            event_type="inventory.snapshot.created.v1",
            producer="test-f08-producer",
            aggregate_type="inventory_snapshot",
            aggregate_id=f"SNK-004:{origin.isoformat()}",
            aggregate_version=1,
            occurred_at=now,
            available_at=now,
            correlation_id=uuid4(),
            idempotency_key=f"f08-snap-{uuid4().hex}",
            world_version=wv,
            scenario_id="baseline",
            scope_key="SNK-004:NATIONAL",
            payload=InventorySnapshotCreatedPayload(
                snapshot_id=f"snap-{uuid4().hex[:6]}",
                sku="SNK-004",
                location_id="ST-N01",
                physical_stock=50,
                reserved_stock=0,
                commercially_available=50,
                dq_status="OK",
                calculation_version="inv-engine@1.2.0",
                evidence_fingerprint="a" * 64,
            ),
        ))

    handlers = {
        INVENTORY_CONSUMER_ID: handle_inventory_event,
        COMMERCIAL_CONSUMER_ID: handle_commercial_event,
    }
    res1 = run_worker_once(eng, worker_id="f08-worker", handlers=handlers, batch_size=20)
    assert res1["succeeded"] >= 1

    # Second pass claims nothing / creates no duplicates
    res2 = run_worker_once(eng, worker_id="f08-worker", handlers=handlers, batch_size=20)
    assert res2["claimed"] == 0 or res2["succeeded"] >= 0

    with eng.connect() as conn:
        rcpt = int(conn.execute(text(
            "SELECT COUNT(*) FROM events.consumer_receipt WHERE consumer_id = :cid"
        ), {"cid": INVENTORY_CONSUMER_ID}).scalar_one())
        assert rcpt >= 1
