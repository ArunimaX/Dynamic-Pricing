"""Phase 5.1-R3B.1 permanent regression tests covering R3B-D01 through R3B-D04 and migration 029."""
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
from infra.promotion_portfolio import (
    compute_caller_intent_fingerprint,
    create_planning_cycle,
    plan_and_persist_portfolio,
)
from infra.settings import get_settings
from scripts.plan_promotions import _build_candidates_from_db


def _seed_sku(conn, *, wv: str, sku: str, sid: str, cost: str, price: str = "10.00", on_hand: int = 500):
    pr = conn.execute(text("SELECT brand_tier, unit, source FROM core.product LIMIT 1")).mappings().first()
    sf = conn.execute(text("SELECT DISTINCT format FROM core.store LIMIT 1")).scalar_one()
    conn.execute(
        text(
            "INSERT INTO core.store (store_id,name,region,format,source,world_version) "
            "VALUES (:s,:s,'North',:f,:src,:w) ON CONFLICT DO NOTHING"
        ),
        {"s": sid, "f": sf, "src": pr["source"], "w": wv},
    )
    conn.execute(
        text(
            "INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) "
            "VALUES (:sku,:sku,'snacks',:bt,1,:u,:c,'GBP',false,:src,:w) ON CONFLICT DO NOTHING"
        ),
        {"sku": sku, "bt": pr["brand_tier"], "u": pr["unit"], "c": Decimal(cost), "src": pr["source"], "w": wv},
    )
    conn.execute(
        text(
            "INSERT INTO facts.our_price (sku,price_date,price,source,world_version) "
            "VALUES (:sku,'2026-11-29',:p,:src,:w) ON CONFLICT DO NOTHING"
        ),
        {"sku": sku, "p": Decimal(price), "src": pr["source"], "w": wv},
    )
    conn.execute(
        text(
            "INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) "
            "VALUES (:sku,:s,'2026-11-29',:oh,:src,:w) ON CONFLICT DO NOTHING"
        ),
        {"sku": sku, "s": sid, "oh": on_hand, "src": pr["source"], "w": wv},
    )


def test_r3b1_d01_partial_source_inputs_rejected_http_409(monkeypatch):
    """R3B-D01: A partial source_inputs_json like {'currency': 'GBP'} MUST return 409 INVALID_SOURCE_INPUTS."""
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sku, sid, cyc = f"r3b1d01-{tag}", f"R3B1D01-{tag}", f"SR3B1D01-{tag}", f"CR3B1D01-{tag}"
    with eng.begin() as conn:
        _seed_sku(conn, wv=wv, sku=sku, sid=sid, cost="6.0000", price="10.00", on_hand=500)
        create_planning_cycle(
            conn,
            cycle_id=cyc,
            world_version=wv,
            scenario_id="baseline",
            category="snacks",
            cycle_start=date(2026, 12, 1),
            cycle_end=date(2026, 12, 31),
            budget_limit=Decimal("500.00"),
        )
        src_map = {}
        c = _build_candidates_from_db(
            conn,
            world_version=wv,
            scenario_id="baseline",
            category="snacks",
            business_date=date(2026, 11, 29),
            knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            specs=[{
                "candidate_id": "D01-1",
                "sku": sku,
                "store_scope": sid,
                "window_start": "2026-12-01",
                "window_end": "2026-12-08",
                "promo_price": "9.00",
                "baseline_fulfilled_units": 80,
                "expected_demand_units": 150,
                "incremental_fixed_cost": "20.00",
            }],
            source_inputs_out=src_map,
        )
        p = plan_and_persist_portfolio(
            conn,
            world_version=wv,
            scenario_id="baseline",
            category="snacks",
            business_date=date(2026, 11, 29),
            knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            candidates=c,
            cycle_id=cyc,
            idempotency_key=f"r3b1-d01-{tag}",
            source_inputs_by_candidate_id=src_map,
        )
        rid = UUID(p["recommendation_ids"]["D01-1"])
        # Simulate a legacy/corrupted partial source_inputs_json containing ONLY currency
        conn.execute(text("ALTER TABLE promotion.recommendation DISABLE TRIGGER USER"))
        try:
            conn.execute(
                text("UPDATE promotion.recommendation SET source_inputs_json = '{\"currency\": \"GBP\"}'::jsonb WHERE recommendation_id = :id"),
                {"id": rid},
            )
        finally:
            conn.execute(text("ALTER TABLE promotion.recommendation ENABLE TRIGGER USER"))
        chk = conn.execute(
            text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id = :id"),
            {"id": rid},
        ).scalar_one()

    monkeypatch.setenv("AUTH_MODE", "demo")
    get_settings.cache_clear()
    try:
        client = TestClient(app)
        resp = client.post(
            f"/api/promotion/recommendations/{rid}/approve",
            headers={"X-UC4-Demo-Principal": "demo.category.director"},
            json={
                "decision": "APPROVED",
                "reason": "must fail on partial source_inputs_json",
                "shown_checksum": chk,
                "acknowledged_estimate": True,
                "acknowledged_risks": True,
            },
        )
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "INVALID_SOURCE_INPUTS"
    finally:
        monkeypatch.delenv("AUTH_MODE", raising=False)
        get_settings.cache_clear()


