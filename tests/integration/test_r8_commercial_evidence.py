"""Boundary regressions for PostgreSQL evidence used in commercial reviews."""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text

from agents.commercial.data import _resolve_location_stock_and_holds, load_commercial_evidence
from agents.commercial.graph import run_commercial_agent
from infra import commercial_decision_store as store
from infra.db import get_engine

pytestmark = pytest.mark.integration
DAY = date(2026, 11, 29)
WORLD = "w1-44d77103e6"


def test_reservation_availability_and_expiry_at_business_cutoff(seeded_db):
    loc = "R8-" + uuid4().hex[:10]
    when = datetime(2026, 11, 29, 12, tzinfo=UTC)
    tomorrow = when + timedelta(days=1)
    with get_engine(seeded_db).connect() as conn:
        conn.execute(text("""
            INSERT INTO inventory.location(location_id,name,location_type,region,source,world_version)
            VALUES (:loc,'R8','WAREHOUSE','TEST','test',:wv)
        """), {"loc": loc, "wv": WORLD})
        for qty, available, expiry in (
            (5, when, None), (11, tomorrow, None), (22, when, when + timedelta(hours=1))
        ):
            conn.execute(text("""
                INSERT INTO inventory.reservation (
                    reservation_id,idempotency_key,sku,location_id,quantity,created_at,
                    available_at,expires_at,purpose,source_ref,status,source_system,world_version
                ) VALUES (
                    :id,:key,'SNK-004',:loc,:qty,:start,:available,:expiry,
                    'R8','R8','ACTIVE','test',:wv
                )
            """), dict(id=uuid4(), key=str(uuid4()), loc=loc, qty=qty, start=when,
                       available=available, expiry=expiry, wv=WORLD))
        _, reserved, _, _ = _resolve_location_stock_and_holds(
            conn, sku="SNK-004", location_id=loc, world_version=WORLD,
            scenario_id="baseline", origin_date=DAY,
        )
        assert reserved == 5
        from agents.inventory.data import _resolve_location_stock
        _, held = _resolve_location_stock(
            conn, sku="SNK-004", location_id=loc, world_version=WORLD,
            scenario_id="baseline", origin_date=DAY,
        )
        assert held == 5


def test_cost_cannot_be_applied_before_contract_date(seeded_db):
    sc = "r8-" + uuid4().hex
    eid = uuid4()
    with get_engine(seeded_db).connect() as conn:
        conn.execute(text("""
            INSERT INTO commodity.instrument(commodity_id,name,category,canonical_unit,quote_currency,source_id,valid_from)
            VALUES (:sc,'R8','test','kg','GBP','test',:day)
        """), dict(sc=sc, day=DAY))
        conn.execute(text("""
            INSERT INTO commodity.cost_estimate(
                estimate_id,sku,commodity_id,world_version,scenario_id,as_of_date,
                previous_unit_cost,projected_unit_cost,raw_material_saving_per_unit,
                effective_saving_per_unit,earliest_applicable_date,supplier_pass_through,
                cost_status,evidence_fingerprint
            ) VALUES (:eid,'SNK-004',:sc,:wv,:sc,:day,1.00,0.80,0.20,0.20,:next_day,
                      1,'ESTIMATE',repeat('a',64))
        """), dict(eid=eid, sc=sc, wv=WORLD, day=DAY, next_day=DAY + timedelta(days=1)))
        params = dict(sku="SNK-004", world_version=WORLD, scenario_id=sc, origin_date=DAY)
        assert load_commercial_evidence(conn, **params).commodity_ref_id is None
        early = load_commercial_evidence(conn, **params, commodity_ref_id=eid)
        assert early.found is False and early.projected_unit_cost is None
        params["origin_date"] += timedelta(days=1)
        assert load_commercial_evidence(conn, **params).commodity_ref_id == eid


def test_same_checksum_cannot_mask_changed_net_or_review_risk(seeded_db):
    rec = run_commercial_agent(
        sku="SNK-004", category="snacks", world_version=WORLD,
        scenario_id="r8-" + uuid4().hex, origin_date=DAY, current_price=Decimal("10"),
        match_price=Decimal("10"), unit_cost=Decimal("6"), hold_demand=50,
        match_demand=50, available_inventory=100,
    )["recommendation"]
    with get_engine(seeded_db).connect() as conn:
        store.persist_agent_run(
            conn, run_id=rec.run_id, agent_version=rec.agent_version, world_version=WORLD,
            scenario_id=rec.scenario_id, origin_date=DAY, status="COMPLETED",
            recommendation_count=1, policy_version=rec.policy_version,
        )
        options = dict(idempotency_key=rec.scenario_id, publish_outbox=False)
        store.persist_recommendation(conn, rec, **options)
        assert store.persist_recommendation(conn, rec, **options)[0] == "EXACT_REPLAY"
        for update in ({"net_contribution_low": Decimal("99")}, {"assumption_sensitive": True}):
            with pytest.raises(store.CommercialRecConflict):
                store.persist_recommendation(conn, rec.model_copy(update=update), **options)


def test_oil_manager_cannot_decide_snack_recommendation(seeded_db):
    from fastapi.testclient import TestClient
    from api.main import create_app
    from infra.auth import DEMO_HEADER

    rec = run_commercial_agent(
        sku="SNK-004", category="snacks", world_version=WORLD,
        scenario_id="scope-" + uuid4().hex, origin_date=DAY, current_price=Decimal("10"),
        match_price=Decimal("10"), unit_cost=Decimal("6"), hold_demand=50,
        match_demand=50, available_inventory=100,
    )["recommendation"]
    eng = get_engine(seeded_db)
    with eng.begin() as conn:
        store.persist_agent_run(
            conn, run_id=rec.run_id, agent_version=rec.agent_version, world_version=WORLD,
            scenario_id=rec.scenario_id, origin_date=DAY, status="COMPLETED",
            recommendation_count=1, policy_version=rec.policy_version,
        )
        store.persist_recommendation(conn, rec, idempotency_key=rec.scenario_id, publish_outbox=False)
    with TestClient(create_app(seeded_db, auth_mode="demo")) as client:
        for action in ["approve", "reject"]:
            response = client.post(
                f"/api/commercial/recommendations/{rec.recommendation_id}/{action}",
                headers={DEMO_HEADER: "demo.oils.manager"},
                json={"reason": "Wrong category", "shown_checksum": rec.content_checksum},
            )
            assert response.status_code == 403
    with eng.connect() as conn:
        assert conn.execute(text(
            "SELECT status FROM commercial.recommendation WHERE recommendation_id=:id"
        ), {"id": rec.recommendation_id}).scalar_one() == "PENDING"
