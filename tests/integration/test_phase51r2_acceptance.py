"""Phase 5.1-R2 permanent regression and acceptance tests (Sections 1-5 & 8)."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from agents.promotion.consumer import handle_promotion_event
from api.main import app
from contracts.events import EventEnvelope, PromotionCampaignPlanRequestedPayload
from infra.db import get_engine
from infra.promotion_portfolio import create_planning_cycle, plan_and_persist_portfolio
from infra import promotion_store
from infra.settings import get_settings
from scripts.plan_promotions import _build_candidates_from_db, _discover_category_skus


def _ref(conn):
    pr = conn.execute(text("SELECT brand_tier, unit, source FROM core.product LIMIT 1")).mappings().first()
    sf = conn.execute(text("SELECT DISTINCT format FROM core.store LIMIT 1")).scalar_one()
    return pr["brand_tier"], pr["unit"], pr["source"], sf


def _seed_sku(conn, *, wv: str, sku: str, sid: str, bt: str, u: str, src: str, sf: str, category: str = "snacks", on_hand: int = 500):
    conn.execute(text("INSERT INTO core.store (store_id,name,region,format,source,world_version) VALUES (:s,:s,'North',:f,:src,:w) ON CONFLICT DO NOTHING"), {"s": sid, "f": sf, "src": src, "w": wv})
    conn.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES (:sku,:sku,:cat,:bt,1,:u,6.00,'GBP',false,:src,:w) ON CONFLICT DO NOTHING"), {"sku": sku, "cat": category, "bt": bt, "u": u, "src": src, "w": wv})
    conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',10.00,:src,:w) ON CONFLICT DO NOTHING"), {"sku": sku, "src": src, "w": wv})
    conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',:oh,:src,:w) ON CONFLICT DO NOTHING"), {"sku": sku, "s": sid, "oh": on_hand, "src": src, "w": wv})


def test_sec1_true_portfolio_idempotency_across_runtime_timestamps_and_cli(tmp_path: Path):
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sc, sku, sid, cyc, ik = f"r2s1-{tag}", "baseline", f"R2S1-{tag}", f"R2S1-S-{tag}", f"CYC-R2S1-{tag}", f"r2-ik-{tag}"
    with eng.begin() as conn:
        bt, u, src, sf = _ref(conn)
        _seed_sku(conn, wv=wv, sku=sku, sid=sid, bt=bt, u=u, src=src, sf=sf)
        create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id=sc, category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
        src1 = {}
        cands = _build_candidates_from_db(
            conn, world_version=wv, scenario_id=sc, category="snacks",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            specs=[{
                "candidate_id": "C1", "sku": sku, "store_scope": sid,
                "window_start": "2026-12-01", "window_end": "2026-12-08",
                "promo_price": "9.00", "baseline_fulfilled_units": 80,
                "expected_demand_units": 150, "incremental_fixed_cost": "20.00",
            }],
            source_inputs_out=src1,
        )
        # Two calls with DIFFERENT auto-generated runtime timestamps (explicit_knowledge_cutoff=None)
        p1 = plan_and_persist_portfolio(
            conn, world_version=wv, scenario_id=sc, category="snacks",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            candidates=cands, cycle_id=cyc, idempotency_key=ik,
            source_inputs_by_candidate_id=src1,
        )
        p2 = plan_and_persist_portfolio(
            conn, world_version=wv, scenario_id=sc, category="snacks",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 15, 30, tzinfo=UTC),
            candidates=cands, cycle_id=cyc, idempotency_key=ik,
            source_inputs_by_candidate_id=src1,
        )
        assert p2["replayed"] is True and p2["plan_id"] == p1["plan_id"]

        # Explicit cutoff mismatch MUST conflict
        with pytest.raises(promotion_store.PromotionConflictError):
            plan_and_persist_portfolio(
                conn, world_version=wv, scenario_id=sc, category="snacks",
                business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 16, 0, tzinfo=UTC),
                explicit_knowledge_cutoff=datetime(2026, 11, 29, 16, 0, tzinfo=UTC),
                candidates=cands, cycle_id=cyc, idempotency_key=ik,
            )

    # Identical CLI invocations in separate subprocesses without --knowledge-cutoff
    cfile = tmp_path / "cands.json"
    cfile.write_text(json.dumps([{
        "candidate_id": "CLI-C1", "sku": sku, "store_scope": sid,
        "window_start": "2026-12-01", "window_end": "2026-12-08",
        "promo_price": "9.00", "baseline_fulfilled_units": 80,
        "expected_demand_units": 150, "incremental_fixed_cost": "20.00",
    }]), encoding="utf-8")
    env = {**os.environ, "DATABASE_URL": get_settings().database_url}
    cli_ik = f"cli-r2-{tag}"
    cmd = [
        sys.executable, "-m", "scripts.plan_promotions",
        "--world-version", wv, "--scenario-id", sc, "--category", "snacks",
        "--cycle-id", cyc, "--business-date", "2026-11-29",
        "--candidates-json", str(cfile), "--idempotency-key", cli_ik, "--persist",
    ]
    out1 = json.loads(subprocess.check_output(cmd, env=env, text=True))
    out2 = json.loads(subprocess.check_output(cmd, env=env, text=True))
    assert out1["persisted"] is True and out1["replayed"] is False
    assert out2["persisted"] is True and out2["replayed"] is True
    assert out2["plan_id"] == out1["plan_id"]
    assert out2["recommendation_ids"] == out1["recommendation_ids"]


def test_sec2_migration_025_immutability_and_append_only_guards():
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sc, sku, sid, cyc = f"r2s2-{tag}", "baseline", f"R2S2-{tag}", f"R2S2-S-{tag}", f"CYC-R2S2-{tag}"
    with eng.begin() as conn:
        bt, u, src, sf = _ref(conn)
        _seed_sku(conn, wv=wv, sku=sku, sid=sid, bt=bt, u=u, src=src, sf=sf)
        create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id=sc, category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
        src2 = {}
        cands = _build_candidates_from_db(
            conn, world_version=wv, scenario_id=sc, category="snacks",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            specs=[{"candidate_id": "C2", "sku": sku, "store_scope": sid, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "20.00"}],
            source_inputs_out=src2,
        )
        p = plan_and_persist_portfolio(conn, world_version=wv, scenario_id=sc, category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), candidates=cands, cycle_id=cyc, idempotency_key=f"s2-{tag}", source_inputs_by_candidate_id=src2)
        pid = UUID(p["plan_id"])

        eid = uuid4()
        conn.execute(text("""
            INSERT INTO promotion.response_evidence (
                evidence_id, world_version, scenario_id, sku, store_scope,
                window_start, window_end, duration_days, discount_pct,
                baseline_units, expected_demand, incremental_fixed_cost,
                model_version, evidence_origin, knowledge_cutoff
            ) VALUES (
                :id, :w, :sc, :sku, :s, '2026-12-01', '2026-12-08', 7, 10.0000,
                80, 150, 20.0000, 'm1', 'SYNTHETIC_DEMO', '2026-11-29T08:00:00Z'
            )
        """), {"id": eid, "w": wv, "sc": sc, "sku": sku, "s": sid})

    # Direct SQL mutation of request_fingerprint must fail
    with pytest.raises(Exception, match="immutable"):
        with eng.begin() as conn:
            conn.execute(text("UPDATE promotion.portfolio_plan SET request_fingerprint = :fp WHERE plan_id = :id"), {"fp": "0" * 64, "id": pid})

    # Direct SQL UPDATE/DELETE on response_evidence must fail
    with pytest.raises(Exception, match="append-only"):
        with eng.begin() as conn:
            conn.execute(text("UPDATE promotion.response_evidence SET expected_demand = 999 WHERE evidence_id = :id"), {"id": eid})
    with pytest.raises(Exception, match="append-only"):
        with eng.begin() as conn:
            conn.execute(text("DELETE FROM promotion.response_evidence WHERE evidence_id = :id"), {"id": eid})


def test_sec3_sec4_untrusted_fixture_rejected_and_approval_fails_closed(monkeypatch):
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sc, sku, sid = f"r2s34-{tag}", "baseline", f"GHOST-R2-{tag}", f"S-{tag}"
    with eng.begin() as conn:
        env = EventEnvelope(
            event_id=uuid4(), event_type="promotion.campaign_plan.requested.v1", producer="untrusted",
            aggregate_type="promotion_request", aggregate_id=f"u-{tag}", aggregate_version=1,
            occurred_at=datetime(2026, 11, 29, 10, 0, tzinfo=UTC), available_at=datetime(2026, 11, 29, 10, 0, tzinfo=UTC),
            correlation_id=uuid4(), idempotency_key=f"u:{tag}", world_version=wv, scenario_id=sc,
            scope_key=f"{sku}:{sid}",
            payload=PromotionCampaignPlanRequestedPayload(
                campaign_ref=f"C-U-{tag}", sku=sku, category="snacks", store_scope=sid,
                window_start="2026-12-01", window_end="2026-12-08", business_date="2026-11-29",
                regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
                baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=500,
                incremental_fixed_cost=Decimal("20.00"), fixture_mode=True,
            ),
        )
        # Untrusted payload alone is rejected
        assert handle_promotion_event(conn, env).startswith("UNAUTHORIZED_FIXTURE_MODE:")

        # Trusted DI creates synthetic fixture rec, but operational APPROVAL must fail closed (STALE_PRODUCT_MISSING)!
        res = handle_promotion_event(conn, env, allow_fixture_mode=True)
        rid = UUID(res.split(":", 1)[1])
        chk = conn.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid}).scalar_one()

    monkeypatch.setenv("AUTH_MODE", "demo")
    get_settings.cache_clear()
    try:
        client = TestClient(app)
        # R3A.1 Section 6: Persistent fixture flag blocks approval EVEN before product lookup
        r_409 = client.post(
            f"/api/promotion/recommendations/{rid}/approve",
            headers={"X-UC4-Demo-Principal": "demo.category.director"},
            json={"decision": "APPROVED", "reason": "try approve ghost", "shown_checksum": chk, "acknowledged_estimate": True, "acknowledged_risks": True},
        )
        assert r_409.status_code == 409
        assert r_409.json()["detail"]["code"] == "FIXTURE_RECOMMENDATION_NOT_APPROVABLE"

        # Section 8: Viewer gets 403 on BOTH existing AND nonexistent recommendation IDs
        for target_id in (str(rid), "00000000-0000-0000-0000-000000000000"):
            rv = client.post(
                f"/api/promotion/recommendations/{target_id}/approve",
                headers={"X-UC4-Demo-Principal": "demo.viewer"},
                json={"decision": "APPROVED", "reason": "viewer attempt", "shown_checksum": chk, "acknowledged_estimate": True, "acknowledged_risks": True},
            )
            assert rv.status_code == 403
    finally:
        monkeypatch.delenv("AUTH_MODE", raising=False)
        get_settings.cache_clear()


def test_sec5_deterministic_response_evidence_selection_and_expiry():
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sc, sku, sid = f"r2s5-{tag}", "baseline", f"R2S5-{tag}", f"R2S5-S-{tag}"
    with eng.begin() as conn:
        bt, u, src, sf = _ref(conn)
        _seed_sku(conn, wv=wv, sku=sku, sid=sid, bt=bt, u=u, src=src, sf=sf)
        # Two competing model versions for same window/discount (v2 newer wins deterministically)
        for mv, dem, kc in (("m-v1", 140, "2026-11-28T08:00:00Z"), ("m-v2", 165, "2026-11-29T08:00:00Z")):
            conn.execute(text("""
                INSERT INTO promotion.response_evidence (
                    evidence_id, world_version, scenario_id, sku, store_scope,
                    window_start, window_end, duration_days, discount_pct,
                    baseline_units, expected_demand, incremental_fixed_cost,
                    model_version, evidence_origin, knowledge_cutoff
                ) VALUES (
                    :id, :w, :sc, :sku, :s, '2026-12-01', '2026-12-08', 7, 10.0000,
                    80, :dem, 20.0000, :mv, 'SYNTHETIC_DEMO', :kc
                )
            """), {"id": uuid4(), "w": wv, "sc": sc, "sku": sku, "s": sid, "dem": dem, "mv": mv, "kc": kc})
        # Expired window (must be excluded)
        conn.execute(text("""
            INSERT INTO promotion.response_evidence (
                evidence_id, world_version, scenario_id, sku, store_scope,
                window_start, window_end, duration_days, discount_pct,
                baseline_units, expected_demand, incremental_fixed_cost,
                model_version, evidence_origin, knowledge_cutoff
            ) VALUES (
                :id, :w, :sc, :sku, :s, '2026-11-01', '2026-11-08', 7, 10.0000,
                80, 150, 20.0000, 'm-exp', 'SYNTHETIC_DEMO', '2026-10-25T08:00:00Z'
            )
        """), {"id": uuid4(), "w": wv, "sc": sc, "sku": sku, "s": sid})

        d = _discover_category_skus(conn, world_version=wv, scenario_id=sc, category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC))
        assert d["candidates_built"] == 1
        assert d["_candidates"][0].economics.expected_demand_units == 165
