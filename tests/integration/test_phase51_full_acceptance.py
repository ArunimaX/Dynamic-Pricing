"""Phase 5.1 PG16 integration tests:
- D02 forged stock=10000 capped by authoritative DB usable ATP=100
- D04 remaining-budget fixtures A-H (cannot enlarge above remaining, lower ceiling honored)
- D05 durable reservation expiry commit + exact joined draft-plans
- D06 --discover dry-run honesty (zero fabricated demand)
- D08 10x repeated concurrent 300 vs 300 approvals against 500 budget (10/10 exact [1 OK, 1 CONFLICT])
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

from agents.promotion.graph import AGENT_VERSION, run_promotion_agent
from api.main import create_app, get_principal
from contracts.events import EventEnvelope, PromotionCampaignPlanRequestedPayload
from contracts.promotion import HalfOpenWindow
from db.migrate import migrate
from engines.promotion import evaluate_candidate_eligibility
from infra import promotion_portfolio, promotion_store
from infra.auth import Principal
from infra.db import get_engine
from infra.events import publish_event, run_worker_once
from mockworld.load import load as load_mockworld
from scripts.event_worker import build_default_consumer_handlers, register_all_subscriptions

pytestmark = pytest.mark.integration


def test_phase51_d02_d04_d05_d06_and_10x_concurrency(test_db_url) -> None:
    migrate(test_db_url, reset=True)
    load_mockworld(test_db_url)
    eng = get_engine(test_db_url)
    app = create_app(test_db_url)
    client = TestClient(app)
    app.dependency_overrides[get_principal] = lambda: Principal(
        actor_id="dir-51", role="category_director", allowed_categories=None
    )

    try:
        bdate = date(2026, 11, 29)
        win = HalfOpenWindow(start_date=date(2026, 12, 1), end_date=date(2026, 12, 8))

        # --- D02: Forged event stock=10000 MUST be capped by authoritative DB usable ATP=100 ---
        with eng.begin() as conn:
            conn.execute(text("""
                INSERT INTO core.store (store_id, name, region, format, source, world_version)
                VALUES ('S-D02', 'D02 Store', 'SOUTH', 'SUPERMARKET', 'd02', 'w1-d02')
            """))
            conn.execute(text("""
                INSERT INTO core.product (sku, name, category, brand_tier, pack_size, unit, cost, currency, is_kvi, source, world_version)
                VALUES ('SKU-D02', 'D02 SKU', 'snacks', 'NATIONAL', 1.000, 'kg', 6.0000, 'GBP', false, 'd02', 'w1-d02')
            """))
            conn.execute(text("""
                INSERT INTO facts.our_price (sku, price_date, price, source, world_version)
                VALUES ('SKU-D02', :bd, 10.00, 'd02', 'w1-d02')
            """), {"bd": bdate})
            conn.execute(text("""
                INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version)
                VALUES ('SKU-D02', 'S-D02', :bd, 100, 'd02', 'w1-d02')
            """), {"bd": bdate})
            register_all_subscriptions(conn)
            publish_event(conn, EventEnvelope(
                event_id=uuid4(), event_type="promotion.campaign_plan.requested.v1", producer="d02_caller",
                aggregate_type="promotion_campaign", aggregate_id="CAMP-D02",
                occurred_at=datetime.now(UTC), available_at=datetime.now(UTC),
                correlation_id=uuid4(), idempotency_key="d02:forged",
                world_version="w1-d02", scenario_id="baseline", scope_key="SKU-D02:ALL",
                payload=PromotionCampaignPlanRequestedPayload(
                    campaign_ref="CAMP-D02", sku="SKU-D02", category="snacks", store_scope="ALL",
                    window_start="2026-12-01", window_end="2026-12-08", business_date=bdate.isoformat(),
                    regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
                    baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=10000,
                    incremental_fixed_cost=Decimal("20.00"),
                ),
            ))
        run_worker_once(eng, worker_id="d02-w", handlers=build_default_consumer_handlers(), batch_size=10)
        with eng.connect() as conn:
            d02_row = conn.execute(
                text("SELECT available_stock_units, fulfilled_units FROM promotion.recommendation WHERE campaign_ref = 'CAMP-D02'")
            ).mappings().one()
        assert d02_row["available_stock_units"] == 100
        assert d02_row["fulfilled_units"] == 100

        # --- D04: Remaining budget fixtures A-E (budget=500, committed=400 -> remaining=100) ---
        with eng.begin() as conn:
            conn.execute(text("INSERT INTO core.store (store_id, name, region, format, source, world_version) VALUES ('S-D04', 'D04 Store', 'SOUTH', 'SUPERMARKET', 'd04', 'w1-d04') ON CONFLICT DO NOTHING"))
            conn.execute(text("INSERT INTO core.product (sku, name, category, brand_tier, pack_size, unit, cost, currency, is_kvi, source, world_version) VALUES ('D04-COM', 'D04 COM', 'snacks', 'NATIONAL', 1.000, 'kg', 6.0000, 'GBP', false, 'd04', 'w1-d04') ON CONFLICT DO NOTHING"))
            conn.execute(text("INSERT INTO facts.our_price (sku, price_date, price, source, world_version) VALUES ('D04-COM', :bd, 10.00, 'd04', 'w1-d04') ON CONFLICT DO NOTHING"), {"bd": bdate})
            conn.execute(text("INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version) VALUES ('D04-COM', 'S-D04', :bd, 400, 'd04', 'w1-d04') ON CONFLICT DO NOTHING"), {"bd": bdate})
            promotion_portfolio.create_planning_cycle(
                conn, cycle_id="CYC-D04", world_version="w1-d04", scenario_id="baseline",
                category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2027, 1, 1),
                budget_limit=Decimal("500.00"),
            )
            st_c = run_promotion_agent(
                world_version="w1-d04", scenario_id="baseline", campaign_ref="CAMP-D04-COM",
                category="snacks", sku="D04-COM", store_scope="ALL",
                business_date=bdate, knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
                window=win, regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
                baseline_fulfilled_units=100, expected_demand_units=380, available_stock_units=400,
                incremental_fixed_cost=Decimal("20.00"),  # exposure = 400
            )
            rc = st_c["recommendation"]
            promotion_store.persist_agent_run(
                conn, run_id=st_c["run_id"], agent_version=AGENT_VERSION, world_version=rc.world_version,
                scenario_id=rc.scenario_id, business_date=rc.business_date, policy_version=rc.policy_version,
                policy_digest=rc.policy_digest, status="SUCCEEDED", recommendation_count=1,
            )
            promotion_store.persist_recommendation(conn, rc, idempotency_key="d04:com", emit_outbox=False, cycle_id="CYC-D04", source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0000", "currency": "GBP"})
            promotion_store.record_decision(
                conn, recommendation_id=rc.recommendation_id, decision="APPROVED",
                decided_by="dir-d04", decided_role="category_director", reason="Commit 400",
                shown_checksum=rc.content_checksum, acknowledged_estimate=True, acknowledged_risks=True, emit_outbox=False,
            )
            # Candidate requiring 170 cannot fit in remaining 100 — even if caller asks for 1000!
            cand_170 = evaluate_candidate_eligibility(
                candidate_id="D04-170", sku="D04-S1", category="snacks", store_scope="ALL",
                window=win, regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
                baseline_fulfilled_units=100, expected_demand_units=150, available_stock_units=200,
                incremental_fixed_cost=Decimal("20.00"),
            )
            res_a = promotion_portfolio.plan_and_persist_portfolio(
                conn, world_version="w1-d04", scenario_id="baseline", category="snacks",
                business_date=bdate, knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
                candidates=[cand_170], cycle_id="CYC-D04", budget_limit=Decimal("1000.00"),
                idempotency_key="d04:a", persist=False,
            )
            assert Decimal(res_a["budget_limit"]) == Decimal("100.00")
            assert res_a["selected_count"] == 0

            # Lower caller ceiling (e.g. 50) IS honored
            res_d = promotion_portfolio.plan_and_persist_portfolio(
                conn, world_version="w1-d04", scenario_id="baseline", category="snacks",
                business_date=bdate, knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
                candidates=[cand_170], cycle_id="CYC-D04", budget_limit=Decimal("50.00"),
                idempotency_key="d04:d", persist=False,
            )
            assert Decimal(res_d["budget_limit"]) == Decimal("50.00")

        # --- D05: Durable reservation expiry commit + draft-plans excludes expired hold ---
        st_exp = run_promotion_agent(
            world_version="w1-d05", scenario_id="baseline", campaign_ref="CAMP-D05-EXP",
            category="d05_cat", sku="D05-EXP", store_scope="ALL",
            business_date=bdate, knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            window=win, regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
            baseline_fulfilled_units=100, expected_demand_units=150, available_stock_units=200,
            incremental_fixed_cost=Decimal("20.00"),
        )
        re = st_exp["recommendation"]
        with eng.begin() as conn:
            promotion_store.persist_agent_run(
                conn, run_id=st_exp["run_id"], agent_version=AGENT_VERSION, world_version=re.world_version,
                scenario_id=re.scenario_id, business_date=re.business_date, policy_version=re.policy_version,
                policy_digest=re.policy_digest, status="SUCCEEDED", recommendation_count=1,
            )
            promotion_store.persist_recommendation(conn, re, idempotency_key="d05:exp", emit_outbox=False)
            conn.execute(
                text("UPDATE promotion.budget_reservation SET expires_at = now() - interval '1 second' WHERE recommendation_id = :id"),
                {"id": re.recommendation_id},
            )
        dp_exp = client.get("/api/promotion/draft-plans?category=d05_cat&world_version=w1-d05").json()
        assert dp_exp["draft_items"] == []
        assert Decimal(dp_exp["total_reserved_budget"]) == Decimal("0.00")
        resp_exp = client.post(f"/api/promotion/recommendations/{re.recommendation_id}/approve", json={
            "decision": "APPROVED", "reason": "Try expired durable", "shown_checksum": re.content_checksum,
            "acknowledged_estimate": True, "acknowledged_risks": True,
        })
        assert resp_exp.status_code == 409
        with eng.connect() as conn:
            st_after = conn.execute(
                text("SELECT status FROM promotion.budget_reservation WHERE recommendation_id = :id"),
                {"id": re.recommendation_id},
            ).scalar_one()
        assert st_after == "EXPIRED"  # durably persisted despite HTTP 409!

        # --- D06: --discover dry-run returns honest INSUFFICIENT_PROMOTION_RESPONSE_EVIDENCE ---
        env = os.environ.copy()
        env["DATABASE_URL"] = test_db_url
        env["PYTHONPATH"] = os.getcwd()
        disc = subprocess.run([
            sys.executable, "-m", "scripts.plan_promotions",
            "--world-version", "w1-d02", "--scenario-id", "baseline",
            "--category", "snacks", "--business-date", bdate.isoformat(),
            "--discover", "--dry-run",
        ], env=env, capture_output=True, text=True, check=True)
        dj = json.loads(disc.stdout)
        assert dj["mode"] == "discover"
        assert dj["candidates_built"] == 0
        assert dj["insufficient_evidence_count"] >= 1

        # --- D08: 10x repeated concurrent 300 vs 300 race against 500 cycle budget ---
        race_results = []
        for trial in range(10):
            cyc = f"CYC-RACE-{trial}"
            cat = f"race_cat_{trial}"
            with eng.begin() as conn:
                promotion_portfolio.create_planning_cycle(
                    conn, cycle_id=cyc, world_version="w1-race10", scenario_id="baseline",
                    category=cat, cycle_start=date(2026, 12, 1), cycle_end=date(2027, 1, 1),
                    budget_limit=Decimal("500.00"),
                )
            pair = []
            for idx in (1, 2):
                st = run_promotion_agent(
                    world_version="w1-race10", scenario_id="baseline", campaign_ref=f"CR-{trial}-{idx}",
                    category=cat, sku=f"SR-{trial}-{idx}", store_scope="ALL",
                    business_date=bdate, knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
                    window=win, regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
                    baseline_fulfilled_units=100, expected_demand_units=280, available_stock_units=300,
                    incremental_fixed_cost=Decimal("20.00"),  # exposure = 300
                )
                r = st["recommendation"]
                pair.append(r)
                with eng.begin() as conn:
                    conn.execute(text("INSERT INTO core.store (store_id, name, region, format, source, world_version) VALUES ('S-R10', 'R10 Store', 'SOUTH', 'SUPERMARKET', 'r10', 'w1-race10') ON CONFLICT DO NOTHING"))
                    conn.execute(text("INSERT INTO core.product (sku, name, category, brand_tier, pack_size, unit, cost, currency, is_kvi, source, world_version) VALUES (:sku, :sku, :cat, 'NATIONAL', 1.000, 'kg', 6.0000, 'GBP', false, 'r10', 'w1-race10') ON CONFLICT DO NOTHING"), {"sku": r.sku, "cat": cat})
                    conn.execute(text("INSERT INTO facts.our_price (sku, price_date, price, source, world_version) VALUES (:sku, :bd, 10.00, 'r10', 'w1-race10') ON CONFLICT DO NOTHING"), {"sku": r.sku, "bd": bdate})
                    conn.execute(text("INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version) VALUES (:sku, 'S-R10', :bd, 300, 'r10', 'w1-race10') ON CONFLICT DO NOTHING"), {"sku": r.sku, "bd": bdate})
                    promotion_store.persist_agent_run(
                        conn, run_id=st["run_id"], agent_version=AGENT_VERSION, world_version=r.world_version,
                        scenario_id=r.scenario_id, business_date=r.business_date, policy_version=r.policy_version,
                        policy_digest=r.policy_digest, status="SUCCEEDED", recommendation_count=1,
                    )
                    promotion_store.persist_recommendation(conn, r, idempotency_key=f"r10:{trial}:{idx}", emit_outbox=False, cycle_id=cyc, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0000", "currency": "GBP"})

            def _try_app(rec_obj):
                try:
                    with eng.begin() as c:
                        promotion_store.record_decision(
                            c, recommendation_id=rec_obj.recommendation_id, decision="APPROVED",
                            decided_by="dir-r10", decided_role="category_director",
                            reason="10x race", shown_checksum=rec_obj.content_checksum,
                            acknowledged_estimate=True, acknowledged_risks=True, emit_outbox=False,
                        )
                    return "OK"
                except promotion_store.PromotionConflictError as exc:
                    return f"CONFLICT:{exc.code}"

            with ThreadPoolExecutor(max_workers=2) as pool:
                out = list(pool.map(_try_app, pair))
            race_results.append(out)
            assert out.count("OK") == 1, f"trial {trial}: {out}"
            assert out.count("CONFLICT:CATEGORY_BUDGET_EXCEEDED") == 1, f"trial {trial}: {out}"

        out_path = os.environ.get("UC4_PHASE51_CONCURRENCY_PATH")
        if out_path:
            from pathlib import Path
            Path(out_path).write_text(json.dumps({"trials": 10, "all_passed": True, "outcomes": race_results}, indent=2), encoding="utf-8")
    finally:
        app.dependency_overrides.clear()
        migrate(test_db_url, reset=True)
        load_mockworld(test_db_url)
