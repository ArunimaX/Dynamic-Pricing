"""Phase 3-R7 PostgreSQL integration tests: target-date forecast window, empty snapshot fail-closed,
assumption-sensitive 422->200, policy drift 409, controlled-barrier concurrency, and genuine facts-driven loopback HTTP."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import json
import threading
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from agents.commercial.data import evidence_to_commercial_kwargs, load_commercial_evidence, resolve_eligible_forecast_window
from agents.commercial.graph import run_commercial_agent
from api.main import create_app
from contracts.commercial_decisions import CommercialActionType
from contracts.forecasting import ForecastStatus, ForecastStep, ForecastTargetType, SeriesForecastResult
from infra import audit, commercial_decision_store, forecast_store
from infra.db import get_engine
from scripts.run_four_agent_acceptance import run_facts_driven_four_agent_acceptance

pytestmark = pytest.mark.integration


def _fc_steps(sku: str, store_id: str, wv: str, sc: str, origin: date, step_range: range, per_day: Decimal, model_id: str):
    steps = tuple(
        ForecastStep(
            horizon_step=h,
            target_date=origin + timedelta(days=h),
            point_forecast=per_day,
            status=ForecastStatus.ESTIMATE,
        )
        for h in step_range
    )
    return SeriesForecastResult(
        world_version=wv, scenario_id=sc, sku=sku, store_id=store_id,
        origin_date=origin, target_type=ForecastTargetType.OBSERVED_SALES,
        model_id=model_id, model_version="r7@1.0.0", status=ForecastStatus.ESTIMATE,
        steps=steps,
    )


def test_r7_target_date_forecast_window_steps_1_7_vs_2_8_and_future_cutoff(seeded_db):
    eng = get_engine(seeded_db)
    sku = "SNK-004"
    sc = f"r7win-{uuid4().hex[:6]}"
    target_origin = date(2026, 11, 29)
    prev_origin = date(2026, 11, 28)

    conn = eng.connect()
    tx = conn.begin()
    try:
        wv = str(conn.execute(text("SELECT world_version FROM core.product WHERE sku = :sku"), {"sku": sku}).scalar_one())
        store_id = str(conn.execute(text("SELECT store_id FROM core.store WHERE world_version = :wv ORDER BY store_id LIMIT 1"), {"wv": wv}).scalar_one())

        # Case 1: 2026-11-28 run with steps 1..7 -> covers 2026-11-29..2026-12-05 -> MISSES 2026-12-06 (only 6/7 target dates!)
        forecast_store.persist_forecast_run(
            conn, run_id=uuid4(), idempotency_key=f"r7-s17-{sc}",
            results=[_fc_steps(sku, store_id, wv, sc, prev_origin, range(1, 8), Decimal("10"), "s17")],
            feature_fingerprint="1" * 64, evidence_fingerprint="1" * 64,
            knowledge_cutoff=datetime(2026, 11, 28, 12, 0, tzinfo=UTC), publish_outbox=False,
        )
        rid1, totals1, dates1, dups1 = resolve_eligible_forecast_window(
            conn, world_version=wv, scenario_id=sc, sku=sku,
            origin_date=target_origin, location_scope=store_id,
        )
        assert rid1 is not None
        assert dates1[store_id] == 6  # Missing 2026-12-06!
        assert not dups1

        # Case 2: 2026-11-28 run with steps 2..8 -> covers EXACTLY 2026-11-30..2026-12-06 (7/7 distinct target dates!)
        sc2 = f"{sc}-28"
        forecast_store.persist_forecast_run(
            conn, run_id=uuid4(), idempotency_key=f"r7-s28-{sc2}",
            results=[_fc_steps(sku, store_id, wv, sc2, prev_origin, range(2, 9), Decimal("10"), "s28")],
            feature_fingerprint="2" * 64, evidence_fingerprint="2" * 64,
            knowledge_cutoff=datetime(2026, 11, 28, 14, 0, tzinfo=UTC), publish_outbox=False,
        )
        rid2, totals2, dates2, dups2 = resolve_eligible_forecast_window(
            conn, world_version=wv, scenario_id=sc2, sku=sku,
            origin_date=target_origin, location_scope=store_id,
        )
        assert rid2 is not None
        assert dates2[store_id] == 7
        assert totals2[store_id] == Decimal("70")
        assert not dups2

        # Case 3: future knowledge_cutoff (> 2026-11-29 23:59:59Z) MUST NOT be selected!
        sc3 = f"{sc}-fut"
        forecast_store.persist_forecast_run(
            conn, run_id=uuid4(), idempotency_key=f"r7-fut-{sc3}",
            results=[_fc_steps(sku, store_id, wv, sc3, prev_origin, range(2, 9), Decimal("99"), "fut")],
            feature_fingerprint="3" * 64, evidence_fingerprint="3" * 64,
            knowledge_cutoff=datetime(2026, 12, 1, 0, 0, tzinfo=UTC), publish_outbox=False,
        )
        rid3, _, _, _ = resolve_eligible_forecast_window(
            conn, world_version=wv, scenario_id=sc3, sku=sku,
            origin_date=target_origin, location_scope=store_id,
        )
        assert rid3 is None

        # Inventory must use the same calendar window as Commercial.
        from agents.inventory.data import _resolve_trailing_demand
        def demand(scenario):
            return _resolve_trailing_demand(
                conn, sku=sku, store_id=store_id, world_version=wv,
                scenario_id=scenario, origin_date=target_origin,
            )
        assert demand(sc2) == 70
        # Remove history inside the fixture rollback to distinguish partial
        # forecasts and future runs from a valid seven-day fallback.
        conn.execute(text("""
            DELETE FROM facts.sales_daily WHERE sku=:sku AND store_id=:sid
              AND world_version=:wv AND sales_date=:day
        """), {"sku": sku, "sid": store_id, "wv": wv, "day": target_origin})
        assert demand(sc) is None
        assert demand(sc3) is None
    finally:
        tx.rollback()
        conn.close()


def test_r7_migrated_empty_snapshot_and_policy_drift_fail_closed_409(seeded_db):
    eng = get_engine(seeded_db)
    as_of = date(2026, 11, 29)
    st = run_commercial_agent(
        sku="SNK-004", category="snacks", world_version="w1-44d77103e6",
        scenario_id=f"r7empty-{uuid4().hex[:6]}", origin_date=as_of,
        current_price=Decimal("10.00"), match_price=Decimal("10.00"), unit_cost=Decimal("6.00"),
        hold_demand=50, match_demand=50, available_inventory=100,
    )
    rec = st["recommendation"]
    rec_empty = rec.model_copy(update={"evidence_snapshot": {}})
    rec_drift = rec.model_copy(update={
        "recommendation_id": uuid4(),
        "evidence_snapshot": {**rec.evidence_snapshot, "policy_file_sha256": "0" * 64},
    })
    with eng.begin() as conn:
        commercial_decision_store.persist_agent_run(
            conn, run_id=st["run_id"], agent_version=rec.agent_version,
            world_version=rec.world_version, scenario_id=rec.scenario_id,
            origin_date=as_of, status="COMPLETED", recommendation_count=2, policy_version=rec.policy_version,
        )
        commercial_decision_store.persist_recommendation(conn, rec_empty, idempotency_key=f"r7e-{rec_empty.recommendation_id}", publish_outbox=False)
        commercial_decision_store.persist_recommendation(conn, rec_drift, idempotency_key=f"r7p-{rec_drift.recommendation_id}", publish_outbox=False)

    client = TestClient(create_app(seeded_db, auth_mode="demo"))
    hdr = {"X-UC4-Demo-Principal": "demo.category.director"}

    r_empty = client.post(
        f"/api/commercial/recommendations/{rec_empty.recommendation_id}/approve",
        headers=hdr, json={"reason": "Should fail empty snapshot", "shown_checksum": rec_empty.content_checksum, "acknowledge_unvalidated_assumptions": True},
    )
    assert r_empty.status_code == 409
    assert r_empty.json()["detail"]["requires_regeneration"] is True
    assert "MISSING_EVIDENCE_SNAPSHOT" in r_empty.json()["detail"]["reason_codes"]

    r_drift = client.post(
        f"/api/commercial/recommendations/{rec_drift.recommendation_id}/approve",
        headers=hdr, json={"reason": "Should fail policy drift", "shown_checksum": rec_drift.content_checksum, "acknowledge_unvalidated_assumptions": True},
    )
    assert r_drift.status_code == 409
    assert r_drift.json()["detail"]["requires_regeneration"] is True
    assert "STALE_POLICY_DIGEST" in r_drift.json()["detail"]["reason_codes"]


def test_r7_assumption_sensitive_422_then_acknowledged_200(seeded_db):
    eng = get_engine(seeded_db)
    as_of = date(2026, 11, 29)
    st = run_commercial_agent(
        sku="SNK-004", category="snacks", world_version="w1-44d77103e6",
        scenario_id=f"r7ack-{uuid4().hex[:6]}", origin_date=as_of,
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
    assert rec.assumption_sensitive is True
    with eng.begin() as conn:
        commercial_decision_store.persist_agent_run(
            conn, run_id=st["run_id"], agent_version=rec.agent_version,
            world_version=rec.world_version, scenario_id=rec.scenario_id,
            origin_date=as_of, status="COMPLETED", recommendation_count=1, policy_version=rec.policy_version,
        )
        commercial_decision_store.persist_recommendation(conn, rec, idempotency_key=f"r7ack-{rec.recommendation_id}", publish_outbox=False)

    client = TestClient(create_app(seeded_db, auth_mode="demo"))
    hdr = {"X-UC4-Demo-Principal": "demo.category.director"}

    r_422 = client.post(
        f"/api/commercial/recommendations/{rec.recommendation_id}/approve",
        headers=hdr, json={"reason": "Missing risk acknowledgment", "shown_checksum": rec.content_checksum, "acknowledge_unvalidated_assumptions": False},
    )
    assert r_422.status_code == 422

    r_200 = client.post(
        f"/api/commercial/recommendations/{rec.recommendation_id}/approve",
        headers=hdr, json={"reason": "Authorized acknowledged retry", "shown_checksum": rec.content_checksum, "acknowledge_unvalidated_assumptions": True},
    )
    assert r_200.status_code == 200
    assert r_200.json()["execution_status"] == "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED"


def test_r7_competing_approvals_barrier_exactly_one_wins(seeded_db):
    eng = get_engine(seeded_db)
    as_of = date(2026, 11, 29)
    st = run_commercial_agent(
        sku="SNK-004", category="snacks", world_version="w1-44d77103e6",
        scenario_id=f"r7race-{uuid4().hex[:6]}", origin_date=as_of,
        current_price=Decimal("10.00"), match_price=Decimal("10.00"), unit_cost=Decimal("6.00"),
        hold_demand=50, match_demand=50, available_inventory=100,
    )
    rec = st["recommendation"]
    with eng.begin() as conn:
        commercial_decision_store.persist_agent_run(
            conn, run_id=st["run_id"], agent_version=rec.agent_version,
            world_version=rec.world_version, scenario_id=rec.scenario_id,
            origin_date=as_of, status="COMPLETED", recommendation_count=1, policy_version=rec.policy_version,
        )
        commercial_decision_store.persist_recommendation(conn, rec, idempotency_key=f"r7race-{rec.recommendation_id}", publish_outbox=False)

    barrier = threading.Barrier(2)
    app = create_app(seeded_db, auth_mode="demo")
    hdr = {"X-UC4-Demo-Principal": "demo.category.director"}

    def _compete(_idx: int) -> int:
        c = TestClient(app)
        barrier.wait(timeout=5)
        return c.post(
            f"/api/commercial/recommendations/{rec.recommendation_id}/approve",
            headers=hdr, json={"reason": f"Competing approval {_idx}", "shown_checksum": rec.content_checksum, "acknowledge_unvalidated_assumptions": True},
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(_compete, [1, 2]))

    assert sorted(statuses) == [200, 409]
    with eng.connect() as conn:
        app_cnt = int(conn.execute(text("SELECT COUNT(*) FROM commercial.approval WHERE recommendation_id = :id"), {"id": rec.recommendation_id}).scalar_one())
        evt_cnt = int(conn.execute(text("SELECT COUNT(*) FROM events.outbox WHERE aggregate_id = :aid AND event_type = 'commercial.recommendation.decided.v1'"), {"aid": str(rec.recommendation_id)}).scalar_one())
        assert app_cnt == 1
        assert evt_cnt == 1
        assert audit.verify_chain(conn)["valid"] is True


def test_r7_genuine_facts_driven_four_agent_and_loopback_http(seeded_db):
    out = run_facts_driven_four_agent_acceptance(db_url=seeded_db, as_of=date(2026, 11, 29), sku="SNK-004")
    assert out["mode"] == "GENUINE_FACTS_DRIVEN_PIPELINE"
    assert out["fresh_loopback_http_result"]["transport"] == "loopback_http_server"
    assert out["fresh_loopback_http_result"]["approve_status"] == 200
    assert out["fresh_loopback_http_result"]["stale_status"] == 409
    assert out["fresh_loopback_http_result"]["stale_body"]["detail"]["requires_regeneration"] is True
    assert out["physical_immutability"]["stock_unchanged"] is True
    assert out["physical_immutability"]["prices_unchanged"] is True
    assert out["physical_immutability"]["supplier_contracts_unchanged"] is True
    assert out["audit_chain_valid"] is True