def test_r3b1_d02_direct_portfolio_requires_exact_source_inputs(monkeypatch):
    """R3B-D02: Lossy fallback removed — missing source_inputs_by_candidate_id raises; exact 4dp persists & approves."""
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sku, sid, cyc = f"r3b1d02-{tag}", f"R3B1D02-{tag}", f"SR3B1D02-{tag}", f"CR3B1D02-{tag}"
    with eng.begin() as conn:
        _seed_sku(conn, wv=wv, sku=sku, sid=sid, cost="6.0050", price="10.00", on_hand=500)
        create_planning_cycle(
            conn,
            cycle_id=cyc,
            world_version=wv,
            scenario_id="baseline",
            category="snacks",
            cycle_start=date(2026, 12, 1),
            cycle_end=date(2026, 12, 31),
            budget_limit=Decimal("500.00"),
        )
        src_map = {}
        c = _build_candidates_from_db(
            conn,
            world_version=wv,
            scenario_id="baseline",
            category="snacks",
            business_date=date(2026, 11, 29),
            knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            specs=[{
                "candidate_id": "D02-1",
                "sku": sku,
                "store_scope": sid,
                "window_start": "2026-12-01",
                "window_end": "2026-12-08",
                "promo_price": "9.00",
                "baseline_fulfilled_units": 80,
                "expected_demand_units": 150,
                "incremental_fixed_cost": "20.00",
            }],
            source_inputs_out=src_map,
        )
        with pytest.raises(ValueError, match="EXACT_SOURCE_INPUTS_REQUIRED"):
            plan_and_persist_portfolio(
                conn,
                world_version=wv,
                scenario_id="baseline",
                category="snacks",
                business_date=date(2026, 11, 29),
                knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
                candidates=c,
                cycle_id=cyc,
                idempotency_key=f"r3b1-d02-miss-{tag}",
                source_inputs_by_candidate_id=None,
            )
        p = plan_and_persist_portfolio(
            conn,
            world_version=wv,
            scenario_id="baseline",
            category="snacks",
            business_date=date(2026, 11, 29),
            knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            candidates=c,
            cycle_id=cyc,
            idempotency_key=f"r3b1-d02-ok-{tag}",
            source_inputs_by_candidate_id=src_map,
        )
        rid = UUID(p["recommendation_ids"]["D02-1"])
        rec = conn.execute(
            text("SELECT content_checksum, source_inputs_json FROM promotion.recommendation WHERE recommendation_id = :id"),
            {"id": rid},
        ).mappings().first()
        assert Decimal(str(rec["source_inputs_json"]["unit_cost"])) == Decimal("6.0050")

    monkeypatch.setenv("AUTH_MODE", "demo")
    get_settings.cache_clear()
    try:
        client = TestClient(app)
        resp = client.post(
            f"/api/promotion/recommendations/{rid}/approve",
            headers={"X-UC4-Demo-Principal": "demo.category.director"},
            json={
                "decision": "APPROVED",
                "reason": "exact 6.0050 approves cleanly",
                "shown_checksum": rec["content_checksum"],
                "acknowledged_estimate": True,
                "acknowledged_risks": True,
            },
        )
        assert resp.status_code == 200
    finally:
        monkeypatch.delenv("AUTH_MODE", raising=False)
        get_settings.cache_clear()


