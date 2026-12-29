"""Phase 5.1-R3A permanent regression tests: caller-intent idempotency, migration 026,
mandatory financial reversal (cost 6.00 -> 8.50), discovery provenance, and fixture isolation.
"""
from __future__ import annotations

from datetime import UTC, date, datetime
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


def _seed_sku(conn, *, wv: str, sku: str, sid: str, cost: str = "6.00", price: str = "10.00", on_hand: int = 500, category: str = "snacks"):
    pr = conn.execute(text("SELECT brand_tier, unit, source FROM core.product LIMIT 1")).mappings().first()
    sf = conn.execute(text("SELECT DISTINCT format FROM core.store LIMIT 1")).scalar_one()
    conn.execute(text("INSERT INTO core.store (store_id,name,region,format,source,world_version) VALUES (:s,:s,'North',:f,:src,:w) ON CONFLICT DO NOTHING"), {"s": sid, "f": sf, "src": pr["source"], "w": wv})
    conn.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES (:sku,:sku,:cat,:bt,1,:u,:c,'GBP',false,:src,:w) ON CONFLICT DO NOTHING"), {"sku": sku, "cat": category, "bt": pr["brand_tier"], "u": pr["unit"], "c": Decimal(cost), "src": pr["source"], "w": wv})
    conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',:p,:src,:w) ON CONFLICT DO NOTHING"), {"sku": sku, "p": Decimal(price), "src": pr["source"], "w": wv})
    conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',:oh,:src,:w) ON CONFLICT DO NOTHING"), {"sku": sku, "s": sid, "oh": on_hand, "src": pr["source"], "w": wv})


def test_r3a_caller_intent_idempotency_across_db_mutations_and_raw_stock(tmp_path: Path):
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sc, sku, sid, cyc, ik = f"r3a-ci-{tag}", "baseline", f"R3A-CI-{tag}", f"S-CI-{tag}", f"CYC-CI-{tag}", f"r3a-cli-{tag}"
    with eng.begin() as conn:
        _seed_sku(conn, wv=wv, sku=sku, sid=sid, cost="6.00", price="10.00", on_hand=500)
        create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id=sc, category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))

    spec_base = {
        "candidate_id": "CI-1", "sku": sku, "store_scope": sid,
        "window_start": "2026-12-01", "window_end": "2026-12-08",
        "promo_price": "9.00", "baseline_fulfilled_units": 80,
        "expected_demand_units": 150, "available_stock_units": 500,
        "incremental_fixed_cost": "20.00",
    }
    cfile = tmp_path / "ci.json"
    cfile.write_text(json.dumps([spec_base]), encoding="utf-8")
    env = {**os.environ, "DATABASE_URL": get_settings().database_url}
    cmd = [
        sys.executable, "-m", "scripts.plan_promotions",
        "--world-version", wv, "--scenario-id", sc, "--category", "snacks",
        "--cycle-id", cyc, "--business-date", "2026-11-29",
        "--candidates-json", str(cfile), "--idempotency-key", ik, "--persist",
    ]
    out1 = json.loads(subprocess.check_output(cmd, env=env, text=True))
    assert out1["persisted"] is True and out1["replayed"] is False
    assert out1["request_fingerprint_version"] == "caller_intent_v1"

    # Mutate BOTH inventory (500 -> 120) AND unit cost (6.00 -> 8.50) in DB
    with eng.begin() as conn:
        conn.execute(text("UPDATE facts.stock_snapshot SET on_hand = 120 WHERE sku = :sku AND store_id = :s AND world_version = :w"), {"sku": sku, "s": sid, "w": wv})
        conn.execute(text("UPDATE core.product SET cost = 8.50 WHERE sku = :sku AND world_version = :w"), {"sku": sku, "w": wv})

    # Identical CLI replay MUST return original plan_id even after DB mutations!
    out2 = json.loads(subprocess.check_output(cmd, env=env, text=True))
    assert out2["replayed"] is True
    assert out2["plan_id"] == out1["plan_id"]
    assert out2["recommendation_ids"] == out1["recommendation_ids"]

    # Equivalent decimal representation ("9.0" / "20.0") MUST replay cleanly!
    cfile_eq = tmp_path / "ci_eq.json"
    cfile_eq.write_text(json.dumps([{**spec_base, "promo_price": "9.0", "incremental_fixed_cost": "20.0"}]), encoding="utf-8")
    cmd_eq = [*cmd[:cmd.index("--candidates-json") + 1], str(cfile_eq), *cmd[cmd.index("--candidates-json") + 2:]]
    out_eq = json.loads(subprocess.check_output(cmd_eq, env=env, text=True))
    assert out_eq["replayed"] is True and out_eq["plan_id"] == out1["plan_id"]

    # Changed raw caller stock limit (500 -> 999) MUST conflict instead of collapsing!
    cfile_diff = tmp_path / "ci_diff.json"
    cfile_diff.write_text(json.dumps([{**spec_base, "available_stock_units": 999}]), encoding="utf-8")
    cmd_diff = [*cmd[:cmd.index("--candidates-json") + 1], str(cfile_diff), *cmd[cmd.index("--candidates-json") + 2:]]
    proc = subprocess.run(cmd_diff, env=env, capture_output=True, text=True)
    assert proc.returncode != 0
    assert "differing request_fingerprint" in (proc.stderr + proc.stdout)


