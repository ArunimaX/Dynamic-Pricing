"""Phase 5.1-R3B.2V3-A1 permanent regression tests for genuine workflows & N01-N10 reconciliation."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_EVEN, ROUND_HALF_UP
import hashlib
import json
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from db.migrate import migrate
from infra.settings import get_settings
from scripts import recovery_fixture_contract as FX
from scripts.verify_business_reconciliation import run_reconciliation
from scripts.verify_db_recovery import _populate_all_five_agents


def _fp(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _temp_db_url(suffix: str) -> tuple[str, str, str]:
    base_url = make_url(get_settings().database_url)
    admin_url = base_url.set(database="postgres").render_as_string(hide_password=False)
    dbname = f"r3b2va1_t_{suffix}_{uuid4().hex[:6]}"
    db_url = base_url.set(database=dbname).render_as_string(hide_password=False)
    return admin_url, dbname, db_url


@pytest.fixture(scope="module")
def populated_a1_db():
    admin_url, dbname, db_url = _temp_db_url("base")
    aeng = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with aeng.connect() as c:
        c.execute(text(f'CREATE DATABASE "{dbname}"'))
    aeng.dispose()
    try:
        migrate(db_url, reset=False)
        _populate_all_five_agents(db_url)
        yield admin_url, dbname, db_url
    finally:
        aeng = create_engine(admin_url, isolation_level="AUTOCOMMIT")
        with aeng.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)'))
        aeng.dispose()


def _with_clone(populated_a1_db, suffix: str, mutate_fn):
    admin_url, base_db, _ = populated_a1_db
    clone_db = f"r3b2va1_n_{suffix}_{uuid4().hex[:6]}"
    clone_url = make_url(admin_url).set(database=clone_db).render_as_string(hide_password=False)
    aeng = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with aeng.connect() as c:
        c.execute(text(f'CREATE DATABASE "{clone_db}" TEMPLATE "{base_db}"'))
    aeng.dispose()
    try:
        eng = create_engine(clone_url)
        try:
            with eng.begin() as conn:
                mutate_fn(conn)
        finally:
            eng.dispose()
        return run_reconciliation(clone_url, label=f"pytest_{suffix}")
    finally:
        aeng = create_engine(admin_url, isolation_level="AUTOCOMMIT")
        with aeng.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{clone_db}" WITH (FORCE)'))
        aeng.dispose()


def test_a1_round_half_up_vs_bankers_boundary():
    """Verify exact ROUND_HALF_UP differs from bankers' rounding on 0.045 and 1.545."""
    c1 = Decimal("150") * Decimal("0.0003")  # 0.045
    c2 = Decimal("150") * Decimal("0.0103")  # 1.545
    assert c1.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == Decimal("0.05")
    assert c1.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN) == Decimal("0.04")
    assert c2.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == Decimal("1.55")
    assert c2.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN) == Decimal("1.54")


def test_a1_clean_populated_reconciliation_passes_all(populated_a1_db):
    _, _, db_url = populated_a1_db
    res = run_reconciliation(db_url, label="pytest_clean")
    assert res["all_passed"] is True, [a for a in res["assertions"] if a["status"] == "FAIL"]
    assert res["total_assertions"] == 46
    assert res["passed"] == 46
    assert res["failed"] == 0


def test_a1_n01_bad_atp_caught(populated_a1_db):
    now = datetime(2026, 11, 29, 12, 1, tzinfo=UTC)
    res = _with_clone(populated_a1_db, "n01", lambda c: c.execute(text("""
        INSERT INTO inventory.snapshot (
            snapshot_id, sku, location_id, business_cutoff, knowledge_cutoff,
            physical_stock, reserved_stock, unavailable_stock, safety_stock, raw_atp, usable_atp,
            commercially_available, data_quality_status, evidence_fingerprint,
            calculation_version, source_system, world_version, scenario_id
        ) VALUES (
            :id, 'R3B2V-SKU-APP', 'WH-R3B2V-01', :bd, :kc,
            200, 101, 0, 20, 99, 99,
            79, 'OK', :fp, 'inv-snap@n01', 'pytest', 'r3b2v-recov', 'baseline'
        )
    """), {"id": uuid4(), "bd": now, "kc": now, "fp": _fp("pt-n01")}))
    assert res["all_passed"] is False
    assert "INV-03" in {a["case_id"] for a in res["assertions"] if a["status"] == "FAIL"}