def test_r3b1_d03_budget_precision_rejected_on_both_fingerprint_paths():
    """R3B-D03: budget_limit=500.004 must be rejected on both caller_intent_v1 and derived_candidates_v0."""
    _, pd = load_promotion_policy()
    kw = dict(
        mode="candidates_json",
        world_version="w",
        scenario_id="s",
        category="snacks",
        cycle_id=None,
        business_date=date(2026, 11, 29),
        explicit_knowledge_cutoff=None,
        raw_specs=[],
        policy_digest=pd,
    )
    assert compute_caller_intent_fingerprint(**kw, budget_limit=Decimal("500")) == (
        compute_caller_intent_fingerprint(**kw, budget_limit=Decimal("500.00"))
    )
    with pytest.raises(ValueError, match="UNSUPPORTED_MONETARY_PRECISION"):
        compute_caller_intent_fingerprint(**kw, budget_limit=Decimal("500.004"))

    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sku, sid, cyc = f"r3b1d03-{tag}", f"R3B1D03-{tag}", f"SR3B1D03-{tag}", f"CR3B1D03-{tag}"
    with eng.begin() as conn:
        _seed_sku(conn, wv=wv, sku=sku, sid=sid, cost="6.00", price="10.00", on_hand=500)
        create_planning_cycle(
            conn,
            cycle_id=cyc,
            world_version=wv,
            scenario_id="baseline",
            category="snacks",
            cycle_start=date(2026, 12, 1),
            cycle_end=date(2026, 12, 31),
            budget_limit=Decimal("500.00"),
        )
        src_map = {}
        c = _build_candidates_from_db(
            conn,
            world_version=wv,
            scenario_id="baseline",
            category="snacks",
            business_date=date(2026, 11, 29),
            knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            specs=[{
                "candidate_id": "D03-1",
                "sku": sku,
                "store_scope": sid,
                "window_start": "2026-12-01",
                "window_end": "2026-12-08",
                "promo_price": "9.00",
                "baseline_fulfilled_units": 80,
                "expected_demand_units": 150,
                "incremental_fixed_cost": "20.00",
            }],
            source_inputs_out=src_map,
        )
        with pytest.raises(ValueError, match="UNSUPPORTED_MONETARY_PRECISION"):
            plan_and_persist_portfolio(
                conn,
                world_version=wv,
                scenario_id="baseline",
                category="snacks",
                business_date=date(2026, 11, 29),
                knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
                candidates=c,
                cycle_id=cyc,
                budget_limit=Decimal("500.004"),
                idempotency_key=f"r3b1-d03-{tag}",
                source_inputs_by_candidate_id=src_map,
            )


def test_r3b1_d04_discovery_replay_exact_schema_and_immutability():
    """R3B-D04 & migration 029: Initial and replayed --discover --persist share identical top-level keys and values."""
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sku, sid, cyc = f"r3b1d04-{tag}", f"R3B1D04-{tag}", f"SR3B1D04-{tag}", f"CR3B1D04-{tag}"
    with eng.begin() as conn:
        _seed_sku(conn, wv=wv, sku=sku, sid=sid, cost="6.0050", price="10.00", on_hand=500)
        create_planning_cycle(
            conn,
            cycle_id=cyc,
            world_version=wv,
            scenario_id="baseline",
            category="snacks",
            cycle_start=date(2026, 12, 1),
            cycle_end=date(2026, 12, 31),
            budget_limit=Decimal("500.00"),
        )
        conn.execute(
            text("""
                INSERT INTO promotion.response_evidence (
                    evidence_id, world_version, scenario_id, sku, store_scope,
                    window_start, window_end, duration_days, discount_pct,
                    baseline_units, expected_demand, incremental_fixed_cost,
                    model_version, evidence_origin, knowledge_cutoff
                ) VALUES (
                    :id, :w, 'baseline', :sku, :s, '2026-12-01', '2026-12-08', 7, 10.0000,
                    80, 150, 20.0000, 'm-d04', 'SYNTHETIC_DEMO', '2026-11-29T08:00:00Z'
                )
            """),
            {"id": uuid4(), "w": wv, "sku": sku, "s": sid},
        )

    env = {**os.environ, "DATABASE_URL": get_settings().database_url}
    cmd = [
        sys.executable, "-m", "scripts.plan_promotions",
        "--world-version", wv, "--scenario-id", "baseline", "--category", "snacks",
        "--cycle-id", cyc, "--business-date", "2026-11-29",
        "--discover", "--persist", "--idempotency-key", f"r3b1-d04-{tag}",
    ]
    out1 = json.loads(subprocess.check_output(cmd, env=env, text=True))
    # Mutate inventory & cost after initial persistence — replay must still return the immutable snapshot
    with eng.begin() as conn:
        conn.execute(text("UPDATE facts.stock_snapshot SET on_hand = 10 WHERE sku = :sku AND world_version = :w"), {"sku": sku, "w": wv})
        conn.execute(text("UPDATE core.product SET cost = 9.5000 WHERE sku = :sku AND world_version = :w"), {"sku": sku, "w": wv})
    out2 = json.loads(subprocess.check_output(cmd, env=env, text=True))

    assert set(out1.keys()) == set(out2.keys())
    for k in ("mode", "world_version", "scenario_id", "category", "business_date", "sku_count", "candidates_built", "insufficient_evidence_count", "discovered_skus", "execution_status"):
        assert out1[k] == out2[k], f"Mismatch on top-level key {k}"
    assert out1["portfolio"]["plan_id"] == out2["portfolio"]["plan_id"]
    assert out1["portfolio"]["replayed"] is False
    assert out2["portfolio"]["replayed"] is True

    # Migration 029 immutability check on discovery_summary_json
    plan_id = UUID(out1["portfolio"]["plan_id"])
    with pytest.raises(Exception, match="immutable"):
        with eng.begin() as conn:
            conn.execute(
                text("UPDATE promotion.portfolio_plan SET discovery_summary_json = '{}'::jsonb WHERE plan_id = :id"),
                {"id": plan_id},
            )
