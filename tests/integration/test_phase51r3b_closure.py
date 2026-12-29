"""Phase 5.1-R3B permanent regression tests covering D01-D07."""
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

from api.main import app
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


def test_r3b_d01_discovery_exact_4dp_precision(monkeypatch):
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    env = {**os.environ, "DATABASE_URL": get_settings().database_url}
    monkeypatch.setenv("AUTH_MODE", "demo")
    get_settings.cache_clear()
    try:
        client = TestClient(app)
        hdr = {"X-UC4-Demo-Principal": "demo.category.director"}
        # Unchanged 6.0050 and 7.5690 via CLI --discover --persist MUST approve (no false stale cost!)
        for label, cost in (("60050", "6.0050"), ("75690", "7.5690")):
            wv, sku, sid, cyc = f"d01-{label}-{tag}", f"D01-{label}-{tag}", f"SD01-{label}-{tag}", f"CD01-{label}-{tag}"
            with eng.begin() as conn:
                _seed_sku(conn, wv=wv, sku=sku, sid=sid, cost=cost)
                create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id="baseline", category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
                conn.execute(text("""
                    INSERT INTO promotion.response_evidence (
                        evidence_id, world_version, scenario_id, sku, store_scope,
                        window_start, window_end, duration_days, discount_pct,
                        baseline_units, expected_demand, incremental_fixed_cost,
                        model_version, evidence_origin, knowledge_cutoff
                    ) VALUES (
                        :id, :w, 'baseline', :sku, :s, '2026-12-01', '2026-12-08', 7, 10.0000,
                        80, 150, 20.0000, 'm-d01', 'SYNTHETIC_DEMO', '2026-11-29T08:00:00Z'
                    )
                """), {"id": uuid4(), "w": wv, "sku": sku, "s": sid})
            cmd = [sys.executable, "-m", "scripts.plan_promotions", "--world-version", wv, "--scenario-id", "baseline", "--category", "snacks", "--cycle-id", cyc, "--business-date", "2026-11-29", "--discover", "--persist", "--idempotency-key", f"d01-{label}-{tag}"]
            out = json.loads(subprocess.check_output(cmd, env=env, text=True))
            rid = UUID(next(iter(out["portfolio"]["recommendation_ids"].values())))
            with eng.connect() as conn:
                rec = conn.execute(text("SELECT content_checksum, source_inputs_json FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid}).mappings().first()
            assert Decimal(str(rec["source_inputs_json"]["unit_cost"])) == Decimal(cost)
            r = client.post(f"/api/promotion/recommendations/{rid}/approve", headers=hdr, json={"decision": "APPROVED", "reason": "d01 unchanged", "shown_checksum": rec["content_checksum"], "acknowledged_estimate": True, "acknowledged_risks": True})
            assert r.status_code == 200
    finally:
        monkeypatch.delenv("AUTH_MODE", raising=False)
        get_settings.cache_clear()


def test_r3b_d02_nullable_funding_cap_and_d03_immutability(monkeypatch):
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sku, sid, cyc, fid = f"d02-{tag}", f"D02-{tag}", f"SD02-{tag}", f"CD02-{tag}", uuid4()
    with eng.begin() as conn:
        _seed_sku(conn, wv=wv, sku=sku, sid=sid, cost="8.00", price="10.00", on_hand=500)
        # Unlimited funding cap (NULL): (9-8)*150 + 60 - 20 - (10-8)*80 = 190 - 160 = +30.00
        conn.execute(text("""
            INSERT INTO promotion.funding_term (
                funding_id, world_version, scenario_id, sku, supplier_name,
                per_unit_funding, cap_amount, currency, valid_from, valid_to, verified, evidence_origin, created_at
            ) VALUES (
                :id, :w, 'baseline', :sku, 'SupUnlim',
                0.40, NULL, 'GBP', '2026-11-01', '2026-12-31', true, 'ASSUMPTION', '2026-11-29T08:00:00Z'
            )
        """), {"id": fid, "w": wv, "sku": sku})
        create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id="baseline", category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
        src_map = {}
        c = _build_candidates_from_db(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), specs=[{"candidate_id": "D02-1", "sku": sku, "store_scope": sid, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "20.00"}], source_inputs_out=src_map)
        assert c[0].economics.delta_vs_baseline == Decimal("30.00")
        p = plan_and_persist_portfolio(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), candidates=c, cycle_id=cyc, idempotency_key=f"d02-{tag}", source_inputs_by_candidate_id=src_map)
        # D05: Direct persistence without caller_intent_fingerprint tags 'derived_candidates_v0'
        assert p["request_fingerprint_version"] == "derived_candidates_v0"
        rid = UUID(p["recommendation_ids"]["D02-1"])
        chk = conn.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid}).scalar_one()

    # D03: Direct SQL mutations of is_fixture and source_inputs_json rejected by migration 028
    with pytest.raises(Exception, match="immutable"):
        with eng.begin() as conn:
            conn.execute(text("UPDATE promotion.recommendation SET is_fixture = true WHERE recommendation_id = :id"), {"id": rid})
    with pytest.raises(Exception, match="immutable"):
        with eng.begin() as conn:
            conn.execute(text("UPDATE promotion.recommendation SET source_inputs_json = NULL WHERE recommendation_id = :id"), {"id": rid})

    # D02: Introduce funding cap = 5.00 (NULL -> 5.00, delta flips +30.00 -> -25.00) -> MUST return 409!
    with eng.begin() as conn:
        conn.execute(text("UPDATE promotion.funding_term SET cap_amount = 5.00 WHERE funding_id = :id"), {"id": fid})
    monkeypatch.setenv("AUTH_MODE", "demo")
    get_settings.cache_clear()
    try:
        client = TestClient(app)
        resp = client.post(
            f"/api/promotion/recommendations/{rid}/approve",
            headers={"X-UC4-Demo-Principal": "demo.category.director"},
            json={"decision": "APPROVED", "reason": "try after cap introduced", "shown_checksum": chk, "acknowledged_estimate": True, "acknowledged_risks": True},
        )
        assert resp.status_code == 409 and resp.json()["detail"]["code"] == "STALE_FUNDING_EVIDENCE"
    finally:
        monkeypatch.delenv("AUTH_MODE", raising=False)
        get_settings.cache_clear()


def test_r3b_d04_budget_limit_precision_rejected():
    _, pd = load_promotion_policy()
    kw = dict(mode="candidates_json", world_version="w", scenario_id="s", category="snacks", cycle_id=None, business_date=date(2026, 11, 29), explicit_knowledge_cutoff=None, raw_specs=[], policy_digest=pd)
    fp500 = compute_caller_intent_fingerprint(**kw, budget_limit=Decimal("500"))
    fp50000 = compute_caller_intent_fingerprint(**kw, budget_limit=Decimal("500.00"))
    assert fp500 == fp50000
    with pytest.raises(ValueError, match="UNSUPPORTED_MONETARY_PRECISION"):
        compute_caller_intent_fingerprint(**kw, budget_limit=Decimal("500.004"))
