"""Phase 5.1-R3B.1V permanent regressions: V1 (atomic persistence), V2 (20-case strict source contract), V3 (recursive replay parity)."""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
import json
import os
import subprocess
import sys
from unittest.mock import patch
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from api.main import app
from contracts.promotion_source import (
    SOURCE_INPUTS_VERSION,
    SourceInputsValidationError,
    validate_financial_source_inputs,
)
from infra.db import get_engine
from infra.promotion_portfolio import create_planning_cycle, plan_and_persist_portfolio
from infra.promotion_store import PromotionConflictError
from infra.settings import get_settings
from scripts.plan_promotions import _build_candidates_from_db


def _seed_sku(conn, *, wv: str, sku: str, sid: str, cost: str = "6.0000", price: str = "10.00", on_hand: int = 500):
    conn.execute(text(
        "INSERT INTO core.store (store_id,name,region,format,source,world_version) "
        "VALUES (:s,:s,'SOUTH','SUPERMARKET','v_seed',:w) ON CONFLICT DO NOTHING"
    ), {"s": sid, "w": wv})
    conn.execute(text(
        "INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) "
        "VALUES (:sku,:sku,'snacks','NATIONAL',1,'kg',:c,'GBP',false,'v_seed',:w) ON CONFLICT DO NOTHING"
    ), {"sku": sku, "c": Decimal(cost), "w": wv})
    conn.execute(text(
        "INSERT INTO facts.our_price (sku,price_date,price,source,world_version) "
        "VALUES (:sku,'2026-11-29',:p,'v_seed',:w) ON CONFLICT DO NOTHING"
    ), {"sku": sku, "p": Decimal(price), "w": wv})
    conn.execute(text(
        "INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) "
        "VALUES (:sku,:s,'2026-11-29',:oh,'v_seed',:w) ON CONFLICT DO NOTHING"
    ), {"sku": sku, "s": sid, "oh": on_hand, "w": wv})


def _counts(conn, wv: str) -> dict[str, int]:
    return {
        "agent_run": conn.execute(text("SELECT count(*) FROM promotion.agent_run WHERE world_version=:w"), {"w": wv}).scalar_one(),
        "portfolio_plan": conn.execute(text("SELECT count(*) FROM promotion.portfolio_plan WHERE world_version=:w"), {"w": wv}).scalar_one(),
        "portfolio_line": conn.execute(text("SELECT count(*) FROM promotion.portfolio_line WHERE plan_id IN (SELECT plan_id FROM promotion.portfolio_plan WHERE world_version=:w)"), {"w": wv}).scalar_one(),
        "recommendation": conn.execute(text("SELECT count(*) FROM promotion.recommendation WHERE world_version=:w"), {"w": wv}).scalar_one(),
        "budget_reservation": conn.execute(text("SELECT count(*) FROM promotion.budget_reservation WHERE world_version=:w"), {"w": wv}).scalar_one(),
        "audit_log": conn.execute(text("SELECT count(*) FROM audit.log WHERE subject LIKE :p"), {"p": f"%"}).scalar_one(),
        "outbox": conn.execute(text("SELECT count(*) FROM events.outbox WHERE world_version=:w"), {"w": wv}).scalar_one(),
    }


