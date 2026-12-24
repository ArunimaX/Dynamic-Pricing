"""PostgreSQL + Event Outbox + FastAPI integration tests for Phase 2C-8."""
from datetime import UTC, date, datetime
from decimal import Decimal
import hashlib
from uuid import uuid4

from fastapi.testclient import TestClient
import numpy as np
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from api.main import create_app
from contracts.events import deserialize_payload
from contracts.forecasting import (
    CalibrationScope,
    ForecastStatus,
    ForecastStep,
    ForecastTargetType,
    ModelCardRecord,
    QuantileEstimate,
    SeriesForecastResult,
)
from engines.inventory_risk import assess_inventory_risk
from engines.replenishment import calculate_replenishment
from infra.db import get_engine
from infra.forecast_store import (
    ForecastConflictError,
    persist_forecast_run,
    persist_inventory_risk,
    persist_replenishment_estimate,
    save_model_version,
)

pytestmark = pytest.mark.integration

_FP_A = hashlib.sha256(b"feat-a").hexdigest()
_FP_B = hashlib.sha256(b"ev-b").hexdigest()
_FP_C = hashlib.sha256(b"ev-c").hexdigest()


def _sample_forecast_result(wv: str = "w1-44d77103e6") -> SeriesForecastResult:
    q = QuantileEstimate(
        p10=Decimal("8.0000"), p25=Decimal("9.0000"), p50=Decimal("10.0000"),
        p75=Decimal("11.0000"), p90=Decimal("12.0000"), p95=Decimal("13.0000"),
        calibration_scope=CalibrationScope.SERIES, calibration_samples=30,
    )
    return SeriesForecastResult(
        model_id="sba", model_version="forecast-intermittent@1.0.0",
        world_version=wv, scenario_id="baseline", sku="OIL-001", store_id="ST-N01",
        origin_date=date(2026, 11, 29), target_type=ForecastTargetType.OBSERVED_SALES,
        steps=(
            ForecastStep(horizon_step=1, target_date=date(2026, 11, 30), point_forecast=Decimal("10.0000"), quantiles=q),
            ForecastStep(horizon_step=2, target_date=date(2026, 12, 1), point_forecast=Decimal("10.5000"), quantiles=q),
        ),
        status=ForecastStatus.ESTIMATE,
    )


