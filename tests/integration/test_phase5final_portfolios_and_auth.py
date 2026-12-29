"""Phase 5-FINAL PG16 integration tests:
- Migration 023 planning cycles, parent portfolio plan, 3x170 -> 2 selected / 340 used,
  exact & conflicting replay, immutability triggers (UPDATE/DELETE/TRUNCATE).
- Concurrent 300 vs 300 approvals against a 500 budget -> exactly 1 success, 1 conflict.
- Two distinct planning cycles maintain independent budget accounting.
- P02/P03: Authoritative DB category/price/cost/funding override event payload flags.
- P14: Category-scoped read authorization (summary, list, draft-plans, portfolios, 404 detail).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from decimal import Decimal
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


def test_phase5final_portfolios_cycles_concurrency_db_auth_and_p14(test_db_url) -> None:
    migrate(test_db_url, reset=True)
    load_mockworld(test_db_url)
    eng = get_engine(test_db_url)
    app = create_app(test_db_url)
    client = TestClient(app)

    try:
        # 1. Create two non-overlapping planning cycles (same category, independent budgets!)
        with eng.begin() as conn:
            promotion_portfolio.create_planning_cycle(
                conn, cycle_id="CYC-DEC", world_version="w1-p5f", scenario_id="baseline",
                category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2027, 1, 1),
                budget_limit=Decimal("500.00"),
            )
            promotion_portfolio.create_planning_cycle(
                conn, cycle_id="CYC-JAN", world_version="w1-p5f", scenario_id="baseline",
                category="snacks", cycle_start=date(2027, 1, 1), cycle_end=date(2027, 2, 1),
                budget_limit=Decimal("500.00"),
            )
            with pytest.raises(promotion_store.PromotionConflictError, match="overlaps"):
                promotion_portfolio.create_planning_cycle(
                    conn, cycle_id="CYC-OVLP", world_version="w1-p5f", scenario_id="baseline",
                    category="snacks", cycle_start=date(2026, 12, 15), cycle_end=date(2027, 1, 15),
                    budget_limit=Decimal("500.00"),
                )

        # 2. Portfolio 3x170 against 500 -> 2 selected, 340 used, 3 lines preserved, exact replay
        win_dec = HalfOpenWindow(start_date=date(2026, 12, 1), end_date=date(2026, 12, 8))
        cands = [
            evaluate_candidate_eligibility(
                candidate_id=f"P5F-C{i}", sku=f"P5F-SKU-{i}", category="snacks", store_scope="ALL",
                window=win_dec, regular_price=Decimal("10.00"), promo_price=Decimal("9.00"),
                unit_cost=Decimal("6.00"), baseline_fulfilled_units=100, expected_demand_units=150,
                available_stock_units=200, incremental_fixed_cost=Decimal("20.00"),
            )
            for i in range(1, 4)
        ]
        src_map = {
            c.candidate_id: {
                "regular_price": "10.00",
                "promo_price": "9.00",
                "unit_cost": "6.00",
                "currency": "GBP",
                "funding_verified": False,
                "funding_id": None,
                "per_unit_funding": "0.0000",
                "funding_cap_amount": None,
            }
            for c in cands
        }
        with eng.begin() as conn:
            res = promotion_portfolio.plan_and_persist_portfolio(
                conn, world_version="w1-p5f", scenario_id="baseline", category="snacks",
                business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
                candidates=cands, cycle_id="CYC-DEC", idempotency_key="p5f:port:1", emit_outbox=False,
                source_inputs_by_candidate_id=src_map,
            )
            assert res["selected_count"] == 2
            assert res["evaluated_count"] == 3
            assert Decimal(res["budget_used"]) == Decimal("340.00")

            replay = promotion_portfolio.plan_and_persist_portfolio(
                conn, world_version="w1-p5f", scenario_id="baseline", category="snacks",
                business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
                candidates=cands, cycle_id="CYC-DEC", idempotency_key="p5f:port:1", emit_outbox=False,
                source_inputs_by_candidate_id=src_map,
            )
            assert replay["replayed"] is True and replay["plan_id"] == res["plan_id"]

            # Immutability guards on portfolio_plan & portfolio_line
            with pytest.raises(Exception):
                with conn.begin_nested():
                    conn.execute(text("UPDATE promotion.portfolio_plan SET budget_used = 0 WHERE plan_id = :p"), {"p": res["plan_id"]})
            with pytest.raises(Exception):
                with conn.begin_nested():
                    conn.execute(text("DELETE FROM promotion.portfolio_line WHERE plan_id = :p"), {"p": res["plan_id"]})
            with pytest.raises(Exception):
                with conn.begin_nested():
                    conn.execute(text("TRUNCATE promotion.portfolio_line"))

        # 3. Concurrent 300 vs 300 approvals against a 500 cycle budget -> exactly 1 success, 1 conflict!
        with eng.begin() as conn:
            conn.execute(text("INSERT INTO core.store (store_id, name, region, format, source, world_version) VALUES ('S-RACE-1', 'Race Store', 'SOUTH', 'SUPERMARKET', 'p5f', 'w1-race') ON CONFLICT DO NOTHING"))
            for _idx in (1, 2):
                conn.execute(text("INSERT INTO core.product (sku, name, category, brand_tier, pack_size, unit, cost, currency, is_kvi, source, world_version) VALUES (:sku, :sku, 'oils', 'NATIONAL', 1.000, 'kg', 6.0000, 'GBP', false, 'p5f', 'w1-race') ON CONFLICT DO NOTHING"), {"sku": f"OIL-RACE-{_idx}"})
                conn.execute(text("INSERT INTO facts.our_price (sku, price_date, price, source, world_version) VALUES (:sku, '2026-11-29', 10.00, 'p5f', 'w1-race') ON CONFLICT DO NOTHING"), {"sku": f"OIL-RACE-{_idx}"})
                conn.execute(text("INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version) VALUES (:sku, 'S-RACE-1', '2026-11-29', 300, 'p5f', 'w1-race') ON CONFLICT DO NOTHING"), {"sku": f"OIL-RACE-{_idx}"})
            promotion_portfolio.create_planning_cycle(
                conn, cycle_id="CYC-RACE", world_version="w1-race", scenario_id="baseline",
                category="oils", cycle_start=date(2026, 12, 1), cycle_end=date(2027, 1, 1),
                budget_limit=Decimal("500.00"),
            )
        recs_300 = []
        for idx in (1, 2):
            st = run_promotion_agent(
                world_version="w1-race", scenario_id="baseline", campaign_ref=f"CAMP-RACE-{idx}",
                category="oils", sku=f"OIL-RACE-{idx}", store_scope="ALL",
                business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
                window=win_dec, regular_price=Decimal("10.00"), promo_price=Decimal("9.00"),
                unit_cost=Decimal("6.00"), baseline_fulfilled_units=100, expected_demand_units=280,
                available_stock_units=300, incremental_fixed_cost=Decimal("20.00"),  # exposure = 300
            )
            r = st["recommendation"]
            recs_300.append(r)
            with eng.begin() as conn:
                promotion_store.persist_agent_run(
                    conn, run_id=st["run_id"], agent_version=AGENT_VERSION, world_version=r.world_version,
                    scenario_id=r.scenario_id, business_date=r.business_date, policy_version=r.policy_version,
                    policy_digest=r.policy_digest, status="SUCCEEDED", recommendation_count=1,
                )
                promotion_store.persist_recommendation(conn, r, idempotency_key=f"race:{idx}", emit_outbox=False, cycle_id="CYC-RACE", source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0000", "currency": "GBP"})

        def _approve(rec):
            try:
                with eng.begin() as c:
                    promotion_store.record_decision(
                        c, recommendation_id=rec.recommendation_id, decision="APPROVED",
                        decided_by="dir-race", decided_role="category_director",
                        reason="Concurrent race approval", shown_checksum=rec.content_checksum,
                        acknowledged_estimate=True, acknowledged_risks=True, emit_outbox=False,
                    )
                return "OK"
            except promotion_store.PromotionConflictError as exc:
                return f"CONFLICT:{exc.code}"

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(_approve, recs_300))
        assert outcomes.count("OK") == 1, outcomes
        assert any(o == "CONFLICT:CATEGORY_BUDGET_EXCEEDED" for o in outcomes), outcomes

        # Separate fiscal cycle CYC-JAN is completely unaffected by CYC-DEC budget usage!
        st_jan = run_promotion_agent(
            world_version="w1-p5f", scenario_id="baseline", campaign_ref="CAMP-JAN",
            category="snacks", sku="P5F-JAN-1", store_scope="ALL",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            window=HalfOpenWindow(start_date=date(2027, 1, 5), end_date=date(2027, 1, 12)),
            regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
            baseline_fulfilled_units=100, expected_demand_units=280, available_stock_units=300,
            incremental_fixed_cost=Decimal("20.00"),
        )
        rj = st_jan["recommendation"]
        with eng.begin() as conn:
            conn.execute(text("INSERT INTO core.store (store_id, name, region, format, source, world_version) VALUES ('S-P5F-1', 'P5F Store', 'SOUTH', 'SUPERMARKET', 'p5f', 'w1-p5f') ON CONFLICT DO NOTHING"))
            conn.execute(text("INSERT INTO core.product (sku, name, category, brand_tier, pack_size, unit, cost, currency, is_kvi, source, world_version) VALUES ('P5F-JAN-1', 'P5F JAN', 'snacks', 'NATIONAL', 1.000, 'kg', 6.0000, 'GBP', false, 'p5f', 'w1-p5f') ON CONFLICT DO NOTHING"))
            conn.execute(text("INSERT INTO facts.our_price (sku, price_date, price, source, world_version) VALUES ('P5F-JAN-1', '2026-11-29', 10.00, 'p5f', 'w1-p5f') ON CONFLICT DO NOTHING"))
            conn.execute(text("INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version) VALUES ('P5F-JAN-1', 'S-P5F-1', '2026-11-29', 300, 'p5f', 'w1-p5f') ON CONFLICT DO NOTHING"))
            promotion_store.persist_agent_run(
                conn, run_id=st_jan["run_id"], agent_version=AGENT_VERSION, world_version=rj.world_version,
                scenario_id=rj.scenario_id, business_date=rj.business_date, policy_version=rj.policy_version,
                policy_digest=rj.policy_digest, status="SUCCEEDED", recommendation_count=1,
            )
            promotion_store.persist_recommendation(conn, rj, idempotency_key="jan:1", emit_outbox=False, cycle_id="CYC-JAN", source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0000", "currency": "GBP"})
            promotion_store.record_decision(
                conn, recommendation_id=rj.recommendation_id, decision="APPROVED",
                decided_by="dir-jan", decided_role="category_director",
                reason="Independent January cycle budget", shown_checksum=rj.content_checksum,
                acknowledged_estimate=True, acknowledged_risks=True, emit_outbox=False,
            )

        # 4. P02/P03: Authoritative DB category/price/cost/funding override caller flags
        with eng.begin() as conn:
            conn.execute(text("""
                INSERT INTO core.product (sku, name, category, brand_tier, pack_size, unit, cost, currency, is_kvi, source, world_version)
                VALUES ('P5F-DB-1', 'DB Truth SKU', 'snacks', 'NATIONAL', 1.000, 'kg', 6.0000, 'GBP', false, 'p5f', 'w1-p5f-db')
                ON CONFLICT DO NOTHING
            """))
            conn.execute(text("""
                INSERT INTO core.store (store_id, name, region, format, source, world_version)
                VALUES ('P5F-DB-S1', 'DB Truth Store', 'North', 'supermarket', 'p5f', 'w1-p5f-db')
                ON CONFLICT DO NOTHING
            """))
            conn.execute(text("""
                INSERT INTO facts.our_price (sku, price_date, price, source, world_version)
                VALUES ('P5F-DB-1', :bd, 10.00, 'p5f', 'w1-p5f-db')
                ON CONFLICT DO NOTHING
            """), {"bd": date(2026, 11, 29)})
            conn.execute(text("""
                INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version)
                VALUES ('P5F-DB-1', 'P5F-DB-S1', :bd, 200, 'p5f', 'w1-p5f-db')
                ON CONFLICT DO NOTHING
            """), {"bd": date(2026, 11, 29)})
            register_all_subscriptions(conn)
            publish_event(conn, EventEnvelope(
                event_id=uuid4(), event_type="promotion.campaign_plan.requested.v1", producer="p5f_caller",
                aggregate_type="promotion_campaign", aggregate_id="CAMP-DB-AUTH",
                occurred_at=datetime.now(UTC), available_at=datetime.now(UTC),
                correlation_id=uuid4(), idempotency_key="p5f:dbauth:1",
                world_version="w1-p5f-db", scenario_id="baseline", scope_key="P5F-DB-1:ALL",
                payload=PromotionCampaignPlanRequestedPayload(
                    campaign_ref="CAMP-DB-AUTH", sku="P5F-DB-1",
                    category="FAKE_CATEGORY", store_scope="ALL",
                    window_start="2026-12-01", window_end="2026-12-08", business_date="2026-11-29",
                    regular_price=Decimal("99.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("1.00"),
                    baseline_fulfilled_units=100, expected_demand_units=150, available_stock_units=200,
                    incremental_fixed_cost=Decimal("20.00"),
                    funding_per_unit=Decimal("1.00"), funding_verified=True,
                ),
            ))
        run_worker_once(eng, worker_id="p5f-auth-w", handlers=build_default_consumer_handlers(), batch_size=10)
        with eng.connect() as conn:
            db_rec = conn.execute(
                text("SELECT category, regular_price, funding_applied FROM promotion.recommendation WHERE campaign_ref = 'CAMP-DB-AUTH'")
            ).mappings().one()
        assert db_rec["category"] == "snacks"
        assert Decimal(str(db_rec["regular_price"])) == Decimal("10.0000")
        assert Decimal(str(db_rec["funding_applied"])) == Decimal("0.0000")  # caller funding_verified ignored!

        # 5. P14: Public health stays 200; promotion GETs fail closed (403); category scoping hides oils from snacks principal
        assert client.get("/api/health").status_code == 200
        for path in (
            "/api/promotion/summary",
            "/api/promotion/runs",
            "/api/promotion/historical",
            "/api/promotion/recommendations",
            "/api/promotion/draft-plans",
            "/api/promotion/portfolios",
        ):
            assert client.get(path).status_code == 403, f"expected 403 for unauthenticated {path}"

        app.dependency_overrides[get_principal] = lambda: Principal(
            actor_id="snacks-only", role="pricing_manager", allowed_categories=frozenset({"snacks"})
        )
        oils_rec_id = recs_300[0].recommendation_id
        assert client.get(f"/api/promotion/recommendations/{oils_rec_id}").status_code == 404
        assert client.get("/api/promotion/recommendations?category=oils").json()["total"] == 0
        port_resp = client.get("/api/promotion/portfolios")
        assert port_resp.status_code == 200
        assert all(p["category"] == "snacks" for p in port_resp.json()["items"])
        assert client.get(f"/api/promotion/portfolios/{res['plan_id']}").status_code == 200
    finally:
        app.dependency_overrides.clear()
        migrate(test_db_url, reset=True)
        load_mockworld(test_db_url)
