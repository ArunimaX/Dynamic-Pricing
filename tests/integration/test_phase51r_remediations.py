"""Permanent Phase 5.1-R regression tests (R01-R05) against live PostgreSQL 16."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from agents.promotion.consumer import handle_promotion_event
from agents.promotion.data import load_promotion_evidence
from api.main import app
from contracts.events import EventEnvelope, PromotionCampaignPlanRequestedPayload
from engines.promotion import generate_promotion_grid
from infra.db import get_engine
from infra.promotion_portfolio import create_planning_cycle, plan_and_persist_portfolio
from infra import promotion_store
from infra.settings import get_settings
from scripts.plan_promotions import _build_candidates_from_db, _discover_category_skus


def _ref_vals(conn):
    pr = conn.execute(text("SELECT brand_tier, unit, source FROM core.product LIMIT 1")).mappings().first()
    sf = conn.execute(text("SELECT DISTINCT format FROM core.store LIMIT 1")).scalar_one()
    return pr["brand_tier"], pr["unit"], pr["source"], sf


def _seed_store(conn, sid: str, wv: str, sf: str, src: str):
    conn.execute(
        text(
            "INSERT INTO core.store (store_id, name, region, format, source, world_version) "
            "VALUES (:s, :n, 'North', :f, :src, :w) ON CONFLICT DO NOTHING"
        ),
        {"s": sid, "n": sid, "f": sf, "src": src, "w": wv},
    )


def _seed_product(conn, sku: str, wv: str, bt: str, unit: str, src: str, category: str = "snacks", cost: str = "6.00"):
    conn.execute(
        text(
            "INSERT INTO core.product (sku, name, category, brand_tier, pack_size, unit, cost, currency, is_kvi, source, world_version) "
            "VALUES (:sku, :n, :cat, :bt, 1, :u, :c, 'GBP', false, :src, :w) ON CONFLICT DO NOTHING"
        ),
        {"sku": sku, "n": sku, "cat": category, "bt": bt, "u": unit, "c": Decimal(cost), "src": src, "w": wv},
    )


def _make_promo_env(*, wv: str, sc: str, sku: str, sid: str, cref: str, stock: int = 10000, fixture_mode: bool = False):
    return EventEnvelope(
        event_id=uuid4(),
        event_type="promotion.campaign_plan.requested.v1",
        producer="phase51r-test",
        aggregate_type="promotion_request",
        aggregate_id=f"req-{uuid4().hex[:8]}",
        aggregate_version=1,
        occurred_at=datetime(2026, 11, 29, 10, 0, tzinfo=UTC),
        available_at=datetime(2026, 11, 29, 10, 0, tzinfo=UTC),
        correlation_id=uuid4(),
        idempotency_key=f"p51r:{uuid4().hex}",
        world_version=wv,
        scenario_id=sc,
        scope_key=f"{sku}:{sid}",
        payload=PromotionCampaignPlanRequestedPayload(
            campaign_ref=cref,
            sku=sku,
            category="snacks",
            store_scope=sid,
            window_start="2026-12-01",
            window_end="2026-12-08",
            business_date="2026-11-29",
            regular_price=Decimal("10.00"),
            promo_price=Decimal("9.00"),
            unit_cost=Decimal("6.00"),
            baseline_fulfilled_units=80,
            expected_demand_units=150,
            available_stock_units=stock,
            incremental_fixed_cost=Decimal("20.00"),
            fixture_mode=fixture_mode,
        ),
    )


def test_r01_missing_and_incomplete_inventory_fail_closed():
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sc = f"r01-{tag}", "baseline"
    with eng.begin() as conn:
        bt, u, src, sf = _ref_vals(conn)
        s1, s2 = f"R01-S1-{tag}", f"R01-S2-{tag}"
        _seed_store(conn, s1, wv, sf, src)
        _seed_store(conn, s2, wv, sf, src)

        # 1. Missing stock
        sku_miss = f"R01-MISS-{tag}"
        _seed_product(conn, sku_miss, wv, bt, u, src)
        conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',10.00,:src,:w)"), {"sku": sku_miss, "src": src, "w": wv})
        res = handle_promotion_event(conn, _make_promo_env(wv=wv, sc=sc, sku=sku_miss, sid=s1, cref="C-MISS", stock=10000))
        assert res.startswith("INSUFFICIENT_INVENTORY_EVIDENCE:")

        # 2. Zero stock (valid observation = 0)
        sku_zero = f"R01-ZERO-{tag}"
        _seed_product(conn, sku_zero, wv, bt, u, src)
        conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',10.00,:src,:w)"), {"sku": sku_zero, "src": src, "w": wv})
        conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',0,:src,:w)"), {"sku": sku_zero, "s": s1, "src": src, "w": wv})
        ev_z = load_promotion_evidence(conn, sku=sku_zero, world_version=wv, scenario_id=sc, business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), store_scope=s1)
        assert ev_z.stock_complete is True
        assert ev_z.available_stock_units == 0
        # Also verify consumer handles genuine zero stock with zero baseline cleanly
        zero_env = _make_promo_env(wv=wv, sc=sc, sku=sku_zero, sid=s1, cref="C-ZERO", stock=10000)
        zero_env = zero_env.model_copy(update={"payload": zero_env.payload.model_copy(update={"baseline_fulfilled_units": 0})})
        res_z = handle_promotion_event(conn, zero_env)
        rid_z = UUID(res_z.split(":", 1)[1])
        assert conn.execute(text("SELECT available_stock_units FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid_z}).scalar_one() == 0

        # 3. Future-only stock
        sku_fut = f"R01-FUT-{tag}"
        _seed_product(conn, sku_fut, wv, bt, u, src)
        conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',10.00,:src,:w)"), {"sku": sku_fut, "src": src, "w": wv})
        conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-12-10',500,:src,:w)"), {"sku": sku_fut, "s": s1, "src": src, "w": wv})
        assert handle_promotion_event(conn, _make_promo_env(wv=wv, sc=sc, sku=sku_fut, sid=s1, cref="C-FUT", stock=10000)).startswith("INSUFFICIENT_INVENTORY_EVIDENCE:")

        # 4. Incomplete national ALL stock (only s1 has stock, s2 missing)
        sku_part = f"R01-PART-{tag}"
        _seed_product(conn, sku_part, wv, bt, u, src)
        conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',10.00,:src,:w)"), {"sku": sku_part, "src": src, "w": wv})
        conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',200,:src,:w)"), {"sku": sku_part, "s": s1, "src": src, "w": wv})
        ev_part = load_promotion_evidence(conn, sku=sku_part, world_version=wv, scenario_id=sc, business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), store_scope="ALL")
        assert ev_part.stock_complete is False
        assert ev_part.available_stock_units is None
        assert ev_part.observed_locations == (s1,)
        assert ev_part.missing_locations == (s2,)
        assert "INCOMPLETE_STOCK_COVERAGE" in ev_part.missing_reasons
        assert handle_promotion_event(conn, _make_promo_env(wv=wv, sc=sc, sku=sku_part, sid="ALL", cref="C-PART", stock=10000)).startswith("INSUFFICIENT_INVENTORY_EVIDENCE:")

        # 5. Missing location
        assert handle_promotion_event(conn, _make_promo_env(wv=wv, sc=sc, sku=sku_part, sid="NO-SUCH-STORE", cref="C-NOLOC", stock=10000)).startswith("INSUFFICIENT_LOCATION_EVIDENCE:")

        # 6. Unknown product without fixture_mode fails closed; untrusted payload fixture_mode rejected; trusted DI fixture succeeds
        assert handle_promotion_event(conn, _make_promo_env(wv=wv, sc=sc, sku=f"GHOST-{tag}", sid=s1, cref="C-GHOST", stock=10000, fixture_mode=False)).startswith("INSUFFICIENT_PRODUCT_EVIDENCE:")
        assert handle_promotion_event(conn, _make_promo_env(wv=wv, sc=sc, sku=f"GHOST-{tag}", sid=s1, cref="C-UNAUTH-FIX", stock=10000, fixture_mode=True)).startswith("UNAUTHORIZED_FIXTURE_MODE:")
        res_fix = handle_promotion_event(conn, _make_promo_env(wv=wv, sc=sc, sku=f"GHOST-{tag}", sid=s1, cref="C-FIX", stock=10000, fixture_mode=True), allow_fixture_mode=True)
        assert res_fix.startswith("PROMO_REC:")

        # 7. Forged caller stock capped by DB stock + 8. Reservations reduce usable ATP
        sku_resv = f"R01-RESV-{tag}"
        _seed_product(conn, sku_resv, wv, bt, u, src)
        conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',10.00,:src,:w)"), {"sku": sku_resv, "src": src, "w": wv})
        conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',120,:src,:w)"), {"sku": sku_resv, "s": s1, "src": src, "w": wv})
        conn.execute(
            text("INSERT INTO inventory.location (location_id, name, location_type, region, store_id, is_active, source, world_version, scenario_id) VALUES (:s, :s, 'STORE', 'North', :s, true, 'synth-test', :w, :sc) ON CONFLICT DO NOTHING"),
            {"s": s1, "w": wv, "sc": sc},
        )
        conn.execute(
            text(
                "INSERT INTO inventory.reservation ("
                "reservation_id, idempotency_key, sku, location_id, quantity, "
                "created_at, available_at, purpose, source_ref, status, source_system, world_version, scenario_id"
                ") VALUES ("
                ":id, :ik, :sku, :s, 30, '2026-11-29T08:00:00Z', '2026-11-29T08:00:00Z', "
                "'ORDER_HOLD', 'ref-hold-1', 'ACTIVE', 'synth-test', :w, :sc)"
            ),
            {"id": uuid4(), "ik": f"resv-{tag}", "sku": sku_resv, "s": s1, "w": wv, "sc": sc},
        )
        ev_r = load_promotion_evidence(conn, sku=sku_resv, world_version=wv, scenario_id=sc, business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), store_scope=s1)
        assert ev_r.stock_complete is True
        assert ev_r.available_stock_units == 90


def test_r02_portfolio_stock_reconciliation_and_approval_revalidation(monkeypatch):
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sc, sku, sid, cyc = f"r02-{tag}", "baseline", f"R02-SKU-{tag}", f"R02-S1-{tag}", f"CYC-R02-{tag}"
    with eng.begin() as conn:
        bt, u, src, sf = _ref_vals(conn)
        _seed_store(conn, sid, wv, sf, src)
        _seed_product(conn, sku, wv, bt, u, src)
        conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',10.00,:src,:w)"), {"sku": sku, "src": src, "w": wv})
        conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',100,:src,:w)"), {"sku": sku, "s": sid, "src": src, "w": wv})
        create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id=sc, category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
        cands = _build_candidates_from_db(
            conn, world_version=wv, scenario_id=sc, category="snacks",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            specs=[{
                "candidate_id": "R02-C1", "sku": sku, "store_scope": sid,
                "window_start": "2026-12-01", "window_end": "2026-12-08",
                "promo_price": "9.00", "baseline_fulfilled_units": 80,
                "expected_demand_units": 150, "available_stock_units": 10000,
                "incremental_fixed_cost": "20.00",
            }],
        )
        assert len(cands) == 1
        c = cands[0]
        assert c.economics.available_stock_units == 100
        assert c.economics.fulfilled_units == 100
        assert c.economics.baseline_contribution == Decimal("320.00")
        assert c.economics.net_contribution == Decimal("280.00")
        assert c.economics.delta_vs_baseline == Decimal("-40.00")
        assert c.eligible is False
        p = plan_and_persist_portfolio(
            conn, world_version=wv, scenario_id=sc, category="snacks",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            candidates=cands, cycle_id=cyc, idempotency_key=f"r02-ik-{tag}",
        )
        assert p["selected_count"] == 0
        assert p["recommendation_ids"] == {}

        # Also test approval-time STALE_INVENTORY_EVIDENCE via HTTP 409
        sku2 = f"R02-DRIFT-{tag}"
        _seed_product(conn, sku2, wv, bt, u, src)
        conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',10.00,:src,:w)"), {"sku": sku2, "src": src, "w": wv})
        conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',500,:src,:w)"), {"sku": sku2, "s": sid, "src": src, "w": wv})
        src2 = {}
        cands2 = _build_candidates_from_db(
            conn, world_version=wv, scenario_id=sc, category="snacks",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            specs=[{
                "candidate_id": "R02-C2", "sku": sku2, "store_scope": sid,
                "window_start": "2026-12-01", "window_end": "2026-12-08",
                "promo_price": "9.00", "baseline_fulfilled_units": 80,
                "expected_demand_units": 150, "available_stock_units": 500,
                "incremental_fixed_cost": "20.00",
            }],
            source_inputs_out=src2,
        )
        p2 = plan_and_persist_portfolio(
            conn, world_version=wv, scenario_id=sc, category="snacks",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            candidates=cands2, cycle_id=cyc, idempotency_key=f"r02-drift-{tag}",
            source_inputs_by_candidate_id=src2,
        )
        rid2 = p2["recommendation_ids"]["R02-C2"]
        chk2 = conn.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": UUID(rid2)}).scalar_one()
        # Simulate stock dropping below recommended stock before approval
        conn.execute(text("UPDATE facts.stock_snapshot SET on_hand = 50 WHERE sku = :sku AND store_id = :s AND world_version = :w"), {"sku": sku2, "s": sid, "w": wv})

    monkeypatch.setenv("AUTH_MODE", "demo")
    get_settings.cache_clear()
    try:
        client = TestClient(app)
        resp = client.post(
            f"/api/promotion/recommendations/{rid2}/approve",
            headers={"X-UC4-Demo-Principal": "demo.category.director"},
            json={
                "decision": "APPROVED", "reason": "attempt stale stock approve",
                "shown_checksum": chk2, "acknowledged_estimate": True, "acknowledged_risks": True,
            },
        )
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "STALE_INVENTORY_EVIDENCE"
    finally:
        monkeypatch.delenv("AUTH_MODE", raising=False)
        get_settings.cache_clear()


def test_r03_portfolio_idempotency_after_approval_and_conflict():
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sc, sku, sid, cyc, ik = f"r03-{tag}", "baseline", f"R03-SKU-{tag}", f"R03-S1-{tag}", f"CYC-R03-{tag}", f"audit51-{tag}"
    with eng.begin() as conn:
        bt, u, src, sf = _ref_vals(conn)
        _seed_store(conn, sid, wv, sf, src)
        _seed_product(conn, sku, wv, bt, u, src)
        conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',10.00,:src,:w)"), {"sku": sku, "src": src, "w": wv})
        conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',500,:src,:w)"), {"sku": sku, "s": sid, "src": src, "w": wv})
        create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id=sc, category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
        src_r03 = {}
        cands = _build_candidates_from_db(
            conn, world_version=wv, scenario_id=sc, category="snacks",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            specs=[{
                "candidate_id": "R03-C1", "sku": sku, "store_scope": sid,
                "window_start": "2026-12-01", "window_end": "2026-12-08",
                "promo_price": "9.00", "baseline_fulfilled_units": 80,
                "expected_demand_units": 150, "available_stock_units": 500,
                "incremental_fixed_cost": "20.00",
            }],
            source_inputs_out=src_r03,
        )
        p1 = plan_and_persist_portfolio(
            conn, world_version=wv, scenario_id=sc, category="snacks",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            candidates=cands, cycle_id=cyc, idempotency_key=ik,
            source_inputs_by_candidate_id=src_r03,
        )
        # Immediate replay
        p_imm = plan_and_persist_portfolio(
            conn, world_version=wv, scenario_id=sc, category="snacks",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            candidates=cands, cycle_id=cyc, idempotency_key=ik,
            source_inputs_by_candidate_id=src_r03,
        )
        assert p_imm["replayed"] is True and p_imm["plan_id"] == p1["plan_id"]

        rid = UUID(p1["recommendation_ids"]["R03-C1"])
        chk = conn.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid}).scalar_one()
        promotion_store.record_decision(
            conn, recommendation_id=rid, decision="APPROVED", decided_by="dir",
            decided_role="category_director", reason="approve own rec", shown_checksum=chk,
            acknowledged_estimate=True, acknowledged_risks=True,
        )
        # Replay AFTER approval must succeed and return original plan_id with zero duplicates
        p_after = plan_and_persist_portfolio(
            conn, world_version=wv, scenario_id=sc, category="snacks",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            candidates=cands, cycle_id=cyc, idempotency_key=ik,
            source_inputs_by_candidate_id=src_r03,
        )
        assert p_after["replayed"] is True
        assert p_after["plan_id"] == p1["plan_id"]
        assert p_after["recommendation_ids"] == p1["recommendation_ids"]

        # Modified request under same idempotency_key must still raise conflict
        cands_mod = _build_candidates_from_db(
            conn, world_version=wv, scenario_id=sc, category="snacks",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            specs=[{
                "candidate_id": "R03-C1", "sku": sku, "store_scope": sid,
                "window_start": "2026-12-01", "window_end": "2026-12-08",
                "promo_price": "9.00", "baseline_fulfilled_units": 80,
                "expected_demand_units": 160, "available_stock_units": 500,
                "incremental_fixed_cost": "20.00",
            }],
        )
        with pytest.raises(promotion_store.PromotionConflictError):
            plan_and_persist_portfolio(
                conn, world_version=wv, scenario_id=sc, category="snacks",
                business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
                candidates=cands_mod, cycle_id=cyc, idempotency_key=ik,
            )


def test_r04_duration_scoped_promotion_demand():
    # Exact duration-scoped map
    grid = generate_promotion_grid(
        sku="R04-SKU", category="snacks", store_scope="ALL", start_dates=(date(2026, 12, 1),),
        regular_price=Decimal("10.00"), unit_cost=Decimal("6.00"), baseline_fulfilled_units=80,
        expected_demand_by_duration_discount={(7, Decimal("10")): 150, (14, Decimal("10")): 270},
        available_stock_units=500,
    )
    by_dur = {(c.window.end_date - c.window.start_date).days: c.economics.expected_demand_units for c in grid}
    assert by_dur == {7: 150, 14: 270}

    # Missing 14d excludes 14d cleanly
    grid7 = generate_promotion_grid(
        sku="R04-SKU", category="snacks", store_scope="ALL", start_dates=(date(2026, 12, 1),),
        regular_price=Decimal("10.00"), unit_cost=Decimal("6.00"), baseline_fulfilled_units=80,
        expected_demand_by_duration_discount={(7, Decimal("10")): 150},
        available_stock_units=500,
    )
    assert {(c.window.end_date - c.window.start_date).days for c in grid7} == {7}

    # Unscoped dict binds strictly to shortest duration (7d), never reuses for 14d
    grid_unscoped = generate_promotion_grid(
        sku="R04-SKU", category="snacks", store_scope="ALL", start_dates=(date(2026, 12, 1),),
        regular_price=Decimal("10.00"), unit_cost=Decimal("6.00"), baseline_fulfilled_units=80,
        expected_demand_by_discount={Decimal("10"): 150},
        available_stock_units=500,
    )
    assert {(c.window.end_date - c.window.start_date).days for c in grid_unscoped} == {7}


def test_r05_discover_fail_closed_and_response_evidence_path():
    eng = get_engine(get_settings().database_url)
    tag = uuid4().hex[:6]
    wv, sc, sku, sid = f"r05-{tag}", "baseline", f"R05-SKU-{tag}", f"R05-S1-{tag}"
    with eng.begin() as conn:
        bt, u, src, sf = _ref_vals(conn)
        _seed_store(conn, sid, wv, sf, src)
        _seed_product(conn, sku, wv, bt, u, src)
        conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',10.00,:src,:w)"), {"sku": sku, "src": src, "w": wv})
        conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',400,:src,:w)"), {"sku": sku, "s": sid, "src": src, "w": wv})

        # Without response_evidence: fails closed
        d0 = _discover_category_skus(conn, world_version=wv, scenario_id=sc, category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC))
        assert d0["candidates_built"] == 0
        assert d0["discovered_skus"][0]["status"] == "INSUFFICIENT_PROMOTION_RESPONSE_EVIDENCE"

        # Seed typed synthetic response evidence for 7d and 14d
        for dur, dem in ((7, 150), (14, 270)):
            conn.execute(
                text("""
                    INSERT INTO promotion.response_evidence (
                        evidence_id, world_version, scenario_id, sku, store_scope,
                        window_start, window_end, duration_days, discount_pct,
                        baseline_units, expected_demand, incremental_fixed_cost,
                        model_version, evidence_origin, knowledge_cutoff
                    ) VALUES (
                        :id, :w, :sc, :sku, :s, :ws, :we, :dur, 10.0000,
                        80, :dem, 20.0000, 'synth-resp-v1', 'SYNTHETIC_DEMO', '2026-11-29T08:00:00Z'
                    )
                """),
                {"id": uuid4(), "w": wv, "sc": sc, "sku": sku, "s": sid, "ws": date(2026, 12, 1), "we": date(2026, 12, 1) + timedelta(days=dur), "dur": dur, "dem": dem},
            )

        d1 = _discover_category_skus(conn, world_version=wv, scenario_id=sc, category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC))
        assert d1["candidates_built"] == 2
        assert d1["discovered_skus"][0]["status"] == "READY"
        assert {c.economics.expected_demand_units for c in d1["_candidates"]} == {150, 270}