def test_a1_n02_empty_forecast_run_caught(populated_a1_db):
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    res = _with_clone(populated_a1_db, "n02", lambda c: c.execute(text("""
        INSERT INTO forecasting.forecast_run (
            run_id, world_version, origin_date, knowledge_cutoff, model_id,
            algorithm_version, target_type, horizon_days, feature_fingerprint,
            evidence_fingerprint, policy_version, calculation_version, status,
            idempotency_key, row_count
        ) VALUES (
            :rid, 'r3b2v-recov', :bd, :kc, 'seasonal_naive', '1.0.0',
            'OBSERVED_SALES', 28, :ffp, :efp, '1.0.0', '1.0.0', 'ESTIMATE',
            'pt-n02-empty', 0
        )
    """), {"rid": uuid4(), "bd": FX.AS_OF_DATE + timedelta(days=2), "kc": now, "ffp": _fp("pt-n02-f"), "efp": _fp("pt-n02-e")}))
    assert res["all_passed"] is False
    assert "FC-02" in {a["case_id"] for a in res["assertions"] if a["status"] == "FAIL"}


def test_a1_n04_wrong_fx_rate_caught(populated_a1_db):
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    res = _with_clone(populated_a1_db, "n04", lambda c: c.execute(text("""
        INSERT INTO commodity.fx_quote (fx_quote_id, base_currency, quote_currency, rate, effective_date, available_at, source_id)
        VALUES (:id, 'USD', 'GBP', 0.500000, :bd, :ts, 'pt_bad_fx')
    """), {"id": uuid4(), "bd": FX.AS_OF_DATE - timedelta(days=1), "ts": now}))
    assert res["all_passed"] is False
    assert "CMDT-01" in {a["case_id"] for a in res["assertions"] if a["status"] == "FAIL"}


def test_a1_n05_excessive_funding_caught(populated_a1_db):
    def _mut(c):
        c.execute(text("""
            INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version)
            VALUES ('R3B2V-SKU-PT05','PT05','snacks','NATIONAL',1,'kg',6.0050,'GBP',false,'pt_n05','r3b2v-recov')
            ON CONFLICT DO NOTHING
        """))
        c.execute(text("""
            INSERT INTO promotion.recommendation (
                recommendation_id, run_id, world_version, scenario_id, campaign_ref, campaign_revision,
                category, sku, store_scope, business_date, knowledge_cutoff, window_start, window_end,
                action, recommended_discount_pct, recommended_promo_price, regular_price, currency,
                net_contribution, delta_vs_baseline, conservative_delta, upside_delta,
                break_even_units, first_strictly_profitable_units, available_stock_units,
                fulfilled_units, unmet_demand_units, funding_applied, incremental_fixed_cost,
                requires_escalation, reason_codes, alternatives_json, explanation,
                policy_version, policy_digest, calculation_version, evidence_ids,
                evidence_fingerprint, content_checksum, impact_classification, execution_status,
                status, idempotency_key, cycle_id, is_fixture, source_inputs_json
            ) SELECT
                :id, run_id, world_version, scenario_id, 'CAMP-PT05', 1,
                category, 'R3B2V-SKU-PT05', store_scope, business_date, knowledge_cutoff, window_start, window_end,
                action, 10.0000, 9.00, 10.00, currency,
                529.25, 209.65, 179.70, 239.60,
                100, 101, 500,
                150, 0, 100.00, 20.00,
                false, '[]'::jsonb, '[]'::jsonb, 'pt n05 excessive funding',
                policy_version, policy_digest, calculation_version, '[]'::jsonb,
                :efp, :chk, impact_classification, execution_status,
                'PENDING', 'pt-n05-ik', cycle_id, false, CAST(:si AS jsonb)
            FROM promotion.recommendation WHERE sku='R3B2V-SKU-APP' LIMIT 1
        """), {
            "id": uuid4(), "efp": _fp("pt-n05-e"), "chk": _fp("pt-n05-c"),
            "si": json.dumps({"regular_price": "10.00", "promo_price": "9.00", "unit_cost": "6.0050", "funding_per_unit": "0.20", "funding_cap": "50.00", "funding_verified": True}),
        })
    res = _with_clone(populated_a1_db, "n05", _mut)
    assert res["all_passed"] is False
    assert "PROMO-03" in {a["case_id"] for a in res["assertions"] if a["status"] == "FAIL"}


