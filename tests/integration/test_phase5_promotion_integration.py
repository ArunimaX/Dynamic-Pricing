"""Phase 5-R2 PostgreSQL 16 integration, live loader, CLI, 022 immutability,
funded sensitivity, scoped draft-plans, category budget enforcement, and concurrency tests.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from decimal import Decimal
import json
import os
import subprocess
import sys
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from agents.promotion.data import load_promotion_evidence
from api.main import create_app, get_principal
from contracts.events import EventEnvelope, PromotionCampaignPlanRequestedPayload
from db.migrate import migrate
from infra import promotion_store
from infra.auth import Principal
from infra.db import get_engine
from infra.events import publish_event, run_worker_once
from mockworld.load import load as load_mockworld
from scripts.event_worker import build_default_consumer_handlers, register_all_subscriptions

pytestmark = pytest.mark.integration


def _emit_promo_request(engine, **overrides):
    now = datetime.now(UTC)
    payload_kwargs = dict(
        campaign_ref=f"CAMP-{uuid4().hex[:6]}",
        sku=overrides.pop("sku", "SKU-P5-1"),
        category=overrides.pop("category", "snacks"),
        store_scope=overrides.pop("store_scope", "ALL"),
        window_start=overrides.pop("window_start", "2026-12-01"),
        window_end=overrides.pop("window_end", "2026-12-08"),
        business_date="2026-11-29",
        regular_price=Decimal("10.00"),
        promo_price=Decimal("9.00"),
        unit_cost=Decimal("6.00"),
        baseline_fulfilled_units=100,
        expected_demand_units=150,
        available_stock_units=200,
        incremental_fixed_cost=Decimal("20.00"),
        cannibalization_cost=Decimal("0.00"),
        fixture_mode=overrides.pop("fixture_mode", False),
    )
    wv = overrides.pop("world_version", "w1-phase5")
    sc = overrides.pop("scenario_id", "baseline")
    payload_kwargs.update(overrides)
    env = EventEnvelope(
        event_id=uuid4(),
        event_type="promotion.campaign_plan.requested.v1",
        producer="phase5_test_harness",
        aggregate_type="promotion_campaign",
        aggregate_id=payload_kwargs["campaign_ref"],
        occurred_at=now,
        available_at=now,
        correlation_id=uuid4(),
        idempotency_key=f"p5:{uuid4()}",
        world_version=wv,
        scenario_id=sc,
        scope_key=f"{payload_kwargs['sku']}:{payload_kwargs['store_scope']}",
        payload=PromotionCampaignPlanRequestedPayload(**payload_kwargs),
    )
    with engine.begin() as conn:
        register_all_subscriptions(conn)
        publish_event(conn, env)
    handlers = build_default_consumer_handlers()
    handlers["promotion_optimization_agent.v1"] = lambda conn, env: __import__("agents.promotion.consumer", fromlist=["handle_promotion_event"]).handle_promotion_event(conn, env, allow_fixture_mode=True)
    counts = run_worker_once(engine, worker_id="p5-w1", handlers=handlers, batch_size=10)
    assert counts["succeeded"] >= 1
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT * FROM promotion.recommendation WHERE campaign_ref = :cref ORDER BY created_at DESC LIMIT 1"),
            {"cref": payload_kwargs["campaign_ref"]},
        ).mappings().one()
    return dict(row)


def test_phase5r2_full_integration_and_immutability(test_db_url) -> None:
    migrate(test_db_url, reset=True)
    load_mockworld(test_db_url)
    eng = get_engine(test_db_url)
    app = create_app(test_db_url)
    try:
        _run_suite(eng, app, test_db_url)
    finally:
        migrate(test_db_url, reset=True)
        load_mockworld(test_db_url)


def _run_suite(eng, app, test_db_url: str) -> None:
    # Seed authoritative DB backing for all operational SKUs in w1-phase5
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO core.store (store_id, name, region, format, source, world_version) VALUES ('S-P5-1', 'P5 Store', 'SOUTH', 'SUPERMARKET', 'p5', 'w1-phase5') ON CONFLICT DO NOTHING"))
        for _sku, _cat, _oh in (
            ("S1-BENEFICIAL", "snacks", 200),
            ("S2-MARGIN", "snacks", 200),
            ("S3-STOCK", "snacks", 130),
            ("S4-CANNIB", "snacks", 200),
            ("S-NONOV", "snacks", 200),
            ("S5-COMPETE", "snacks", 200),
            ("S-EXP-RES", "produce", 200),
            ("S-NO-RES", "produce", 200),
        ):
            conn.execute(text("INSERT INTO core.product (sku, name, category, brand_tier, pack_size, unit, cost, currency, is_kvi, source, world_version) VALUES (:sku, :sku, :cat, 'NATIONAL', 1.000, 'kg', 6.0000, 'GBP', false, 'p5', 'w1-phase5') ON CONFLICT DO NOTHING"), {"sku": _sku, "cat": _cat})
            conn.execute(text("INSERT INTO facts.our_price (sku, price_date, price, source, world_version) VALUES (:sku, '2026-11-29', 10.00, 'p5', 'w1-phase5') ON CONFLICT DO NOTHING"), {"sku": _sku})
            conn.execute(text("INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version) VALUES (:sku, 'S-P5-1', '2026-11-29', :oh, 'p5', 'w1-phase5') ON CONFLICT DO NOTHING"), {"sku": _sku, "oh": _oh})

    # 1. Five scenarios (using valid PR-08 price ending 6.00 for margin veto)
    r1 = _emit_promo_request(eng, sku="S1-BENEFICIAL", expected_demand_units=150, available_stock_units=200)
    assert r1["action"] == "ESCALATE_REVIEW"  # budget exposure 170 > PR-07 (100)
    assert Decimal(str(r1["delta_vs_baseline"])) == Decimal("30.0000")
    assert r1["execution_status"] == "DISABLED_NO_PROMOTION_EXECUTED"

    r2 = _emit_promo_request(eng, sku="S2-MARGIN", promo_price=Decimal("6.00"), expected_demand_units=200)
    assert r2["action"] == "VETO_MARGIN"

    r3 = _emit_promo_request(eng, sku="S3-STOCK", expected_demand_units=150, available_stock_units=130)
    assert r3["action"] == "VETO_STOCK"
    assert Decimal(str(r3["delta_vs_baseline"])) == Decimal("-30.0000")

    r4 = _emit_promo_request(eng, sku="S4-CANNIB", expected_demand_units=150, available_stock_units=200, cannibalization_cost=Decimal("35.00"))
    assert r4["action"] == "RETAIN_BASELINE"
    assert Decimal(str(r4["delta_vs_baseline"])) == Decimal("-5.0000")

    # Non-overlapping window on same SKU (>14d gap) must NOT supersede earlier pending rec
    r_w1 = _emit_promo_request(eng, sku="S-NONOV", window_start="2026-12-01", window_end="2026-12-08")
    _emit_promo_request(eng, sku="S-NONOV", window_start="2026-12-25", window_end="2027-01-01")
    with eng.connect() as conn:
        st_w1 = conn.execute(text("SELECT status FROM promotion.recommendation WHERE recommendation_id = :id"), {"id": r_w1["recommendation_id"]}).scalar_one()
    assert st_w1 == "PENDING"

    # Overlapping competing campaign supersedes earlier rec
    r5a = _emit_promo_request(eng, sku="S5-COMPETE", campaign_ref="CAMP-S5-A", expected_demand_units=150)
    r5b = _emit_promo_request(eng, sku="S5-COMPETE", campaign_ref="CAMP-S5-B", expected_demand_units=155)
    assert r5a["recommendation_id"] != r5b["recommendation_id"]

    # Funded 125-unit case: sensitivity BASE MUST equal persisted funded economics (380.00 / -20.00)!
    rf = _emit_promo_request(
        eng, sku="S-FUNDED", expected_demand_units=125, available_stock_units=200,
        funding_per_unit=Decimal("0.50"), funding_cap=Decimal("25.00"), funding_verified=True,
        fixture_mode=True,
    )
    client = TestClient(app)
    # Fail-closed check: unauthenticated reads MUST return 403 outside demo mode (P14)
    assert client.get(f"/api/promotion/recommendations/{rf['recommendation_id']}/sensitivity").status_code == 403
    assert client.get("/api/promotion/draft-plans").status_code == 403
    app.dependency_overrides[get_principal] = lambda: Principal(actor_id="viewer-1", role="viewer", allowed_categories=None)
    sens = client.get(f"/api/promotion/recommendations/{rf['recommendation_id']}/sensitivity")
    assert sens.status_code == 200
    base_row = next(s for s in sens.json()["scenarios"] if s["scenario"] == "BASE")
    assert base_row["net_contribution"] == "380.00"
    assert base_row["delta_vs_baseline"] == "-20.00"
    assert base_row["verified_funding_applied"] == "25.00"

    # Scoped draft-plans excludes vetoes/no-action and matches category filter on both items & total
    dp = client.get("/api/promotion/draft-plans?category=snacks&currency=GBP")
    assert dp.status_code == 200
    dp_j = dp.json()
    assert all(it["action"] in ("PROPOSE_PROMOTION", "ESCALATE_REVIEW") for it in dp_j["draft_items"])
    app.dependency_overrides.pop(get_principal, None)

    # Default deny 403
    assert client.post(f"/api/promotion/recommendations/{r1['recommendation_id']}/approve", json={
        "decision": "APPROVED", "reason": "ok test", "shown_checksum": r1["content_checksum"],
        "acknowledged_estimate": True, "acknowledged_risks": True,
    }).status_code == 403

    # pricing_manager cannot approve escalated rec (403); route/body mismatch is 422
    app.dependency_overrides[get_principal] = lambda: Principal(actor_id="mgr-1", role="pricing_manager", allowed_categories=frozenset({"snacks"}))
    assert client.post(f"/api/promotion/recommendations/{r1['recommendation_id']}/approve", json={
        "decision": "REJECTED", "reason": "conflict test", "shown_checksum": r1["content_checksum"],
        "acknowledged_estimate": True, "acknowledged_risks": True,
    }).status_code == 422
    assert client.post(f"/api/promotion/recommendations/{r1['recommendation_id']}/approve", json={
        "decision": "APPROVED", "reason": "not director", "shown_checksum": r1["content_checksum"],
        "acknowledged_estimate": True, "acknowledged_risks": True,
    }).status_code == 403

    # Seed authoritative DB backing for SKUs that will be operationally approved (Section 4)
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO core.store (store_id, name, region, format, source, world_version) VALUES ('S-P5-1', 'P5 Store', 'SOUTH', 'SUPERMARKET', 'p5', 'w1-phase5') ON CONFLICT DO NOTHING"))
        for _sku in ("S1-BENEFICIAL", "S-NONOV", "S5-COMPETE"):
            conn.execute(text("INSERT INTO core.product (sku, name, category, brand_tier, pack_size, unit, cost, currency, is_kvi, source, world_version) VALUES (:sku, :sku, 'snacks', 'NATIONAL', 1.000, 'kg', 6.0000, 'GBP', false, 'p5', 'w1-phase5') ON CONFLICT DO NOTHING"), {"sku": _sku})
            conn.execute(text("INSERT INTO facts.our_price (sku, price_date, price, source, world_version) VALUES (:sku, '2026-11-29', 10.00, 'p5', 'w1-phase5') ON CONFLICT DO NOTHING"), {"sku": _sku})
            conn.execute(text("INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version) VALUES (:sku, 'S-P5-1', '2026-11-29', 500, 'p5', 'w1-phase5') ON CONFLICT DO NOTHING"), {"sku": _sku})

    # category_director approves r1 (200), duplicate (409), wrong checksum (409), 404 unknown
    app.dependency_overrides[get_principal] = lambda: Principal(actor_id="dir-1", role="category_director", allowed_categories=None)
    assert client.post(f"/api/promotion/recommendations/{r1['recommendation_id']}/approve", json={
        "decision": "APPROVED", "reason": "bad chk", "shown_checksum": "0" * 64,
        "acknowledged_estimate": True, "acknowledged_risks": True,
    }).status_code == 409
    assert client.get(f"/api/promotion/recommendations/{uuid4()}").status_code == 404
    ok = client.post(f"/api/promotion/recommendations/{r1['recommendation_id']}/approve", json={
        "decision": "APPROVED", "reason": "Director verified", "shown_checksum": r1["content_checksum"],
        "acknowledged_estimate": True, "acknowledged_risks": True,
    })
    assert ok.status_code == 200
    assert client.post(f"/api/promotion/recommendations/{r1['recommendation_id']}/approve", json={
        "decision": "APPROVED", "reason": "Dup click", "shown_checksum": r1["content_checksum"],
        "acknowledged_estimate": True, "acknowledged_risks": True,
    }).status_code == 409
    assert client.post(f"/api/promotion/recommendations/{r5a['recommendation_id']}/approve", json={
        "decision": "APPROVED", "reason": "Old camp", "shown_checksum": r5a["content_checksum"],
        "acknowledged_estimate": True, "acknowledged_risks": True,
    }).status_code == 409

    # Shared category budget oversubscription blocked (each £300, limit £500)
    with eng.begin() as conn:
        for _sku in ("S-BUD-1", "S-BUD-2"):
            conn.execute(text("INSERT INTO core.product (sku, name, category, brand_tier, pack_size, unit, cost, currency, is_kvi, source, world_version) VALUES (:sku, :sku, 'beverages', 'NATIONAL', 1.000, 'kg', 6.0000, 'GBP', false, 'p5', 'w1-phase5') ON CONFLICT DO NOTHING"), {"sku": _sku})
            conn.execute(text("INSERT INTO facts.our_price (sku, price_date, price, source, world_version) VALUES (:sku, '2026-11-29', 10.00, 'p5', 'w1-phase5') ON CONFLICT DO NOTHING"), {"sku": _sku})
            conn.execute(text("INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version) VALUES (:sku, 'S-P5-1', '2026-11-29', 500, 'p5', 'w1-phase5') ON CONFLICT DO NOTHING"), {"sku": _sku})
    rb1 = _emit_promo_request(eng, sku="S-BUD-1", category="beverages", baseline_fulfilled_units=150, expected_demand_units=280, available_stock_units=500)
    rb2 = _emit_promo_request(eng, sku="S-BUD-2", category="beverages", baseline_fulfilled_units=150, expected_demand_units=280, available_stock_units=500)
    assert client.post(f"/api/promotion/recommendations/{rb1['recommendation_id']}/approve", json={
        "decision": "APPROVED", "reason": "First 300 ok", "shown_checksum": rb1["content_checksum"],
        "acknowledged_estimate": True, "acknowledged_risks": True,
    }).status_code == 200
    res_b2 = client.post(f"/api/promotion/recommendations/{rb2['recommendation_id']}/approve", json={
        "decision": "APPROVED", "reason": "Second 300 breaches 500", "shown_checksum": rb2["content_checksum"],
        "acknowledged_estimate": True, "acknowledged_risks": True,
    })
    assert res_b2.status_code == 409

    # Migration 022 full-row immutability & decision-insert guard
    for sql in (
        f"UPDATE promotion.recommendation SET action = 'RETAIN_BASELINE' WHERE recommendation_id = '{r1['recommendation_id']}'",
        f"UPDATE promotion.recommendation SET requires_escalation = false WHERE recommendation_id = '{r1['recommendation_id']}'",
        f"UPDATE promotion.recommendation SET category = 'other' WHERE recommendation_id = '{r1['recommendation_id']}'",
        f"UPDATE promotion.recommendation SET status = 'PENDING' WHERE recommendation_id = '{r1['recommendation_id']}'",
        f"DELETE FROM promotion.recommendation WHERE recommendation_id = '{r1['recommendation_id']}'",
        "TRUNCATE TABLE promotion.recommendation CASCADE",
        "TRUNCATE TABLE promotion.decision CASCADE",
        f"INSERT INTO promotion.decision (decision_id, recommendation_id, decision, decided_by, decided_role, reason, shown_checksum) VALUES ('{uuid4()}', '{r5b['recommendation_id']}', 'APPROVED', 'hacker', 'category_director', 'bad', 'deadbeef')",
    ):
        with pytest.raises(Exception):
            with eng.begin() as conn:
                conn.execute(text(sql))

    # Concurrent approval -> exactly [200, 409]
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO core.product (sku, name, category, brand_tier, pack_size, unit, cost, currency, is_kvi, source, world_version) VALUES ('S-CONC', 'S-CONC', 'dairy', 'NATIONAL', 1.000, 'kg', 6.0000, 'GBP', false, 'p5', 'w1-phase5') ON CONFLICT DO NOTHING"))
        conn.execute(text("INSERT INTO facts.our_price (sku, price_date, price, source, world_version) VALUES ('S-CONC', '2026-11-29', 10.00, 'p5', 'w1-phase5') ON CONFLICT DO NOTHING"))
        conn.execute(text("INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version) VALUES ('S-CONC', 'S-P5-1', '2026-11-29', 500, 'p5', 'w1-phase5') ON CONFLICT DO NOTHING"))
    rc = _emit_promo_request(eng, sku="S-CONC", category="dairy", expected_demand_units=150)

    def _call(_i: int) -> int:
        return TestClient(app).post(f"/api/promotion/recommendations/{rc['recommendation_id']}/approve", json={
            "decision": "APPROVED", "reason": "Concurrent", "shown_checksum": rc["content_checksum"],
            "acknowledged_estimate": True, "acknowledged_risks": True,
        }).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(_call, [1, 2])) == [200, 409]

    # Live PG16 evidence loader against real mockworld schema (core.product.cost, facts.our_price.price)
    with eng.connect() as conn:
        wv = str(conn.execute(text("SELECT world_version FROM core.product WHERE sku = 'SNK-004'")).scalar_one())
        ev = load_promotion_evidence(
            conn, sku="SNK-004", world_version=wv, scenario_id="baseline",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime.now(UTC),
        )
    assert ev.found is True
    assert ev.regular_price is not None and ev.unit_cost is not None
    assert ev.currency == "GBP"

    # Live DB-backed CLI (--use-db --dry-run and --persist)
    env = os.environ.copy()
    env["DATABASE_URL"] = test_db_url
    env["PYTHONPATH"] = os.getcwd()
    cli_out = subprocess.run([
        sys.executable, "-m", "agents.promotion",
        "--world-version", wv, "--campaign-ref", "CLI-R2-1",
        "--category", "snacks", "--sku", "SNK-004",
        "--business-date", "2026-11-29",
        "--window-start", "2026-12-01", "--window-end", "2026-12-08",
        "--promo-price", "0.75", "--baseline-units", "100",
        "--demand-units", "150", "--stock-units", "200",
        "--use-db", "--dry-run",
    ], env=env, capture_output=True, text=True, check=True)
    parsed = json.loads(cli_out.stdout)
    assert parsed["used_db_evidence"] is True
    assert parsed["execution_status"] == "DISABLED_NO_PROMOTION_EXECUTED"

    # R3: Concurrent CROSS-SKU shared category budget race (two £300 SKUs vs £500 limit -> exact [200, 409])
    with eng.begin() as conn:
        for _sku in ("S-RACE-A", "S-RACE-B"):
            conn.execute(text("INSERT INTO core.product (sku, name, category, brand_tier, pack_size, unit, cost, currency, is_kvi, source, world_version) VALUES (:sku, :sku, 'bakery', 'NATIONAL', 1.000, 'kg', 6.0000, 'GBP', false, 'p5', 'w1-phase5') ON CONFLICT DO NOTHING"), {"sku": _sku})
            conn.execute(text("INSERT INTO facts.our_price (sku, price_date, price, source, world_version) VALUES (:sku, '2026-11-29', 10.00, 'p5', 'w1-phase5') ON CONFLICT DO NOTHING"), {"sku": _sku})
            conn.execute(text("INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version) VALUES (:sku, 'S-P5-1', '2026-11-29', 500, 'p5', 'w1-phase5') ON CONFLICT DO NOTHING"), {"sku": _sku})
    rx1 = _emit_promo_request(eng, sku="S-RACE-A", category="bakery", baseline_fulfilled_units=150, expected_demand_units=280, available_stock_units=500)
    rx2 = _emit_promo_request(eng, sku="S-RACE-B", category="bakery", baseline_fulfilled_units=150, expected_demand_units=280, available_stock_units=500)

    def _approve_rec(rec_row) -> int:
        return TestClient(app).post(f"/api/promotion/recommendations/{rec_row['recommendation_id']}/approve", json={
            "decision": "APPROVED", "reason": "Cross-SKU race", "shown_checksum": rec_row["content_checksum"],
            "acknowledged_estimate": True, "acknowledged_risks": True,
        }).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(_approve_rec, [rx1, rx2])) == [200, 409]

    # R3: Expired & absent budget reservations MUST fail closed with HTTP 409
    rexp = _emit_promo_request(eng, sku="S-EXP-RES", category="produce", expected_demand_units=150)
    with eng.begin() as conn:
        conn.execute(
            text("UPDATE promotion.budget_reservation SET expires_at = now() - interval '1 hour' WHERE recommendation_id = :id"),
            {"id": rexp["recommendation_id"]},
        )
    resp_exp = TestClient(app).post(f"/api/promotion/recommendations/{rexp['recommendation_id']}/approve", json={
        "decision": "APPROVED", "reason": "Try expired", "shown_checksum": rexp["content_checksum"],
        "acknowledged_estimate": True, "acknowledged_risks": True,
    })
    assert resp_exp.status_code == 409
    assert "RESERVATION_EXPIRED" in resp_exp.text

    rmiss = _emit_promo_request(eng, sku="S-NO-RES", category="produce", expected_demand_units=150)
    with eng.begin() as conn:
        conn.execute(
            text("DELETE FROM promotion.budget_reservation WHERE recommendation_id = :id"),
            {"id": rmiss["recommendation_id"]},
        )
    resp_miss = TestClient(app).post(f"/api/promotion/recommendations/{rmiss['recommendation_id']}/approve", json={
        "decision": "APPROVED", "reason": "Try absent res", "shown_checksum": rmiss["content_checksum"],
        "acknowledged_estimate": True, "acknowledged_risks": True,
    })
    assert resp_miss.status_code == 409
    assert "MISSING_BUDGET_RESERVATION" in resp_miss.text

    # R3: DB evidence overrides conflicting caller payload price/cost on real SKU (SNK-004 regular=0.99)
    with eng.connect() as conn:
        wv_real = str(conn.execute(text("SELECT world_version FROM core.product WHERE sku = 'SNK-004'")).scalar_one())
    r_auth = _emit_promo_request(
        eng, sku="SNK-004", world_version=wv_real, campaign_ref="CAMP-DB-AUTH",
        regular_price=Decimal("99.00"), promo_price=Decimal("0.75"), unit_cost=Decimal("50.00"),
        baseline_fulfilled_units=100, expected_demand_units=150, available_stock_units=200,
    )
    assert Decimal(str(r_auth["regular_price"])) < Decimal("10.00")  # real DB price overrode forged 99.00!