def test_forecast_persistence_replay_conflict_events_and_api(seeded_db):
    eng = get_engine(seeded_db)
    run_id = uuid4()
    ikey = f"test-fc-{run_id}"
    res = [_sample_forecast_result()]

    with eng.begin() as conn:
        save_model_version(conn, ModelCardRecord(
            model_id="sba", algorithm_version="forecast-intermittent@1.0.0",
            training_world="w1-44d77103e6", training_cutoff=date(2026, 11, 29),
            training_fingerprint=_FP_A, lifecycle_state="CHAMPION",
            selection_rationale="test baseline",
        ))
        outcome1, rid1 = persist_forecast_run(
            conn, run_id=run_id, idempotency_key=ikey, results=res,
            feature_fingerprint=_FP_A, evidence_fingerprint=_FP_B,
            knowledge_cutoff=datetime(2026, 11, 29, 23, 59, tzinfo=UTC),
        )
        assert outcome1 == "CREATED" and rid1 == run_id

        # Exact replay is harmless
        outcome2, rid2 = persist_forecast_run(
            conn, run_id=uuid4(), idempotency_key=ikey, results=res,
            feature_fingerprint=_FP_A, evidence_fingerprint=_FP_B,
        )
        assert outcome2 == "EXACT_REPLAY" and rid2 == run_id

        # Conflicting replay MUST raise ForecastConflictError (header mismatch)
        with pytest.raises(ForecastConflictError):
            persist_forecast_run(
                conn, run_id=uuid4(), idempotency_key=ikey, results=res,
                feature_fingerprint=_FP_A, evidence_fingerprint=_FP_C,
            )

        # Identical header & row count but changed numerical forecast value MUST conflict!
        changed_res = [res[0].model_copy(update={
            "steps": (
                res[0].steps[0].model_copy(update={"point_forecast": Decimal("99.0000")}),
                res[0].steps[1],
            )
        })]
        with pytest.raises(ForecastConflictError, match="daily_forecast values"):
            persist_forecast_run(
                conn, run_id=uuid4(), idempotency_key=ikey, results=changed_res,
                feature_fingerprint=_FP_A, evidence_fingerprint=_FP_B,
            )

        # Risk & replenishment persistence + atomic outbox events
        risk = assess_inventory_risk(
            world_version="w1-44d77103e6", sku="OIL-001", location_id="ST-N01",
            origin_date=date(2026, 11, 29), opening_physical_stock=15,
            daily_point_forecasts=np.full(14, 10.0), lead_time_days=3, review_horizon_days=14,
        )
        r_out, risk_id = persist_inventory_risk(conn, risk)
        assert r_out == "CREATED"
        r_replay, risk_id2 = persist_inventory_risk(conn, risk)
        assert r_replay == "EXACT_REPLAY" and risk_id2 == risk_id

        repl = calculate_replenishment(
            world_version="w1-44d77103e6", sku="OIL-001", location_id="ST-N01",
            origin_date=date(2026, 11, 29), lead_time_days=3,
            expected_lead_time_demand=Decimal("30"), inventory_position=15,
            order_up_to_level=Decimal("50"), case_pack_qty=10,
        )
        e_out, est_id = persist_replenishment_estimate(conn, repl)
        assert e_out == "CREATED"
        e_replay, est_id2 = persist_replenishment_estimate(conn, repl)
        assert e_replay == "EXACT_REPLAY" and est_id2 == est_id

        # Verify all 3 new event types exist and deserialize cleanly
        ev_rows = conn.execute(text("""
            SELECT event_type, schema_version, payload FROM events.outbox
            WHERE event_type IN ('forecast.generated.v1', 'inventory.risk_assessed.v1', 'inventory.replenishment_estimated.v1')
        """)).mappings().all()
        assert len(ev_rows) >= 3
        for er in ev_rows:
            parsed = deserialize_payload(er["event_type"], er["schema_version"], er["payload"])
            assert parsed is not None

    # Quantile monotonicity CHECK constraint enforced by PostgreSQL itself
    with pytest.raises(IntegrityError):
        with eng.begin() as conn:
            conn.execute(text("""
                INSERT INTO forecasting.daily_forecast (
                    forecast_id, run_id, world_version, scenario_id, sku, store_id,
                    origin_date, horizon_step, target_date, point_forecast,
                    p10, p25, p50, p75, p90, p95, model_id, algorithm_version, status
                ) VALUES (
                    :fid, :run_id, 'w1-44d77103e6', 'baseline', 'OIL-002', 'ST-N01',
                    '2026-11-29', 1, '2026-11-30', 10,
                    15, 10, 10, 10, 10, 10, 'sba', 'v1', 'ESTIMATE'
                )
            """), {"fid": uuid4(), "run_id": run_id})

    # FastAPI endpoints: deny by default (AUTH_MODE=deny returns 403 Forbidden)
    deny_app = create_app(seeded_db, auth_mode="deny")
    deny_client = TestClient(deny_app)
    assert deny_client.get("/api/forecasts").status_code == 403

    # Demo header allows read-only access with ESTIMATE classification
    demo_app = create_app(seeded_db, auth_mode="demo")
    client = TestClient(demo_app)
    hdr = {"X-Demo-User": "manager"}

    r_runs = client.get("/api/forecast-runs", headers=hdr)
    assert r_runs.status_code == 200 and r_runs.json()["data_classification"] == "ESTIMATE"
    assert len(r_runs.json()["items"]) >= 1

    assert client.get(f"/api/forecast-runs/{run_id}", headers=hdr).status_code == 200
    assert client.get(f"/api/forecast-runs/{uuid4()}", headers=hdr).status_code == 404

    r_fc = client.get("/api/forecasts?sku=OIL-001&store_id=ST-N01", headers=hdr)
    assert r_fc.status_code == 200 and len(r_fc.json()["items"]) >= 2
    fid = r_fc.json()["items"][0]["forecast_id"]
    assert client.get(f"/api/forecasts/{fid}", headers=hdr).status_code == 200
    assert client.get(f"/api/forecasts/{uuid4()}", headers=hdr).status_code == 404

    assert client.get("/api/forecast-models", headers=hdr).status_code == 200
    assert client.get("/api/forecast-performance", headers=hdr).status_code == 200
    assert client.get("/api/inventory-risks?sku=OIL-001", headers=hdr).status_code == 200
    assert client.get(f"/api/inventory-risks/{risk_id}", headers=hdr).status_code == 200
    assert client.get(f"/api/inventory-risks/{uuid4()}", headers=hdr).status_code == 404
    assert client.get("/api/replenishment-estimates?sku=OIL-001", headers=hdr).status_code == 200
    assert client.get(f"/api/replenishment-estimates/{est_id}", headers=hdr).status_code == 200
    assert client.get(f"/api/replenishment-estimates/{uuid4()}", headers=hdr).status_code == 404


def test_atomic_rollback_on_business_write_failure(seeded_db):
    eng = get_engine(seeded_db)
    bad_run_id = uuid4()
    ikey = f"rollback-{bad_run_id}"
    with eng.connect() as conn:
        ev_before = conn.execute(text("SELECT COUNT(*) FROM events.outbox")).scalar_one()

    with pytest.raises(RuntimeError, match="forced failure"):
        with eng.begin() as conn:
            persist_forecast_run(
                conn, run_id=bad_run_id, idempotency_key=ikey,
                results=[_sample_forecast_result()],
                feature_fingerprint=_FP_A, evidence_fingerprint=_FP_B,
            )
            raise RuntimeError("forced failure after publish")

    with eng.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM forecasting.forecast_run WHERE run_id = :id"), {"id": bad_run_id}).scalar_one() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM events.outbox")).scalar_one() == ev_before
