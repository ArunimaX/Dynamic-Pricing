"""Phase 5-R4 PostgreSQL 16 integration tests:
1. Nonzero-index winner reservation = 195.00, sensitivity BASE = 105.00, prior 310 + 195 = 505 > 500 blocked (409).
2. Mismatched reservation amount rejected (409).
3. Non-overlapping later window does NOT stale earlier window on approval (200).
4. Worker multi-candidate grid planning via promotion.campaign_plan.requested.v1.
5. Paired connected 5-agent Scenarios A (fixed=20 -> +30 -> PROMOTE) and B (fixed=60 -> -10 -> HOLD_CURRENT_PRICE)
   driven through events.outbox -> event_worker -> commercial.recommendation -> HTTP review -> audit chain,
   plus stale-promotion 409 check and unchanged physical table hashes.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from agents.promotion.graph import AGENT_VERSION as PROMO_AGENT_VER, run_promotion_agent
from api.main import create_app, get_principal
from contracts.events import EventEnvelope, PromotionCampaignPlanRequestedPayload
from db.migrate import migrate
from engines.promotion import evaluate_candidate_eligibility
from contracts.promotion import HalfOpenWindow
from infra import audit, commercial_decision_store, promotion_store
from infra.auth import Principal
from infra.db import get_engine
from infra.events import publish_event, run_worker_once
from mockworld.load import load as load_mockworld
from scripts.event_worker import build_default_consumer_handlers, register_all_subscriptions

pytestmark = pytest.mark.integration


def _table_hash(conn, table: str) -> str:
    rows = conn.execute(text(f"SELECT to_jsonb(t)::text FROM {table} t ORDER BY 1")).scalars().all()
    return hashlib.sha256("\n".join(rows).encode("utf-8")).hexdigest()


def _drain_worker(engine, worker_id: str) -> dict[str, int]:
    import time
    handlers = build_default_consumer_handlers()
    totals = {"claimed": 0, "succeeded": 0, "retry_wait": 0, "dead_letter": 0, "stale_rejected": 0}
    for _ in range(20):
        c = run_worker_once(engine, worker_id=worker_id, handlers=handlers, batch_size=20)
        for k in totals:
            totals[k] += int(c.get(k, 0))
        if c.get("claimed", 0) == 0:
            with engine.connect() as conn:
                pending = int(conn.execute(text(
                    "SELECT count(*) FROM events.delivery WHERE status IN ('PENDING', 'RETRY_WAIT', 'PROCESSING')"
                )).scalar_one())
            if pending == 0:
                break
            time.sleep(0.1)
    return totals


def _seed_sku_fixture(conn, *, wv: str, sc: str, sku: str, store_id: str, category: str, bdate: date) -> dict[str, str]:
    """Seed minimal real synthetic product, store, price, stock, 7-day sales, competitive HOLD, and commodity cost."""
    conn.execute(text("""
        INSERT INTO core.store (store_id, name, region, format, source, world_version)
        VALUES (:sid, 'R4 Test Store', 'SOUTH', 'SUPERMARKET', 'r4_fixture', :wv)
        ON CONFLICT DO NOTHING
    """), {"sid": store_id, "wv": wv})
    conn.execute(text("""
        INSERT INTO core.product (sku, name, category, brand_tier, pack_size, unit, cost, currency, is_kvi, source, world_version)
        VALUES (:sku, :name, :cat, 'NATIONAL', 1.000, 'kg', 6.0000, 'GBP', false, 'r4_fixture', :wv)
        ON CONFLICT DO NOTHING
    """), {"sku": sku, "wv": wv, "name": f"R4 Fixture {sku}", "cat": category})
    conn.execute(text("""
        INSERT INTO facts.our_price (sku, price_date, price, source, world_version)
        VALUES (:sku, :bd, 10.00, 'r4_fixture', :wv)
        ON CONFLICT DO NOTHING
    """), {"wv": wv, "sku": sku, "bd": bdate})
    conn.execute(text("""
        INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version)
        VALUES (:sku, :sid, :bd, 200, 'r4_fixture', :wv)
        ON CONFLICT DO NOTHING
    """), {"wv": wv, "sid": store_id, "sku": sku, "bd": bdate})
    # 7-day trailing sales = 100 units exact (6 * 14 + 16 = 100)
    for i in range(7):
        units = 16 if i == 0 else 14
        d = bdate - timedelta(days=i)
        conn.execute(text("""
            INSERT INTO facts.sales_daily (sku, store_id, sales_date, units, price, source, world_version)
            VALUES (:sku, :sid, :d, :u, 10.00, 'r4_fixture', :wv)
            ON CONFLICT DO NOTHING
        """), {"wv": wv, "sid": store_id, "sku": sku, "d": d, "u": units})

    # Seed an active supplier contract row so physical-immutability hashing covers NONEMPTY rows
    cid = "R4_COMMODITY"
    conn.execute(text("""
        INSERT INTO commodity.instrument (commodity_id, name, category, canonical_unit, quote_currency, source_id, valid_from)
        VALUES (:cid, 'R4 Grain', :cat, 'kg', 'GBP', 'r4_fixture', :vf)
        ON CONFLICT DO NOTHING
    """), {"cid": cid, "cat": category, "vf": date(2026, 1, 1)})
    conn.execute(text("""
        INSERT INTO commodity.supplier_contract (contract_ref, commodity_id, supplier_name, hedged_fraction, fixed_price_fraction, pass_through_cap, valid_from, evidence_origin)
        VALUES ('R4-CONTRACT-1', :cid, 'R4 Supplier Ltd', 0.2500, 0.2500, 0.8000, :vf, 'SYNTHETIC_DEMO')
        ON CONFLICT DO NOTHING
    """), {"cid": cid, "vf": date(2026, 1, 1)})

    comp_id = uuid4()
    comp_cycle = uuid4()
    conn.execute(text("""
        INSERT INTO recs.recommendation (
            id, cycle_id, agent, action_type, scope_key, scope, proposal, evidence,
            constraints_checked, confidence, narrative, narrative_source, model_versions,
            data_snapshot_id, as_of_date, schema_version, status, expires_at,
            content_checksum, recommendation_evidence_fingerprint, data_fingerprint
        ) VALUES (
            :id, :cid, 'competitive', 'HOLD', :skey, CAST(:scope AS jsonb), CAST(:prop AS jsonb),
            '[]'::jsonb, '[]'::jsonb, 1.000, 'Synthetic HOLD baseline for R4 paired test.', 'template',
            '[]'::jsonb, :snap, :bd, '1.0.0', 'PENDING', :exp,
            :chk, :efp, :efp
        )
    """), {
        "id": comp_id, "cid": comp_cycle,
        "skey": f"sku={sku}|competitor=COMP-A",
        "scope": json.dumps({"sku": sku, "category": category, "competitor": "COMP-A", "name": f"R4 {sku}"}),
        "prop": json.dumps({"recommended_option": "HOLD", "current_price": "10.00", "competitor_price": "10.00", "new_price": "10.00"}),
        "snap": f"{wv}@{bdate.isoformat()}",
        "bd": bdate, "exp": datetime(2027, 1, 15, tzinfo=UTC),
        "chk": hashlib.sha256(f"chk:{comp_id}".encode()).hexdigest(),
        "efp": hashlib.sha256(f"efp:{comp_id}".encode()).hexdigest(),
    })

    comm_est_id = uuid4()
    conn.execute(text("""
        INSERT INTO commodity.cost_estimate (
            estimate_id, sku, commodity_id, world_version, scenario_id, as_of_date,
            previous_unit_cost, projected_unit_cost, raw_material_saving_per_unit,
            effective_saving_per_unit, cost_change_pct, earliest_applicable_date,
            supplier_pass_through, cost_status, reason_codes, evidence_fingerprint
        ) VALUES (
            :eid, :sku, :cid, :wv, :sc, :bd,
            6.0000, 6.0000, 0.0000,
            0.0000, 0.0000, :bd,
            1.0000, 'ESTIMATE', ARRAY['SYNTHETIC_R4_FIXTURE'], :efp
        )
    """), {
        "eid": comm_est_id, "cid": cid, "sku": sku, "wv": wv, "sc": sc, "bd": bdate,
        "efp": hashlib.sha256(f"ce:{comm_est_id}".encode()).hexdigest(),
    })
    return {"competitive_id": str(comp_id), "commodity_estimate_id": str(comm_est_id), "store_id": store_id}


def test_phase5r4_budget_window_grid_and_five_agent_reversal(test_db_url) -> None:
    migrate(test_db_url, reset=True)
    load_mockworld(test_db_url)
    eng = get_engine(test_db_url)
    app = create_app(test_db_url)
    client = TestClient(app)
    app.dependency_overrides[get_principal] = lambda: Principal(
        actor_id="dir-r4", role="category_director", allowed_categories=None
    )

    try:
        # ------------------------------------------------------------------
        # 1. Nonzero-index winner reservation = 195.00, sensitivity BASE = 105.00,
        #    prior approved 310 + 195 = 505 > 500 blocked (409)
        # ------------------------------------------------------------------
        win = HalfOpenWindow(start_date=date(2026, 12, 1), end_date=date(2026, 12, 8))
        w175 = evaluate_candidate_eligibility(
            candidate_id="WIN-175",
            sku="R4-BUD-WIN",
            category="r4_budget",
            store_scope="ALL",
            window=win,
            regular_price=Decimal("10.00"),
            promo_price=Decimal("9.00"),
            unit_cost=Decimal("6.00"),
            baseline_fulfilled_units=100,
            expected_demand_units=175,
            available_stock_units=200,
            incremental_fixed_cost=Decimal("20.00"),
        )
        st_win = run_promotion_agent(
            world_version="w1-r4-bud",
            scenario_id="baseline",
            campaign_ref="CAMP-R4-WIN",
            category="r4_budget",
            sku="R4-BUD-WIN",
            store_scope="ALL",
            business_date=date(2026, 11, 29),
            knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            window=win,
            regular_price=Decimal("10.00"),
            promo_price=Decimal("9.00"),
            unit_cost=Decimal("6.00"),
            baseline_fulfilled_units=100,
            expected_demand_units=150,
            available_stock_units=200,
            incremental_fixed_cost=Decimal("20.00"),
            extra_candidates=[w175],
        )
        rec_win = st_win["recommendation"]
        st_prior = run_promotion_agent(
            world_version="w1-r4-bud",
            scenario_id="baseline",
            campaign_ref="CAMP-R4-PRIOR",
            category="r4_budget",
            sku="R4-BUD-PRIOR",
            store_scope="ALL",
            business_date=date(2026, 11, 29),
            knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            window=win,
            regular_price=Decimal("10.00"),
            promo_price=Decimal("9.00"),
            unit_cost=Decimal("6.00"),
            baseline_fulfilled_units=100,
            expected_demand_units=290,
            available_stock_units=300,
            incremental_fixed_cost=Decimal("20.00"),  # exposure = 20 + 290*1 = 310
        )
        rec_prior = st_prior["recommendation"]

        with eng.begin() as conn:
            conn.execute(text("INSERT INTO core.store (store_id, name, region, format, source, world_version) VALUES ('S-R4-BUD', 'R4 Budget Store', 'SOUTH', 'SUPERMARKET', 'r4', 'w1-r4-bud') ON CONFLICT DO NOTHING"))
            for _sku, _oh in (("R4-BUD-WIN", 200), ("R4-BUD-PRIOR", 300), ("R4-WIN-E", 200)):
                conn.execute(text("INSERT INTO core.product (sku, name, category, brand_tier, pack_size, unit, cost, currency, is_kvi, source, world_version) VALUES (:sku, :sku, 'r4_budget', 'NATIONAL', 1.000, 'kg', 6.0000, 'GBP', false, 'r4', 'w1-r4-bud') ON CONFLICT DO NOTHING"), {"sku": _sku})
                conn.execute(text("INSERT INTO facts.our_price (sku, price_date, price, source, world_version) VALUES (:sku, '2026-11-29', 10.00, 'r4', 'w1-r4-bud') ON CONFLICT DO NOTHING"), {"sku": _sku})
                conn.execute(text("INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version) VALUES (:sku, 'S-R4-BUD', '2026-11-29', :oh, 'r4', 'w1-r4-bud') ON CONFLICT DO NOTHING"), {"sku": _sku, "oh": _oh})
            promotion_store.persist_agent_run(
                conn, run_id=st_win["run_id"], agent_version=PROMO_AGENT_VER,
                world_version=rec_win.world_version, scenario_id=rec_win.scenario_id,
                business_date=rec_win.business_date, policy_version=rec_win.policy_version,
                policy_digest=rec_win.policy_digest, status="SUCCEEDED", recommendation_count=1,
            )
            promotion_store.persist_recommendation(conn, rec_win, idempotency_key=f"r4:win:{rec_win.recommendation_id}", emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0000", "currency": "GBP"})
            promotion_store.persist_agent_run(
                conn, run_id=st_prior["run_id"], agent_version=PROMO_AGENT_VER,
                world_version=rec_prior.world_version, scenario_id=rec_prior.scenario_id,
                business_date=rec_prior.business_date, policy_version=rec_prior.policy_version,
                policy_digest=rec_prior.policy_digest, status="SUCCEEDED", recommendation_count=1,
            )
            promotion_store.persist_recommendation(conn, rec_prior, idempotency_key=f"r4:prior:{rec_prior.recommendation_id}", emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0000", "currency": "GBP"})
            win_res = Decimal(str(conn.execute(
                text("SELECT reserved_amount FROM promotion.budget_reservation WHERE recommendation_id = :id"),
                {"id": rec_win.recommendation_id},
            ).scalar_one()))
            prior_res = Decimal(str(conn.execute(
                text("SELECT reserved_amount FROM promotion.budget_reservation WHERE recommendation_id = :id"),
                {"id": rec_prior.recommendation_id},
            ).scalar_one()))

        assert win_res == Decimal("195.0000")
        assert prior_res == Decimal("310.0000")

        sens = client.get(f"/api/promotion/recommendations/{rec_win.recommendation_id}/sensitivity")
        assert sens.status_code == 200
        base_s = next(s for s in sens.json()["scenarios"] if s["scenario"] == "BASE")
        assert base_s["delta_vs_baseline"] == "105.00"

        ok_prior = client.post(f"/api/promotion/recommendations/{rec_prior.recommendation_id}/approve", json={
            "decision": "APPROVED", "reason": "Prior 310 spend", "shown_checksum": rec_prior.content_checksum,
            "acknowledged_estimate": True, "acknowledged_risks": True,
        })
        assert ok_prior.status_code == 200

        blocked_win = client.post(f"/api/promotion/recommendations/{rec_win.recommendation_id}/approve", json={
            "decision": "APPROVED", "reason": "Would reach 505 > 500", "shown_checksum": rec_win.content_checksum,
            "acknowledged_estimate": True, "acknowledged_risks": True,
        })
        assert blocked_win.status_code == 409
        assert "CATEGORY_BUDGET_EXCEEDED" in blocked_win.json()["detail"]["reason_codes"]

        # Mismatched reservation amount rejected (409)
        st_mm = run_promotion_agent(
            world_version="w1-r4-mm",
            scenario_id="baseline",
            campaign_ref="CAMP-R4-MM",
            category="r4_mm",
            sku="R4-MM",
            store_scope="ALL",
            business_date=date(2026, 11, 29),
            knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            window=win,
            regular_price=Decimal("10.00"),
            promo_price=Decimal("9.00"),
            unit_cost=Decimal("6.00"),
            baseline_fulfilled_units=100,
            expected_demand_units=150,
            available_stock_units=200,
            incremental_fixed_cost=Decimal("20.00"),
        )
        rec_mm = st_mm["recommendation"]
        with eng.begin() as conn:
            conn.execute(text("INSERT INTO core.store (store_id, name, region, format, source, world_version) VALUES ('S-R4-BUD', 'R4 Budget Store', 'SOUTH', 'SUPERMARKET', 'r4', 'w1-r4-bud') ON CONFLICT DO NOTHING"))
            for _sku, _oh in (("R4-BUD-WIN", 200), ("R4-BUD-PRIOR", 300), ("R4-WIN-E", 200)):
                conn.execute(text("INSERT INTO core.product (sku, name, category, brand_tier, pack_size, unit, cost, currency, is_kvi, source, world_version) VALUES (:sku, :sku, 'r4_budget', 'NATIONAL', 1.000, 'kg', 6.0000, 'GBP', false, 'r4', 'w1-r4-bud') ON CONFLICT DO NOTHING"), {"sku": _sku})
                conn.execute(text("INSERT INTO facts.our_price (sku, price_date, price, source, world_version) VALUES (:sku, '2026-11-29', 10.00, 'r4', 'w1-r4-bud') ON CONFLICT DO NOTHING"), {"sku": _sku})
                conn.execute(text("INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version) VALUES (:sku, 'S-R4-BUD', '2026-11-29', :oh, 'r4', 'w1-r4-bud') ON CONFLICT DO NOTHING"), {"sku": _sku, "oh": _oh})
            promotion_store.persist_agent_run(
                conn, run_id=st_mm["run_id"], agent_version=PROMO_AGENT_VER,
                world_version=rec_mm.world_version, scenario_id=rec_mm.scenario_id,
                business_date=rec_mm.business_date, policy_version=rec_mm.policy_version,
                policy_digest=rec_mm.policy_digest, status="SUCCEEDED", recommendation_count=1,
            )
            promotion_store.persist_recommendation(conn, rec_mm, idempotency_key=f"r4:mm:{rec_mm.recommendation_id}", emit_outbox=False)
            conn.execute(
                text("UPDATE promotion.budget_reservation SET reserved_amount = 100.00 WHERE recommendation_id = :id"),
                {"id": rec_mm.recommendation_id},
            )
        mm_resp = client.post(f"/api/promotion/recommendations/{rec_mm.recommendation_id}/approve", json={
            "decision": "APPROVED", "reason": "Tampered reservation", "shown_checksum": rec_mm.content_checksum,
            "acknowledged_estimate": True, "acknowledged_risks": True,
        })
        assert mm_resp.status_code == 409
        assert "RESERVATION_AMOUNT_MISMATCH" in mm_resp.json()["detail"]["reason_codes"]

        # ------------------------------------------------------------------
        # 2. Non-overlapping later window MUST NOT stale earlier window on approval
        # ------------------------------------------------------------------
        st_e = run_promotion_agent(
            world_version="w1-r4-nonov", scenario_id="baseline", campaign_ref="CAMP-E",
            category="r4_nonov", sku="R4-NONOV", store_scope="ALL",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
            window=HalfOpenWindow(start_date=date(2026, 12, 1), end_date=date(2026, 12, 8)),
            regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
            baseline_fulfilled_units=100, expected_demand_units=150, available_stock_units=200,
            incremental_fixed_cost=Decimal("20.00"),
        )
        st_l = run_promotion_agent(
            world_version="w1-r4-nonov", scenario_id="baseline", campaign_ref="CAMP-L",
            category="r4_nonov", sku="R4-NONOV", store_scope="ALL",
            business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 5, tzinfo=UTC),
            window=HalfOpenWindow(start_date=date(2026, 12, 25), end_date=date(2027, 1, 1)),
            regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
            baseline_fulfilled_units=100, expected_demand_units=150, available_stock_units=200,
            incremental_fixed_cost=Decimal("20.00"),
        )
        rec_e, rec_l = st_e["recommendation"], st_l["recommendation"]
        with eng.begin() as conn:
            conn.execute(text("INSERT INTO core.store (store_id, name, region, format, source, world_version) VALUES ('S-R4-NV', 'R4 NV Store', 'SOUTH', 'SUPERMARKET', 'r4', 'w1-r4-nonov') ON CONFLICT DO NOTHING"))
            conn.execute(text("INSERT INTO core.product (sku, name, category, brand_tier, pack_size, unit, cost, currency, is_kvi, source, world_version) VALUES ('R4-NONOV', 'R4-NONOV', 'r4_nonov', 'NATIONAL', 1.000, 'kg', 6.0000, 'GBP', false, 'r4', 'w1-r4-nonov') ON CONFLICT DO NOTHING"))
            conn.execute(text("INSERT INTO facts.our_price (sku, price_date, price, source, world_version) VALUES ('R4-NONOV', '2026-11-29', 10.00, 'r4', 'w1-r4-nonov') ON CONFLICT DO NOTHING"))
            conn.execute(text("INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version) VALUES ('R4-NONOV', 'S-R4-NV', '2026-11-29', 200, 'r4', 'w1-r4-nonov') ON CONFLICT DO NOTHING"))
            for st_x, r_x in ((st_e, rec_e), (st_l, rec_l)):
                promotion_store.persist_agent_run(
                    conn, run_id=st_x["run_id"], agent_version=PROMO_AGENT_VER,
                    world_version=r_x.world_version, scenario_id=r_x.scenario_id,
                    business_date=r_x.business_date, policy_version=r_x.policy_version,
                    policy_digest=r_x.policy_digest, status="SUCCEEDED", recommendation_count=1,
                )
                promotion_store.persist_recommendation(conn, r_x, idempotency_key=f"r4:nv:{r_x.recommendation_id}", emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0000", "currency": "GBP"})
                promotion_store.supersede_pending_recommendations(
                    conn, world_version=r_x.world_version, scenario_id=r_x.scenario_id,
                    sku=r_x.sku, store_scope=r_x.store_scope,
                    exclude_recommendation_id=r_x.recommendation_id,
                    window_start=r_x.window.start_date, window_end=r_x.window.end_date,
                )
        ok_e = client.post(f"/api/promotion/recommendations/{rec_e.recommendation_id}/approve", json={
            "decision": "APPROVED", "reason": "Nonoverlapping earlier window", "shown_checksum": rec_e.content_checksum,
            "acknowledged_estimate": True, "acknowledged_risks": True,
        })
        assert ok_e.status_code == 200

        # ------------------------------------------------------------------
        # 3. Worker planning reachability with generate_grid=True + explicit map
        # ------------------------------------------------------------------
        now = datetime.now(UTC)
        grid_cref = f"CAMP-GRID-{uuid4().hex[:6]}"
        with eng.begin() as conn:
            register_all_subscriptions(conn)
            publish_event(conn, EventEnvelope(
                event_id=uuid4(),
                event_type="promotion.campaign_plan.requested.v1",
                producer="r4_test",
                aggregate_type="promotion_campaign",
                aggregate_id=grid_cref,
                occurred_at=now,
                available_at=now,
                correlation_id=uuid4(),
                idempotency_key=f"r4:grid:{grid_cref}",
                world_version="w1-r4-grid",
                scenario_id="baseline",
                scope_key="R4-GRID:ALL",
                payload=PromotionCampaignPlanRequestedPayload(
                    campaign_ref=grid_cref, sku="R4-GRID", category="r4_grid", store_scope="ALL",
                    window_start="2026-12-01", window_end="2026-12-08", business_date="2026-11-29",
                    regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
                    baseline_fulfilled_units=100, expected_demand_units=150, available_stock_units=200,
                    incremental_fixed_cost=Decimal("20.00"),
                    generate_grid=True,
                    grid_demand_by_discount={"5.0": 120, "10.0": 150, "15.0": 165, "20.0": 170},
                    fixture_mode=True,
                ),
            ))
        g_handlers = build_default_consumer_handlers()
        g_handlers["promotion_optimization_agent.v1"] = lambda conn, env: __import__("agents.promotion.consumer", fromlist=["handle_promotion_event"]).handle_promotion_event(conn, env, allow_fixture_mode=True)
        g_counts = run_worker_once(eng, worker_id="r4-grid-w", handlers=g_handlers, batch_size=20)
        assert g_counts["retry_wait"] == 0 and g_counts["dead_letter"] == 0
        with eng.connect() as conn:
            g_row = conn.execute(
                text("SELECT alternatives_json FROM promotion.recommendation WHERE campaign_ref = :c"),
                {"c": grid_cref},
            ).mappings().one()
        assert len(g_row["alternatives_json"]) > 1

        # ------------------------------------------------------------------
        # 4. Paired connected 5-agent Scenarios A (fixed=20 -> PROMOTE) and B (fixed=60 -> HOLD)
        # ------------------------------------------------------------------
        bdate = date(2026, 11, 29)
        traces: dict[str, object] = {}

        for label, fixed_str, expected_action, expected_delta, store_id in (
            ("A_PROMOTE", "20.00", "PROMOTE", "30.00", "S-R4-A"),
            ("B_HOLD", "60.00", "HOLD_CURRENT_PRICE", "-10.00", "S-R4-B"),
        ):
            wv = f"w1-r4-pair-{label.lower()}"
            sku = f"SKU-R4-{label}"
            with eng.begin() as conn:
                ids = _seed_sku_fixture(conn, wv=wv, sc="baseline", sku=sku, store_id=store_id, category="r4_pair", bdate=bdate)
                register_all_subscriptions(conn)
                corr = uuid4()
                cref = f"CAMP-R4-{label}"
                publish_event(conn, EventEnvelope(
                    event_id=uuid4(),
                    event_type="promotion.campaign_plan.requested.v1",
                    producer="r4_pair_harness",
                    aggregate_type="promotion_campaign",
                    aggregate_id=cref,
                    occurred_at=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
                    available_at=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
                    correlation_id=corr,
                    idempotency_key=f"r4:pair:{label}",
                    world_version=wv,
                    scenario_id="baseline",
                    scope_key=f"{sku}:ALL",
                    payload=PromotionCampaignPlanRequestedPayload(
                        campaign_ref=cref, sku=sku, category="r4_pair", store_scope="ALL",
                        window_start="2026-12-01", window_end="2026-12-08", business_date=bdate.isoformat(),
                        regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
                        baseline_fulfilled_units=100, expected_demand_units=150, available_stock_units=200,
                        incremental_fixed_cost=Decimal(fixed_str),
                    ),
                ))
            with eng.connect() as conn:
                before_hashes = {
                    "facts.our_price": _table_hash(conn, "facts.our_price"),
                    "facts.stock_snapshot": _table_hash(conn, "facts.stock_snapshot"),
                    "commodity.supplier_contract": _table_hash(conn, "commodity.supplier_contract"),
                }
            counts = _drain_worker(eng, f"r4-w-{label}")
            assert counts["retry_wait"] == 0
            assert counts["dead_letter"] == 0
            with eng.connect() as conn:
                p_row = conn.execute(
                    text("SELECT * FROM promotion.recommendation WHERE world_version = :wv"),
                    {"wv": wv},
                ).mappings().one()
                c_row = conn.execute(
                    text("SELECT * FROM commercial.recommendation WHERE world_version = :wv ORDER BY created_at DESC LIMIT 1"),
                    {"wv": wv},
                ).mappings().one()
                receipts = conn.execute(text("""
                    SELECT d.consumer_id, o.event_type, d.status, d.attempt_count,
                           o.event_id::text AS event_id,
                           o.correlation_id::text AS correlation_id,
                           o.causation_id::text AS causation_id
                    FROM events.delivery d JOIN events.outbox o ON o.event_id = d.event_id
                    WHERE o.world_version = :wv
                    ORDER BY d.completed_at NULLS LAST, d.created_at
                """), {"wv": wv}).mappings().all()

            assert Decimal(str(p_row["delta_vs_baseline"])) == Decimal(expected_delta)
            assert c_row["selected_action"] == expected_action
            ev_snap = c_row["evidence_snapshot"]
            assert ev_snap["promotion_ref_id"] == str(p_row["recommendation_id"])
            assert ev_snap["promotion_source"]["incremental_fixed_cost"] == f"{Decimal(fixed_str):.4f}"

            if label == "A_PROMOTE":
                # HTTP director approval on Scenario A commercial recommendation
                resp = client.post(
                    f"/api/commercial/recommendations/{c_row['recommendation_id']}/approve",
                    json={
                        "reason": "Director approves R4 Scenario A PROMOTE",
                        "shown_checksum": c_row["content_checksum"],
                        "acknowledge_unvalidated_assumptions": True,
                    },
                )
                assert resp.status_code == 200
                http_review = resp.json()
            else:
                # Separate stale-evidence check on Scenario B: reject linked promotion -> commercial approve returns 409!
                rej = client.post(
                    f"/api/promotion/recommendations/{p_row['recommendation_id']}/reject",
                    json={
                        "decision": "REJECTED",
                        "reason": "Reject promotion to test commercial staleness",
                        "shown_checksum": p_row["content_checksum"],
                        "acknowledged_estimate": True,
                        "acknowledged_risks": True,
                    },
                )
                assert rej.status_code == 200
                stale = client.post(
                    f"/api/commercial/recommendations/{c_row['recommendation_id']}/approve",
                    json={
                        "reason": "Attempt approving stale commercial rec",
                        "shown_checksum": c_row["content_checksum"],
                        "acknowledge_unvalidated_assumptions": True,
                    },
                )
                assert stale.status_code == 409
                assert "STALE_PROMOTION_REF" in stale.json()["detail"]["reason_codes"]
                assert stale.json()["detail"]["requires_regeneration"] is True
                http_review = {"status_code": 409, "detail": stale.json()["detail"]}

            with eng.connect() as conn:
                after_hashes = {
                    "facts.our_price": _table_hash(conn, "facts.our_price"),
                    "facts.stock_snapshot": _table_hash(conn, "facts.stock_snapshot"),
                    "commodity.supplier_contract": _table_hash(conn, "commodity.supplier_contract"),
                }
            assert before_hashes == after_hashes, f"physical tables mutated in {label}: {before_hashes} != {after_hashes}"

            traces[label] = {
                "world_version": wv,
                "sku": sku,
                "fixed_cost": fixed_str,
                "specialist_ids": {
                    **ids,
                    "promotion_recommendation_id": str(p_row["recommendation_id"]),
                    "commercial_recommendation_id": str(c_row["recommendation_id"]),
                },
                "promotion_action": p_row["action"],
                "promotion_delta_vs_baseline": str(p_row["delta_vs_baseline"]),
                "commercial_selected_action": c_row["selected_action"],
                "commercial_net_low": str(c_row["net_contribution_low"]),
                "commercial_reason_codes": list(c_row["reason_codes"]),
                "worker_counts": counts,
                "inbox_receipts": [dict(r) for r in receipts],
                "http_review": http_review,
                "table_hashes_before": before_hashes,
                "table_hashes_after": after_hashes,
                "physical_tables_unchanged": True,
            }

        with eng.connect() as conn:
            audit_res = audit.verify_chain(conn)

        assert audit_res["valid"] is True, f"audit chain invalid: {audit_res}"

        trace_path = os.environ.get("UC4_PHASE5R4_TRACE_PATH")
        if trace_path:
            Path(trace_path).write_text(json.dumps({
                "paired_scenarios": traces,
                "audit_chain": audit_res,
            }, indent=2, sort_keys=True), encoding="utf-8")
    finally:
        migrate(test_db_url, reset=True)
        load_mockworld(test_db_url)