def test_a1_n08_n09_projection_and_requeue_caught(populated_a1_db):
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)

    def _mut_n08(c):
        pe = c.execute(text("SELECT event_id FROM events.outbox WHERE event_type='promotion.campaign_plan.requested.v1' LIMIT 1")).scalar_one()
        c.execute(text("""
            INSERT INTO events.inventory_evidence_projection (
                projection_id, event_id, consumer_id, event_type, source_entity_id,
                sku, location_id, world_version, scenario_id, occurred_at, available_at
            ) VALUES (:p, :e, 'wrong.consumer.v1', 'inventory.snapshot.created.v1', 'x', 'R3B2V-SKU-APP', 'WH-R3B2V-01', 'r3b2v-recov', 'baseline', :ts, :ts)
        """), {"p": uuid4(), "e": pe, "ts": now})

    res8 = _with_clone(populated_a1_db, "n08", _mut_n08)
    assert res8["all_passed"] is False
    assert "EVT-01" in {a["case_id"] for a in res8["assertions"] if a["status"] == "FAIL"}

    def _mut_n09(c):
        r = c.execute(text("""
            SELECT d.delivery_id, d.event_id, d.consumer_id FROM events.delivery d
            WHERE NOT EXISTS (SELECT 1 FROM events.delivery_attempt da WHERE da.delivery_id=d.delivery_id AND da.outcome='DEAD_LETTERED')
            LIMIT 1
        """)).mappings().one()
        c.execute(text("""
            INSERT INTO events.admin_requeue_log (requeue_id, delivery_id, event_id, consumer_id, operator_id, previous_status, reason)
            VALUES (:id, :d, :e, :c, 'fake', 'DEAD_LETTER', 'no dlq attempt')
        """), {"id": uuid4(), "d": r["delivery_id"], "e": r["event_id"], "c": r["consumer_id"]})

    res9 = _with_clone(populated_a1_db, "n09", _mut_n09)
    assert res9["all_passed"] is False
    assert "EVT-03" in {a["case_id"] for a in res9["assertions"] if a["status"] == "FAIL"}


def test_a1_n10_bad_replenishment_qty_caught(populated_a1_db):
    res = _with_clone(populated_a1_db, "n10", lambda c: c.execute(text("""
        INSERT INTO forecasting.replenishment_estimate (
            estimate_id, world_version, sku, location_id, origin_date, lead_time_days,
            review_period_days, target_cycle_service_level, expected_lead_time_demand,
            safety_stock_units, safety_stock_method, reorder_point_units, order_up_to_level,
            inventory_position, preliminary_required_qty, recommended_order_qty,
            remaining_shortage_qty, case_pack_qty, moq_qty, feasible,
            financial_status, status, policy_version, calculation_version, evidence_fingerprint
        ) VALUES (
            :id, 'r3b2v-recov', 'R3B2V-SKU-APP', 'S-R3B2V-01', :bd, 2,
            7, 0.95, 30.0,
            999, 'Z_SCORE', 1, 1,
            500, 0, 9999,
            0, 10, 10, true,
            'ESTIMATE', 'OK', '1.0.0', '1.0.0', :fp
        )
    """), {"id": uuid4(), "bd": date(2026, 12, 1), "fp": _fp("pt-n10")}))
    assert res["all_passed"] is False
    assert "FC-07" in {a["case_id"] for a in res["assertions"] if a["status"] == "FAIL"}