def test_r3a_mandatory_financial_reversal_cost_increase_blocks_approval(monkeypatch):
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sc, sku, sid, cyc = f"r3a-rev-{tag}", "baseline", f"R3A-REV-{tag}", f"S-REV-{tag}", f"CYC-REV-{tag}"
    with eng.begin() as conn:
        _seed_sku(conn, wv=wv, sku=sku, sid=sid, cost="6.00", price="10.00", on_hand=500)
        create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id=sc, category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
        src_rev = {}
        c = _build_candidates_from_db(
            conn, world_version=wv, scenario_id=sc, category="snacks",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            specs=[{"candidate_id": "REV-1", "sku": sku, "store_scope": sid, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "20.00"}],
            source_inputs_out=src_rev,
        )
        # Independent Decimal oracle: original cost 6.00 -> (9-6)*150 - 20 - (10-6)*80 = 430 - 320 = +110.00
        assert c[0].economics.delta_vs_baseline == Decimal("110.00")
        p = plan_and_persist_portfolio(conn, world_version=wv, scenario_id=sc, category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), candidates=c, cycle_id=cyc, idempotency_key=f"rev-{tag}", source_inputs_by_candidate_id=src_rev)
        rid = UUID(p["recommendation_ids"]["REV-1"])
        chk = conn.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid}).scalar_one()

        # Increase unit cost 6.00 -> 8.50: (9-8.5)*150 - 20 - (10-8.5)*80 = 55 - 120 = -65.00
        revised_oracle = (Decimal("9.00") - Decimal("8.50")) * 150 - Decimal("20.00") - (Decimal("10.00") - Decimal("8.50")) * 80
        assert revised_oracle == Decimal("-65.00")
        conn.execute(text("UPDATE core.product SET cost = 8.50 WHERE sku = :sku AND world_version = :w"), {"sku": sku, "w": wv})

    monkeypatch.setenv("AUTH_MODE", "demo")
    get_settings.cache_clear()
    try:
        client = TestClient(app)
        resp = client.post(
            f"/api/promotion/recommendations/{rid}/approve",
            headers={"X-UC4-Demo-Principal": "demo.category.director"},
            json={"decision": "APPROVED", "reason": "try approve after cost jump", "shown_checksum": chk, "acknowledged_estimate": True, "acknowledged_risks": True},
        )
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "STALE_UNIT_COST_CHANGED"
    finally:
        monkeypatch.delenv("AUTH_MODE", raising=False)
        get_settings.cache_clear()


def test_r3a_migration_026_version_immutability_and_discovery_provenance():
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sc, sku, sid, cyc = f"r3a-prov-{tag}", "baseline", f"R3A-P-{tag}", f"S-P-{tag}", f"CYC-P-{tag}"
    eid = uuid4()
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
                80, 150, 20.0000, 'resp-v3a', 'SYNTHETIC_DEMO', '2026-11-29T08:00:00Z'
            )
        """), {"id": eid, "w": wv, "sc": sc, "sku": sku, "s": sid})

    # --discover --dry-run must execute solver with ZERO persisted business rows
    env = {**os.environ, "DATABASE_URL": get_settings().database_url}
    cmd_dry = [
        sys.executable, "-m", "scripts.plan_promotions",
        "--world-version", wv, "--scenario-id", sc, "--category", "snacks",
        "--cycle-id", cyc, "--business-date", "2026-11-29", "--discover", "--dry-run",
    ]
    dry_out = json.loads(subprocess.check_output(cmd_dry, env=env, text=True))
    assert dry_out["candidates_built"] == 1
    assert dry_out["portfolio"]["persisted"] is False
    assert dry_out["portfolio"]["selected_count"] == 1

    # --discover --persist stores full candidate response_provenance on portfolio_line
    cmd_pers = [
        sys.executable, "-m", "scripts.plan_promotions",
        "--world-version", wv, "--scenario-id", sc, "--category", "snacks",
        "--cycle-id", cyc, "--business-date", "2026-11-29", "--discover", "--persist",
        "--idempotency-key", f"disc-p-{tag}",
    ]
    pers_out = json.loads(subprocess.check_output(cmd_pers, env=env, text=True))
    pid = UUID(pers_out["portfolio"]["plan_id"])
    with eng.connect() as conn:
        line = conn.execute(text("SELECT response_provenance FROM promotion.portfolio_line WHERE plan_id = :pid"), {"pid": pid}).scalar_one()
        assert line["evidence_id"] == str(eid)
        assert line["model_version"] == "resp-v3a"
        assert line["evidence_origin"] == "SYNTHETIC_DEMO"

    # Mutating request_fingerprint_version must be rejected by migration 026 trigger
    with pytest.raises(Exception, match="immutable"):
        with eng.begin() as conn:
            conn.execute(text("UPDATE promotion.portfolio_plan SET request_fingerprint_version = 'legacy_v0' WHERE plan_id = :pid"), {"pid": pid})