def test_v1_atomic_portfolio_persistence_and_idempotency_recovery():
    """V1 A-H: Pre-write validation + savepoint guarantee zero orphans even when caller catches exception."""
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, s1, s2, sid, cyc = f"v1-{tag}", f"V1-1-{tag}", f"V1-2-{tag}", f"SV1-{tag}", f"CYC-V1-{tag}"
    with eng.begin() as conn:
        _seed_sku(conn, wv=wv, sku=s1, sid=sid)
        _seed_sku(conn, wv=wv, sku=s2, sid=sid)
        create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id="baseline", category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
        src_map = {}
        cands = _build_candidates_from_db(
            conn, world_version=wv, scenario_id="baseline", category="snacks",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            specs=[
                {"candidate_id": "C1", "sku": s1, "store_scope": sid, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "20.00"},
                {"candidate_id": "C2", "sku": s2, "store_scope": sid, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "20.00"},
            ],
            source_inputs_out=src_map,
        )

    ik = f"v1-ik-{tag}"
    # Caller catches exceptions and commits surrounding transaction — unrelated work must survive, portfolio writes must be 0!
    with eng.begin() as conn:
        before = _counts(conn, wv)
        # Unrelated valid write inside surrounding transaction
        conn.execute(text("INSERT INTO core.store (store_id,name,region,format,source,world_version) VALUES (:s,'Unrel','SOUTH','SUPERMARKET','v1_ok',:w)"), {"s": f"UNREL-{tag}", "w": wv})

        bad_inputs = [
            ("A_missing_first", {"C2": src_map["C2"]}, ValueError),
            ("B_missing_later", {"C1": src_map["C1"]}, ValueError),
            ("C_empty_dict", {"C1": {}, "C2": src_map["C2"]}, PromotionConflictError),
            ("D_malformed_decimal", {"C1": {**src_map["C1"], "unit_cost": "abc"}, "C2": src_map["C2"]}, PromotionConflictError),
            ("E_inconsistent_econ", {"C1": {**src_map["C1"], "promo_price": "99.00"}, "C2": src_map["C2"]}, PromotionConflictError),
        ]
        for label, sm, exc_cls in bad_inputs:
            with pytest.raises(exc_cls):
                plan_and_persist_portfolio(
                    conn, world_version=wv, scenario_id="baseline", category="snacks",
                    business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
                    candidates=cands, cycle_id=cyc, idempotency_key=ik, source_inputs_by_candidate_id=sm,
                )

        # F: Injected mid-loop failure after first candidate persisted -> savepoint rolls back ALL portfolio rows!
        real_persist_rec = __import__("infra.promotion_portfolio", fromlist=["persist_recommendation"]).persist_recommendation
        calls = {"n": 0}
        def boom_on_second(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("injected mid-loop failure")
            return real_persist_rec(*a, **kw)
        with patch("infra.promotion_portfolio.persist_recommendation", side_effect=boom_on_second):
            with pytest.raises(RuntimeError, match="injected mid-loop failure"):
                plan_and_persist_portfolio(
                    conn, world_version=wv, scenario_id="baseline", category="snacks",
                    business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
                    candidates=cands, cycle_id=cyc, idempotency_key=ik, source_inputs_by_candidate_id=src_map,
                )

    with eng.connect() as conn:
        after = _counts(conn, wv)
        assert after == before, f"Orphan rows leaked: before={before}, after={after}"
        assert conn.execute(text("SELECT count(*) FROM core.store WHERE store_id=:s"), {"s": f"UNREL-{tag}"}).scalar_one() == 1

    # H: Idempotency key was NOT poisoned — retry with corrected evidence succeeds cleanly!
    with eng.begin() as conn:
        ok = plan_and_persist_portfolio(
            conn, world_version=wv, scenario_id="baseline", category="snacks",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            candidates=cands, cycle_id=cyc, idempotency_key=ik, source_inputs_by_candidate_id=src_map,
        )
        assert ok["persisted"] is True and ok["replayed"] is False and ok["selected_count"] == 2


def test_v2_strict_financial_source_contract_all_20_cases():
    """V2: All 20 mandatory financial source-input validation cases."""
    base_unfunded = {
        "source_inputs_version": SOURCE_INPUTS_VERSION,
        "regular_price": "10.0000",
        "promo_price": "9.0000",
        "unit_cost": "6.0000",
        "currency": "GBP",
        "funding_verified": False,
        "funding_id": None,
        "funding_per_unit": "0.0000",
        "funding_cap": None,
    }
    base_funded = {
        **base_unfunded,
        "funding_verified": True,
        "funding_id": str(uuid4()),
        "funding_per_unit": "0.4000",
        "funding_cap": "100.0000",
    }

    bad_cases = [
        ("01_empty", {}, {}),
        ("02_currency_only", {"currency": "GBP"}, {}),
        ("03_missing_cost", {k: v for k, v in base_unfunded.items() if k != "unit_cost"}, {}),
        ("04_missing_reg", {k: v for k, v in base_unfunded.items() if k != "regular_price"}, {}),
        ("05_missing_promo", {k: v for k, v in base_unfunded.items() if k != "promo_price"}, {}),
        ("06_malformed_decimal", {**base_unfunded, "unit_cost": "not-a-number"}, {}),
        ("07_bool_money", {**base_unfunded, "unit_cost": True}, {}),
        ("08_nan_money", {**base_unfunded, "unit_cost": "NaN"}, {}),
        ("08b_inf_money", {**base_unfunded, "unit_cost": "Infinity"}, {}),
        ("09_negative_money", {**base_unfunded, "unit_cost": "-1.00"}, {}),
        ("10_five_dp_cost", {**base_unfunded, "unit_cost": "6.00001"}, {}),
        ("11_promo_mismatch", {**base_unfunded, "promo_price": "99.00"}, {"expected_promo_price": Decimal("9.00")}),
        ("12_verified_no_fid", {**base_unfunded, "funding_verified": True, "funding_id": None}, {}),
        ("13_material_funding_missing", base_unfunded, {"expected_funding_applied": Decimal("20.00")}),
        ("14_fid_not_verified", {**base_unfunded, "funding_id": str(uuid4()), "funding_verified": False}, {}),
        ("15_invalid_funding_cap", {**base_funded, "funding_cap": "-5.00"}, {}),
        ("15b_invalid_fpu", {**base_funded, "funding_per_unit": "0.12345"}, {}),
        ("16_currency_mismatch", {**base_unfunded, "currency": "EUR"}, {"expected_currency": "GBP"}),
        ("17_reg_econ_mismatch", {**base_unfunded, "regular_price": "12.00"}, {"expected_regular_price": Decimal("10.00")}),
        ("18_unsupported_version", {**base_unfunded, "source_inputs_version": "source_inputs_v999"}, {}),
    ]
    for label, payload, kw in bad_cases:
        with pytest.raises(SourceInputsValidationError, label if False else None):
            validate_financial_source_inputs(payload, **kw)

    # 19: Valid unfunded recommendation
    v_unfunded = validate_financial_source_inputs(
        base_unfunded, expected_currency="GBP", expected_regular_price=Decimal("10.00"),
        expected_promo_price=Decimal("9.00"), expected_funding_applied=Decimal("0.00"),
    )
    assert v_unfunded.unit_cost == Decimal("6.0000") and v_unfunded.funding_verified is False

    # 20: Valid fully funded recommendation
    v_funded = validate_financial_source_inputs(
        base_funded, expected_currency="GBP", expected_regular_price=Decimal("10.00"),
        expected_promo_price=Decimal("9.00"), expected_funding_applied=Decimal("60.00"),
    )
    assert v_funded.funding_verified is True and v_funded.funding_per_unit == Decimal("0.4000")


def test_v2_malformed_decimal_returns_http_409_not_500(monkeypatch):
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sku, sid, cyc = f"v2h-{tag}", f"V2H-{tag}", f"SV2H-{tag}", f"CV2H-{tag}"
    with eng.begin() as conn:
        _seed_sku(conn, wv=wv, sku=sku, sid=sid)
        create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id="baseline", category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
        src = {}
        c = _build_candidates_from_db(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), specs=[{"candidate_id": "V2H-1", "sku": sku, "store_scope": sid, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "20.00"}], source_inputs_out=src)
        p = plan_and_persist_portfolio(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), candidates=c, cycle_id=cyc, idempotency_key=f"v2h-{tag}", source_inputs_by_candidate_id=src)
        rid = UUID(p["recommendation_ids"]["V2H-1"])
        conn.execute(text("ALTER TABLE promotion.recommendation DISABLE TRIGGER USER"))
        try:
            conn.execute(text("""
                UPDATE promotion.recommendation
                SET source_inputs_json = '{"source_inputs_version":"source_inputs_v1","regular_price":"10.00","promo_price":"9.00","unit_cost":"bad-dec","currency":"GBP"}'::jsonb
                WHERE recommendation_id = :id
            """), {"id": rid})
        finally:
            conn.execute(text("ALTER TABLE promotion.recommendation ENABLE TRIGGER USER"))
        chk = conn.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid}).scalar_one()

    monkeypatch.setenv("AUTH_MODE", "demo")
    get_settings.cache_clear()
    try:
        client = TestClient(app)
        resp = client.post(
            f"/api/promotion/recommendations/{rid}/approve",
            headers={"X-UC4-Demo-Principal": "demo.category.director"},
            json={"decision": "APPROVED", "reason": "malformed decimal must 409", "shown_checksum": chk, "acknowledged_estimate": True, "acknowledged_risks": True},
        )
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "INVALID_SOURCE_INPUTS"
    finally:
        monkeypatch.delenv("AUTH_MODE", raising=False)
        get_settings.cache_clear()


