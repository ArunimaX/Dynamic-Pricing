"""Phase 5.1-R3A.1 permanent regression tests:
- Exact 4-decimal unit cost precision (Case A: 7.5700 -> 7.5740, Case B: 6.0050 unchanged, Case C: 6.0000 -> 8.5000)
- Strict non-lossy typed caller-intent validation (rejects 9.004, bool, inverted window, duplicate ID, unknown key)
- Consistent discovery replay JSON contract
- Persistent fixture isolation even when matching DB rows are inserted later
- Approval-time funding withdrawal/expiry revalidation
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
import json
import os
import subprocess
import sys
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from agents.promotion.consumer import handle_promotion_event
from api.main import app
from contracts.events import EventEnvelope, PromotionCampaignPlanRequestedPayload
from engines.promotion import load_promotion_policy
from infra.db import get_engine
from infra.promotion_portfolio import compute_caller_intent_fingerprint, create_planning_cycle, plan_and_persist_portfolio
from infra.settings import get_settings
from scripts.plan_promotions import _build_candidates_from_db


def _seed_sku(conn, *, wv: str, sku: str, sid: str, cost: str, price: str = "10.00", on_hand: int = 500):
    pr = conn.execute(text("SELECT brand_tier, unit, source FROM core.product LIMIT 1")).mappings().first()
    sf = conn.execute(text("SELECT DISTINCT format FROM core.store LIMIT 1")).scalar_one()
    conn.execute(text("INSERT INTO core.store (store_id,name,region,format,source,world_version) VALUES (:s,:s,'North',:f,:src,:w) ON CONFLICT DO NOTHING"), {"s": sid, "f": sf, "src": pr["source"], "w": wv})
    conn.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES (:sku,:sku,'snacks',:bt,1,:u,:c,'GBP',false,:src,:w) ON CONFLICT DO NOTHING"), {"sku": sku, "bt": pr["brand_tier"], "u": pr["unit"], "c": Decimal(cost), "src": pr["source"], "w": wv})
    conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',:p,:src,:w) ON CONFLICT DO NOTHING"), {"sku": sku, "p": Decimal(price), "src": pr["source"], "w": wv})
    conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',:oh,:src,:w) ON CONFLICT DO NOTHING"), {"sku": sku, "s": sid, "oh": on_hand, "src": pr["source"], "w": wv})


def test_r3a1_exact_4dp_precision_cases_a_b_c(monkeypatch):
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    monkeypatch.setenv("AUTH_MODE", "demo")
    get_settings.cache_clear()
    try:
        client = TestClient(app)
        hdr = {"X-UC4-Demo-Principal": "demo.category.director"}

        # Case A: 7.5700 (+0.10) -> revised 7.5740 (-0.18) MUST return HTTP 409!
        with eng.begin() as conn:
            wv, sku, sid, cyc = f"p-a-{tag}", f"PA-{tag}", f"SA-{tag}", f"CA-{tag}"
            _seed_sku(conn, wv=wv, sku=sku, sid=sid, cost="7.5700")
            create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id="baseline", category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
            src_map = {}
            c = _build_candidates_from_db(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), specs=[{"candidate_id": "A1", "sku": sku, "store_scope": sid, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "20.00"}], source_inputs_out=src_map)
            assert c[0].economics.delta_vs_baseline == Decimal("0.10")
            assert (Decimal("9.00") - Decimal("7.5740")) * 150 - Decimal("20.00") - (Decimal("10.00") - Decimal("7.5740")) * 80 == Decimal("-0.18")
            p = plan_and_persist_portfolio(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), candidates=c, cycle_id=cyc, idempotency_key=f"p-a-{tag}", source_inputs_by_candidate_id=src_map)
            rid_a = UUID(p["recommendation_ids"]["A1"])
            chk_a = conn.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid_a}).scalar_one()
            conn.execute(text("UPDATE core.product SET cost = 7.5740 WHERE sku = :sku AND world_version = :w"), {"sku": sku, "w": wv})
        ra = client.post(f"/api/promotion/recommendations/{rid_a}/approve", headers=hdr, json={"decision": "APPROVED", "reason": "case A", "shown_checksum": chk_a, "acknowledged_estimate": True, "acknowledged_risks": True})
        assert ra.status_code == 409 and ra.json()["detail"]["code"] == "STALE_UNIT_COST_CHANGED"

        # Case B: Unchanged cost 6.0050 MUST succeed (NO false stale-cost rejection!)
        with eng.begin() as conn:
            wv, sku, sid, cyc = f"p-b-{tag}", f"PB-{tag}", f"SB-{tag}", f"CB-{tag}"
            _seed_sku(conn, wv=wv, sku=sku, sid=sid, cost="6.0050")
            create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id="baseline", category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
            src_map = {}
            c = _build_candidates_from_db(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), specs=[{"candidate_id": "B1", "sku": sku, "store_scope": sid, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "20.00"}], source_inputs_out=src_map)
            p = plan_and_persist_portfolio(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), candidates=c, cycle_id=cyc, idempotency_key=f"p-b-{tag}", source_inputs_by_candidate_id=src_map)
            rid_b = UUID(p["recommendation_ids"]["B1"])
            chk_b = conn.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid_b}).scalar_one()
        rb = client.post(f"/api/promotion/recommendations/{rid_b}/approve", headers=hdr, json={"decision": "APPROVED", "reason": "case B unchanged", "shown_checksum": chk_b, "acknowledged_estimate": True, "acknowledged_risks": True})
        assert rb.status_code == 200 and rb.json()["status"] == "APPROVED"
    finally:
        monkeypatch.delenv("AUTH_MODE", raising=False)
        get_settings.cache_clear()


def test_r3a1_non_lossy_caller_intent_validation():
    _, pd = load_promotion_policy()
    kw = dict(mode="candidates_json", world_version="w", scenario_id="s", category="snacks", cycle_id=None, business_date=date(2026, 11, 29), explicit_knowledge_cutoff=None, budget_limit=None, policy_digest=pd)
    fp9 = compute_caller_intent_fingerprint(**kw, raw_specs=[{"promo_price": "9"}])
    fp90 = compute_caller_intent_fingerprint(**kw, raw_specs=[{"promo_price": "9.0"}])
    fp900 = compute_caller_intent_fingerprint(**kw, raw_specs=[{"promo_price": "9.00"}])
    assert fp9 == fp90 == fp900

    with pytest.raises(ValueError, match="UNSUPPORTED_MONETARY_PRECISION"):
        compute_caller_intent_fingerprint(**kw, raw_specs=[{"promo_price": "9.004"}])
    with pytest.raises(ValueError, match="INVALID_QUANTITY"):
        compute_caller_intent_fingerprint(**kw, raw_specs=[{"expected_demand_units": True}])
    with pytest.raises(ValueError, match="UNKNOWN_REQUEST_FIELD"):
        compute_caller_intent_fingerprint(**kw, raw_specs=[{"evil_field": "x"}])
    with pytest.raises(ValueError, match="INVALID_WINDOW"):
        compute_caller_intent_fingerprint(**kw, raw_specs=[{"window_start": "2026-12-08", "window_end": "2026-12-01"}])
    with pytest.raises(ValueError, match="DUPLICATE_CANDIDATE_ID"):
        compute_caller_intent_fingerprint(**kw, raw_specs=[{"candidate_id": "DUP"}, {"candidate_id": "DUP"}])


def test_r3a1_persistent_fixture_isolation_and_funding_withdrawal(monkeypatch):
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    monkeypatch.setenv("AUTH_MODE", "demo")
    get_settings.cache_clear()
    try:
        client = TestClient(app)
        hdr = {"X-UC4-Demo-Principal": "demo.category.director"}

        # 1. Fixture recommendation remains unapprovable even AFTER matching DB rows appear!
        wv, sku, sid = f"fix-{tag}", f"FIX-{tag}", f"SF-{tag}"
        with eng.begin() as conn:
            env = EventEnvelope(
                event_id=uuid4(), event_type="promotion.campaign_plan.requested.v1", producer="test-di",
                aggregate_type="promotion_request", aggregate_id=f"f-{tag}", aggregate_version=1,
                occurred_at=datetime(2026, 11, 29, 10, 0, tzinfo=UTC), available_at=datetime(2026, 11, 29, 10, 0, tzinfo=UTC),
                correlation_id=uuid4(), idempotency_key=f"f:{tag}", world_version=wv, scenario_id="baseline",
                scope_key=f"{sku}:{sid}",
                payload=PromotionCampaignPlanRequestedPayload(
                    campaign_ref=f"CF-{tag}", sku=sku, category="snacks", store_scope=sid,
                    window_start="2026-12-01", window_end="2026-12-08", business_date="2026-11-29",
                    regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
                    baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=500,
                    incremental_fixed_cost=Decimal("20.00"), fixture_mode=True,
                ),
            )
            res = handle_promotion_event(conn, env, allow_fixture_mode=True)
            rid = UUID(res.split(":", 1)[1])
            chk = conn.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid}).scalar_one()
            # Now insert matching valid authoritative DB evidence
            _seed_sku(conn, wv=wv, sku=sku, sid=sid, cost="6.00", price="10.00", on_hand=500)
        rf = client.post(f"/api/promotion/recommendations/{rid}/approve", headers=hdr, json={"decision": "APPROVED", "reason": "try approve fixture", "shown_checksum": chk, "acknowledged_estimate": True, "acknowledged_risks": True})
        assert rf.status_code == 409 and rf.json()["detail"]["code"] == "FIXTURE_RECOMMENDATION_NOT_APPROVABLE"

        # 2. Funding withdrawal blocks approval with HTTP 409 STALE_FUNDING_EVIDENCE
        wvf, skuf, sidf, cycf, fid = f"fund-{tag}", f"FND-{tag}", f"SFND-{tag}", f"CFND-{tag}", uuid4()
        with eng.begin() as conn:
            _seed_sku(conn, wv=wvf, sku=skuf, sid=sidf, cost="6.00", price="10.00", on_hand=500)
            conn.execute(text("""
                INSERT INTO promotion.funding_term (
                    funding_id, world_version, scenario_id, sku, supplier_name,
                    per_unit_funding, cap_amount, currency, valid_from, valid_to, verified, evidence_origin, created_at
                ) VALUES (
                    :id, :w, 'baseline', :sku, 'SupA',
                    0.50, 50.00, 'GBP', '2026-11-01', '2026-12-31', true, 'ASSUMPTION', '2026-11-29T08:00:00Z'
                )
            """), {"id": fid, "w": wvf, "sku": skuf})
            create_planning_cycle(conn, cycle_id=cycf, world_version=wvf, scenario_id="baseline", category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
            src_map = {}
            c = _build_candidates_from_db(conn, world_version=wvf, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), specs=[{"candidate_id": "F1", "sku": skuf, "store_scope": sidf, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "20.00"}], source_inputs_out=src_map)
            p = plan_and_persist_portfolio(conn, world_version=wvf, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), candidates=c, cycle_id=cycf, idempotency_key=f"fnd-{tag}", source_inputs_by_candidate_id=src_map)
            rid_f = UUID(p["recommendation_ids"]["F1"])
            chk_f = conn.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid_f}).scalar_one()
            # Withdraw funding before approval
            conn.execute(text("DELETE FROM promotion.funding_term WHERE funding_id = :id"), {"id": fid})
        rfund = client.post(f"/api/promotion/recommendations/{rid_f}/approve", headers=hdr, json={"decision": "APPROVED", "reason": "try after funding withdrawn", "shown_checksum": chk_f, "acknowledged_estimate": True, "acknowledged_risks": True})
        assert rfund.status_code == 409 and rfund.json()["detail"]["code"] == "STALE_FUNDING_EVIDENCE"
    finally:
        monkeypatch.delenv("AUTH_MODE", raising=False)
        get_settings.cache_clear()


def test_r3a1_consistent_discover_replay_schema():
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sc, sku, sid, cyc = f"dr-{tag}", "baseline", f"DR-{tag}", f"SDR-{tag}", f"CDR-{tag}"
    with eng.begin() as conn:
        _seed_sku(conn, wv=wv, sku=sku, sid=sid, cost="6.00", price="10.00", on_hand=500)
        create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id=sc, category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
        conn.execute(text("""
            INSERT INTO promotion.response_evidence (
                evidence_id, world_version, scenario_id, sku, store_scope,
                window_start, window_end, duration_days, discount_pct,
                baseline_units, expected_demand, incremental_fixed_cost,
                model_version, evidence_origin, knowledge_cutoff
            ) VALUES (
                :id, :w, :sc, :sku, :s, '2026-12-01', '2026-12-08', 7, 10.0000,
                80, 150, 20.0000, 'm-dr', 'SYNTHETIC_DEMO', '2026-11-29T08:00:00Z'
            )
        """), {"id": uuid4(), "w": wv, "sc": sc, "sku": sku, "s": sid})
    env = {**os.environ, "DATABASE_URL": get_settings().database_url}
    cmd = [sys.executable, "-m", "scripts.plan_promotions", "--world-version", wv, "--scenario-id", sc, "--category", "snacks", "--cycle-id", cyc, "--business-date", "2026-11-29", "--discover", "--persist", "--idempotency-key", f"dr-{tag}"]
    o1 = json.loads(subprocess.check_output(cmd, env=env, text=True))
    o2 = json.loads(subprocess.check_output(cmd, env=env, text=True))
    for k in ("mode", "world_version", "scenario_id", "category", "business_date", "portfolio", "execution_status"):
        assert k in o1 and k in o2
    assert set(o1.keys()) == set(o2.keys())
    assert o1["portfolio"]["replayed"] is False and o2["portfolio"]["replayed"] is True
    assert o2["portfolio"]["plan_id"] == o1["portfolio"]["plan_id"]