def _assert_recursive_schema_equal(a, b, path="$", ignore=frozenset({"$.portfolio.replayed", "$.portfolio.status"})):
    if path in ignore:
        return
    assert type(a) is type(b), f"Type mismatch at {path}: {type(a).__name__} vs {type(b).__name__}"
    if isinstance(a, dict):
        assert set(a.keys()) == set(b.keys()), f"Key mismatch at {path}: {sorted(set(a)^set(b))}"
        for k in a:
            _assert_recursive_schema_equal(a[k], b[k], f"{path}.{k}", ignore)
    elif isinstance(a, list):
        assert len(a) == len(b), f"List length mismatch at {path}"
        for i, (xa, xb) in enumerate(zip(a, b)):
            _assert_recursive_schema_equal(xa, xb, f"{path}[{i}]", ignore)
    else:
        assert a == b, f"Value mismatch at {path}: {a!r} vs {b!r}"


def test_v3_recursive_discovery_replay_parity(monkeypatch):
    """V3: Initial and replayed --discover --persist match recursively across every nested key, type, and immutable value."""
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sku, sid, cyc = f"v3-{tag}", f"V3-{tag}", f"SV3-{tag}", f"CV3-{tag}"
    with eng.begin() as conn:
        _seed_sku(conn, wv=wv, sku=sku, sid=sid, cost="6.0050")
        create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id="baseline", category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
        conn.execute(text("""
            INSERT INTO promotion.response_evidence (
                evidence_id, world_version, scenario_id, sku, store_scope,
                window_start, window_end, duration_days, discount_pct,
                baseline_units, expected_demand, incremental_fixed_cost,
                model_version, evidence_origin, knowledge_cutoff
            ) VALUES (
                :id, :w, 'baseline', :sku, :s, '2026-12-01', '2026-12-08', 7, 10.0000,
                80, 150, 20.0000, 'm-v3', 'SYNTHETIC_DEMO', '2026-11-29T08:00:00Z'
            )
        """), {"id": uuid4(), "w": wv, "sku": sku, "s": sid})

    env = {**os.environ, "DATABASE_URL": get_settings().database_url}
    cmd = [sys.executable, "-m", "scripts.plan_promotions", "--world-version", wv, "--scenario-id", "baseline", "--category", "snacks", "--cycle-id", cyc, "--business-date", "2026-11-29", "--discover", "--persist", "--idempotency-key", f"v3-{tag}"]
    o1 = json.loads(subprocess.check_output(cmd, env=env, text=True))
    # Mutate inventory & cost before replay
    with eng.begin() as conn:
        conn.execute(text("UPDATE facts.stock_snapshot SET on_hand = 5 WHERE sku=:sku AND world_version=:w"), {"sku": sku, "w": wv})
        conn.execute(text("UPDATE core.product SET cost = 9.5000 WHERE sku=:sku AND world_version=:w"), {"sku": sku, "w": wv})
    o2 = json.loads(subprocess.check_output(cmd, env=env, text=True))
    _assert_recursive_schema_equal(o1, o2)
    assert o1["portfolio"]["replayed"] is False and o2["portfolio"]["replayed"] is True
    assert "solver_used" in o1["portfolio"] and "solver_used" in o2["portfolio"]
    assert "is_optimal_proven" in o1["portfolio"] and "is_optimal_proven" in o2["portfolio"]
    assert "status" in o1["portfolio"] and "status" in o2["portfolio"]
