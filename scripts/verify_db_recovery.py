"""Permanent executable 5-agent populated PostgreSQL 16 backup & recovery runner (R3B.2V3-A1).

Safeguards:
- Strict disposable database prefix guard (must start with 'r3b2v_').
- Unique per-run database names: r3b2v_source_<tag>, r3b2v_restore_1_<tag>, r3b2v_restore_2_<tag>.
- Never prints or persists database credentials (uses redact_argv).
- Executes REAL production services, engines, agents, approval APIs, and event workers
  with zero direct SQL fabrication of calculated outputs, approvals, conflicts, or projections.
- Runs genuine pg_dump -Fc and pg_restore --exit-on-error --no-owner into BOTH restore DBs.
- Runs independent business reconciliation + 11 post-restore functional checks on BOTH restores.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time
from uuid import UUID, uuid4

from psycopg import errors as pg_errors
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from agents.commercial.graph import AGENT_VERSION as COMM_VER, run_commercial_agent
from agents.commodity.graph import AGENT_VERSION as CMDT_VER, run_commodity_agent
from agents.competitive import graph as comp_graph
from agents.inventory.graph import AGENT_VERSION as INV_VER, run_allocation_agent
from agents.promotion.consumer import (
    PROMOTION_CONSUMER_ID,
    handle_promotion_event,
    register_promotion_subscriptions,
)
from api import repo as comp_repo
from contracts.events import EventEnvelope, PromotionCampaignPlanRequestedPayload
from contracts.inventory_recommendations import DonorLocationState, RecipientDemandState
from db.migrate import APP_SCHEMAS, migrate
from engines.promotion import load_promotion_policy
from infra import (
    audit,
    commercial_decision_store,
    commodity_recommendation_store,
    inventory_recommendation_store,
)
from infra.db import get_engine
from infra.events.reference_consumers import register_reference_subscriptions
from infra.events.store import publish_event
from infra.promotion_portfolio import (
    compute_caller_intent_fingerprint,
    create_planning_cycle,
    lookup_portfolio_replay,
    plan_and_persist_portfolio,
)
from infra.promotion_store import PromotionConflictError, record_decision
from mockworld.load import load as load_mockworld
from scripts import recovery_fixture_contract as FX
from scripts.plan_promotions import _build_candidates_from_db
from scripts.populate_recovery_world import (
    exercise_dead_letter_and_requeue_lifecycle,
    populate_commodity_evidence_and_forecasts,
    populate_forecasting_via_engines,
    populate_inventory_via_services,
    populate_raw_promotion_fixtures,
)
from scripts.redaction import redact_argv
from scripts.verify_business_reconciliation import run_reconciliation


def _db_url(admin_url: str, dbname: str) -> str:
    return make_url(admin_url).set(database=dbname).render_as_string(hide_password=False)


def _recreate_disposable_db(admin_url: str, dbname: str) -> str:
    if not dbname.startswith("r3b2v_"):
        raise ValueError(f"REFUSING_NON_DISPOSABLE_DB_NAME: {dbname!r} must start with 'r3b2v_'")
    eng = create_engine(admin_url, isolation_level="AUTOCOMMIT", future=True)
    try:
        with eng.connect() as conn:
            exists = conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :d"), {"d": dbname}).first()
            if exists is not None:
                raise RuntimeError(f"DISPOSABLE_DB_COLLISION: database {dbname!r} already exists")
            conn.execute(text(f'CREATE DATABASE "{dbname}"'))
    finally:
        eng.dispose()
    return _db_url(admin_url, dbname)


def _sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _populate_all_five_agents(source_url: str) -> dict:
    """Populate r3b2v_source using genuine execution of ALL 5 agents + Services + Event Worker + Audit."""
    load_mockworld(source_url)
    eng = get_engine(source_url)
    _, pol_digest = load_promotion_policy()
    as_of = FX.AS_OF_DATE
    now = FX.BUSINESS_NOW
    wv, sid, donor_id = FX.WORLD_VERSION, FX.STORE_ID, FX.DONOR_LOCATION_ID
    sku_app, sku_pend, sku_rej, sku_evt = FX.SKU_APP, FX.SKU_PEND, FX.SKU_REJ, FX.SKU_EVT
    agents_executed: list[str] = []

    # --- 0. Register reference event subscriptions BEFORE publishing business events ---
    with eng.begin() as conn:
        register_reference_subscriptions(conn)

    # --- AGENT 1: COMPETITIVE PRICING + REAL API APPROVAL + GENUINE REVISION CONFLICT ---
    comp_out = comp_graph.run(as_of=as_of, db_url=source_url, llm="template")
    comp_count = len(comp_out.get("emitted", [])) if isinstance(comp_out, dict) else 0
    with eng.connect() as conn:
        comp_rows = conn.execute(text(
            "SELECT id, scope->>'sku' AS sku FROM recs.recommendation WHERE agent='competitive' ORDER BY scope->>'sku' ASC, id ASC"
        )).mappings().all()
    if not comp_rows:
        raise RuntimeError(f"COMPETITIVE_AGENT_PRODUCED_ZERO_RECS (emitted={comp_count})")

    approved_comp_id = comp_rows[0]["id"]
    approved_comp_sku = str(comp_rows[0]["sku"])
    comp_detail = comp_repo.get_recommendation(eng, approved_comp_id)
    comp_repo.decide(
        eng,
        approved_comp_id,
        "APPROVED",
        FX.PRICING_ACTOR,
        "Recovery A1 competitive approval via api/repo.decide",
        comp_detail["shown_checksum"],
        acknowledge_unvalidated_assumptions=True,
    )

    # Mutate live competitor evidence for the approved SKU and rerun competitive agent
    # -> `agents/competitive/store.py:save()` genuinely detects conflict and inserts `recs.revision_conflict`!
    with eng.begin() as conn:
        cp_row = conn.execute(text("""
            SELECT competitor_id, price_date, price FROM facts.competitor_price
            WHERE sku = :sku ORDER BY price_date DESC LIMIT 1
        """), {"sku": approved_comp_sku}).mappings().first()
        if cp_row is not None:
            new_cp = (Decimal(str(cp_row["price"])) - Decimal("0.25")).quantize(Decimal("0.01"))
            if new_cp <= Decimal("0.01"):
                new_cp = Decimal(str(cp_row["price"])) + Decimal("0.25")
            conn.execute(text("""
                UPDATE facts.competitor_price SET price = :p
                WHERE competitor_id = :cid AND sku = :sku AND price_date = :pd
            """), {"p": new_cp, "cid": cp_row["competitor_id"], "sku": approved_comp_sku, "pd": cp_row["price_date"]})
    comp_graph.run(as_of=as_of, db_url=source_url, llm="template")
    agents_executed.append("competitive")

    # --- Seed shared recovery store/warehouse/SKUs ---
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO core.store (store_id,name,region,format,source,world_version) VALUES (:s,'Recovery Store','SOUTH','SUPERMARKET','r3b2v_seed',:w) ON CONFLICT DO NOTHING"), {"s": sid, "w": wv})
        conn.execute(text("INSERT INTO inventory.location (location_id,name,location_type,region,store_id,is_active,source,world_version,scenario_id) VALUES (:s,'Recovery Store','STORE','SOUTH',:s,true,'r3b2v_seed',:w,'baseline') ON CONFLICT DO NOTHING"), {"s": sid, "w": wv})
        conn.execute(text("INSERT INTO inventory.location (location_id,name,location_type,region,store_id,is_active,source,world_version,scenario_id) VALUES (:l,'Recovery DC','WAREHOUSE','SOUTH',NULL,true,'r3b2v_seed',:w,'baseline') ON CONFLICT DO NOTHING"), {"l": donor_id, "w": wv})
        for sku, cost in ((sku_app, "6.0050"), (sku_pend, "6.0000"), (sku_rej, "7.0000"), (sku_evt, "6.0000")):
            conn.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES (:sku,:sku,'snacks','NATIONAL',1,'kg',:c,'GBP',false,'r3b2v_seed',:w) ON CONFLICT DO NOTHING"), {"sku": sku, "c": Decimal(cost), "w": wv})
            conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',10.00,'r3b2v_seed',:w) ON CONFLICT DO NOTHING"), {"sku": sku, "w": wv})
            conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',500,'r3b2v_seed',:w) ON CONFLICT DO NOTHING"), {"sku": sku, "s": sid, "w": wv})

    # --- INVENTORY EVIDENCE VIA REAL SERVICES + ENGINE ---
    populate_inventory_via_services(eng, wv=wv, sku_app=sku_app, sid=sid, donor_id=donor_id, as_of=as_of, now=now)

    # --- AGENT 2: INVENTORY ALLOCATION + REAL APPROVAL (creates inventory.planning_commitment!) ---
    inv_state = run_allocation_agent(
        sku=sku_app, world_version=wv, scenario_id=FX.SCENARIO_ID, origin_date=as_of,
        donors=[DonorLocationState(location_id=donor_id, physical_stock=FX.INV_EXPECTED_PHYSICAL, reserved_stock=FX.INV_EXPECTED_RESERVED, safety_stock=FX.INV_SAFETY_STOCK, projected_own_demand=10, transfer_cost_per_unit_low=Decimal("0.20"), transfer_cost_per_unit_high=Decimal("0.35"), transit_days=1)],
        recipients=[RecipientDemandState(location_id=sid, physical_stock=10, reserved_stock=0, safety_stock=10, scenario_demand=40, unit_contribution_margin=Decimal("4.00"))],
        case_pack_qty=10,
    )
    inv_rec = inv_state["recommendations"][0]
    with eng.begin() as conn:
        inventory_recommendation_store.persist_agent_run(conn, run_id=inv_state["run_id"], agent_version=INV_VER, world_version=wv, origin_date=as_of, policy_version=inv_rec.policy_version, status="SUCCEEDED", scenario_id=FX.SCENARIO_ID, opportunity_count=1, recommendation_count=1)
        inventory_recommendation_store.persist_recommendation(conn, inv_rec, idempotency_key="r3b2v-inv-ik-1")
        inv_chk = conn.execute(text("SELECT content_checksum FROM inventory.recommendation WHERE recommendation_id=:id"), {"id": inv_rec.recommendation_id}).scalar_one()
    inventory_recommendation_store.decide_recommendation(
        eng, recommendation_id=inv_rec.recommendation_id, actor_id="r3b2va1.inv.mgr",
        actor_role="inventory_manager", outcome="APPROVED",
        reason="Recovery A1 inventory approval via store", shown_checksum=inv_chk,
    )
    agents_executed.append("inventory")

    # --- FORECASTING & REPLENISHMENT VIA REAL ENGINES & STORE (50 points across 1,7,14,28d!) ---
    fc_res = populate_forecasting_via_engines(eng, wv=wv, sku_app=sku_app, sid=sid, as_of=as_of, now=now)

    # --- COMMODITY EVIDENCE & FORECASTS BEFORE AGENT 3 (real USD->GBP 0.785 FX!) ---
    cmdt_ev = populate_commodity_evidence_and_forecasts(eng, wv=wv, sku_app=sku_app, as_of=as_of, now=now)

    # --- AGENT 3: COMMODITY INTELLIGENCE + REAL APPROVAL ---
    cmdt_state = run_commodity_agent(
        sku=sku_app, commodity_id=FX.CMDT_USD_ID, world_version=wv, business_date=as_of,
        previous_unit_cost=FX.CMDT_PREV_UNIT_COST,
        quotes=cmdt_ev["usd_quotes_norm"],
        exposure=cmdt_ev["exposure"],
        retail_price=FX.COMM_CURRENT_PRICE, estimated_volume=150, inventory_coverage_days=10,
        scenario_id=FX.SCENARIO_ID, knowledge_cutoff=now,
        source_quote_ids=[q.quote_id for q in cmdt_ev["usd_quotes_norm"]],
        fx_quote_id=cmdt_ev["fx_quote_id"],
    )
    cmdt_rec = cmdt_state["recommendation"]
    with eng.begin() as conn:
        commodity_recommendation_store.persist_agent_run(conn, run_id=cmdt_state["run_id"], agent_version=CMDT_VER, world_version=wv, scenario_id=FX.SCENARIO_ID, business_date=as_of, policy_version=cmdt_rec.policy_version, status="SUCCEEDED", recommendation_count=1)
        commodity_recommendation_store.persist_recommendation(conn, cmdt_rec, idempotency_key="r3b2v-cmdt-ik-1")
        cmdt_chk = conn.execute(text("SELECT content_checksum FROM commodity.recommendation WHERE recommendation_id=:id"), {"id": cmdt_rec.recommendation_id}).scalar_one()
    commodity_recommendation_store.decide_recommendation(
        eng, recommendation_id=cmdt_rec.recommendation_id, actor_id="r3b2va1.cmdt.mgr",
        actor_role="commodity_manager", outcome="APPROVED",
        reason="Recovery A1 commodity approval via store", shown_checksum=cmdt_chk,
    )
    agents_executed.append("commodity")

    # --- AGENT 5: PROMOTION OPTIMIZATION ---
    populate_raw_promotion_fixtures(eng, wv=wv, sku_app=sku_app, sid=sid, now=now)
    cyc = FX.CYCLE_ID
    with eng.begin() as conn:
        conn.execute(text("""
            INSERT INTO promotion.funding_term (
                funding_id, world_version, scenario_id, sku, supplier_name,
                per_unit_funding, cap_amount, currency, valid_from, valid_to, verified, evidence_origin, created_at
            ) VALUES (:id,:w,'baseline',:sku,'RecovSupplier',:fpu,:cap,'GBP','2026-11-01','2026-12-31',true,'ASSUMPTION','2026-11-29T08:00:00Z')
        """), {"id": uuid4(), "w": wv, "sku": sku_app, "fpu": FX.PROMO_FUNDING_PER_UNIT, "cap": FX.PROMO_FUNDING_CAP})
        create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id=FX.SCENARIO_ID, category=FX.CATEGORY, cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=FX.PROMO_CYCLE_BUDGET_LIMIT)
        specs = [
            {"candidate_id": "R3B2V-C1", "sku": sku_app, "store_scope": sid, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "20.00"},
            {"candidate_id": "R3B2V-C2", "sku": sku_pend, "store_scope": sid, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "20.00"},
            {"candidate_id": "R3B2V-C3", "sku": sku_rej, "store_scope": sid, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "20.00"},
        ]
        fp = compute_caller_intent_fingerprint(mode="candidates_json", world_version=wv, scenario_id=FX.SCENARIO_ID, category=FX.CATEGORY, cycle_id=cyc, business_date=as_of, explicit_knowledge_cutoff=None, budget_limit=None, raw_specs=specs, policy_digest=pol_digest)
        src_map: dict = {}
        cands = _build_candidates_from_db(conn, world_version=wv, scenario_id=FX.SCENARIO_ID, category=FX.CATEGORY, business_date=as_of, knowledge_cutoff=now, specs=specs, source_inputs_out=src_map)
        p = plan_and_persist_portfolio(conn, world_version=wv, scenario_id=FX.SCENARIO_ID, category=FX.CATEGORY, business_date=as_of, knowledge_cutoff=now, caller_intent_fingerprint=fp, candidates=cands, cycle_id=cyc, idempotency_key="r3b2v-port-ik-1", source_inputs_by_candidate_id=src_map, discovery_summary={"sku_count": 3, "candidates_built": 3, "insufficient_evidence_count": 0, "discovered_skus": [sku_app, sku_pend, sku_rej]})
        rid_app = UUID(p["recommendation_ids"]["R3B2V-C1"])
        rid_pend = UUID(p["recommendation_ids"]["R3B2V-C2"])
        rid_rej = UUID(p["recommendation_ids"]["R3B2V-C3"])
        chk_app = conn.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid_app}).scalar_one()
        chk_pend = conn.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid_pend}).scalar_one()
        chk_rej = conn.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid_rej}).scalar_one()
        record_decision(conn, recommendation_id=rid_app, decision="APPROVED", decided_by="r3b2v.director", decided_role="category_director", reason="Approved recovery baseline", shown_checksum=chk_app, acknowledged_estimate=True, acknowledged_risks=True)
        record_decision(conn, recommendation_id=rid_rej, decision="REJECTED", decided_by="r3b2v.director", decided_role="category_director", reason="Rejected recovery baseline", shown_checksum=chk_rej, acknowledged_estimate=True, acknowledged_risks=True)
        register_promotion_subscriptions(conn)
        ev_payload = PromotionCampaignPlanRequestedPayload(
            campaign_ref="CAMP-R3B2V-EVT", sku=sku_evt, category=FX.CATEGORY, store_scope=sid,
            business_date="2026-11-29", window_start="2026-12-01", window_end="2026-12-08",
            regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0000"),
            baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=500,
            incremental_fixed_cost=Decimal("20.00"),
        )
        publish_event(conn, EventEnvelope(
            event_id=uuid4(), event_type="promotion.campaign_plan.requested.v1", schema_version="1.0.0",
            producer="r3b2v_recovery", aggregate_type="promotion_campaign", aggregate_id="r3b2v-evt-1",
            aggregate_version=1, occurred_at=now, available_at=now, correlation_id=uuid4(),
            idempotency_key="r3b2v-evt-ik-1", world_version=wv, scenario_id=FX.SCENARIO_ID,
            scope_key=f"sku={sku_evt}", payload=ev_payload,
        ))
    agents_executed.append("promotion")

    # --- GENUINE EVENT WORKERS + PROJECTIONS + DEAD-LETTER -> REQUEUE -> SUCCEEDED ---
    dlq_res = exercise_dead_letter_and_requeue_lifecycle(eng, promo_handler=handle_promotion_event)

    # --- AGENT 4: COMMERCIAL DECISION (consumes ALL real persisted upstream references!) ---
    with eng.connect() as conn:
        promo_src_row = conn.execute(text("""
            SELECT action, status, currency, recommended_promo_price, fulfilled_units,
                   funding_applied, delta_vs_baseline, incremental_fixed_cost, requires_escalation,
                   content_checksum, evidence_fingerprint
            FROM promotion.recommendation WHERE recommendation_id = :id
        """), {"id": rid_app}).mappings().one()
    promo_source = {
        "action": promo_src_row["action"],
        "source_status": promo_src_row["status"],
        "currency": promo_src_row["currency"],
        "promo_price": str(promo_src_row["recommended_promo_price"]),
        "expected_demand_units": FX.PROMO_DEMAND_UNITS,
        "available_stock_units": FX.PROMO_AVAILABLE_STOCK,
        "fulfilled_units": int(promo_src_row["fulfilled_units"]),
        "funding_applied": str(promo_src_row["funding_applied"]),
        "delta_vs_baseline": str(promo_src_row["delta_vs_baseline"]),
        "funding_per_unit": str(FX.PROMO_FUNDING_PER_UNIT),
        "funding_cap": str(FX.PROMO_FUNDING_CAP),
        "funding_verified": True,
        "funding_currency": "GBP",
        "incremental_fixed_cost": str(promo_src_row["incremental_fixed_cost"]),
        "requires_escalation": bool(promo_src_row["requires_escalation"]),
        "content_checksum": promo_src_row["content_checksum"],
        "evidence_fingerprint": promo_src_row["evidence_fingerprint"],
    }
    # Resolve the exact eligible forecast_run_id via the shared commercial data resolver
    from agents.commercial.data import resolve_eligible_forecast_window
    with eng.connect() as conn:
        elig_fc_id, _, _, _ = resolve_eligible_forecast_window(
            conn,
            world_version=wv,
            scenario_id=FX.SCENARIO_ID,
            sku=sku_app,
            origin_date=as_of,
            location_scope="NATIONAL",
        )
    comm_state = run_commercial_agent(
        sku=sku_app, category=FX.CATEGORY, world_version=wv, origin_date=as_of,
        current_price=FX.COMM_CURRENT_PRICE, match_price=FX.COMM_MATCH_PRICE,
        unit_cost=FX.COMM_UNIT_COST, projected_unit_cost=FX.COMM_UNIT_COST,
        hold_demand=FX.COMM_HOLD_DEMAND, match_demand=FX.COMM_MATCH_DEMAND,
        available_inventory=FX.COMM_AVAILABLE_STOCK,
        scenario_id=FX.SCENARIO_ID,
        inventory_ref_id=inv_rec.recommendation_id,
        commodity_ref_id=UUID(cmdt_ev["cost_estimate_id"]),
        forecast_run_id=elig_fc_id,
        promotion_ref_id=rid_app,
        promotion_source=promo_source,
    )
    comm_rec = comm_state["recommendation"]
    with eng.begin() as conn:
        commercial_decision_store.persist_agent_run(conn, run_id=comm_state["run_id"], agent_version=COMM_VER, world_version=wv, origin_date=as_of, policy_version=comm_rec.policy_version, status="SUCCEEDED", scenario_id=FX.SCENARIO_ID, recommendation_count=1)
        commercial_decision_store.persist_recommendation(conn, comm_rec, idempotency_key="r3b2v-comm-ik-1")
        comm_chk = conn.execute(text("SELECT content_checksum FROM commercial.recommendation WHERE recommendation_id=:id"), {"id": comm_rec.recommendation_id}).scalar_one()
    commercial_decision_store.decide_recommendation(
        eng, recommendation_id=comm_rec.recommendation_id, actor_id="r3b2va1.cat.dir",
        actor_role="category_director", outcome="APPROVED",
        reason="Recovery A1 commercial approval via store with full upstream lineage",
        shown_checksum=comm_chk,
    )
    agents_executed.append("commercial")

    with eng.connect() as conn:
        db_comp_cnt = int(conn.execute(text("SELECT count(*) FROM recs.recommendation WHERE agent='competitive'")).scalar_one())

    eng.dispose()
    return {
        "agents_executed": agents_executed,
        "world_version": wv, "store_id": sid, "donor_id": donor_id, "cycle_id": cyc,
        "plan_id": p["plan_id"], "portfolio_idempotency_key": "r3b2v-port-ik-1",
        "portfolio_request_fingerprint": fp,
        "rid_approved": str(rid_app), "chk_approved": chk_app,
        "rid_pending": str(rid_pend), "chk_pending": chk_pend,
        "rid_rejected": str(rid_rej),
        "comp_approved_id": str(approved_comp_id),
        "comp_approved_sku": approved_comp_sku,
        "inv_rec_id": str(inv_rec.recommendation_id),
        "cmdt_rec_id": str(cmdt_rec.recommendation_id),
        "cmdt_cost_estimate_id": str(cmdt_ev["cost_estimate_id"]),
        "fx_quote_id": str(cmdt_ev["fx_quote_id"]),
        "elig_fc_id": str(elig_fc_id),
        "comm_rec_id": str(comm_rec.recommendation_id),
        "competitive_rec_count": db_comp_cnt,
        "dlq_lifecycle": dlq_res,
    }


def _hash_str(s: str) -> str:
    return _sha256_bytes(s.encode("utf-8"))


def _capture_full_snapshot(db_url: str) -> tuple[dict, dict]:
    eng = get_engine(db_url)
    schemas_sql = ", ".join(f"'{s}'" for s in APP_SCHEMAS)
    with eng.connect() as conn:
        db_size = int(conn.execute(text("SELECT pg_database_size(current_database())")).scalar_one())
        pg_ver = str(conn.execute(text("SHOW server_version")).scalar_one())
        encoding = str(conn.execute(text("SHOW server_encoding")).scalar_one())
        tz = str(conn.execute(text("SHOW TimeZone")).scalar_one())
        migrations = list(conn.execute(text("SELECT filename FROM public.schema_migrations ORDER BY filename")).scalars().all())

        tables = [f"{r[0]}.{r[1]}" for r in conn.execute(text(f"SELECT table_schema, table_name FROM information_schema.tables WHERE table_type='BASE TABLE' AND table_schema IN ({schemas_sql}) ORDER BY 1, 2")).all()]
        table_counts, table_hashes, pop_report = {}, {}, []
        for t in tables:
            cnt = int(conn.execute(text(f"SELECT count(*) FROM {t}")).scalar_one())
            table_counts[t] = cnt
            row_texts = sorted(r[0] for r in conn.execute(text(f"SELECT to_jsonb(t)::text FROM {t} t")).all())
            table_hashes[t] = _hash_str("\n".join(row_texts))
            sch, tbl = t.split(".", 1)
            pop_report.append({"schema": sch, "table": tbl, "row_count": cnt, "status": "POPULATED" if cnt > 0 else "EMPTY"})

        columns_def = [
            {"table": f"{r[0]}.{r[1]}", "column": r[2], "pos": r[3], "type": r[4], "precision": r[5], "scale": r[6], "nullable": r[7], "default": r[8]}
            for r in conn.execute(text(f"""
                SELECT table_schema, table_name, column_name, ordinal_position, data_type,
                       numeric_precision, numeric_scale, is_nullable, column_default
                FROM information_schema.columns WHERE table_schema IN ({schemas_sql})
                ORDER BY 1, 2, 4
            """)).all()
        ]
        constraints_def = [
            {"table": r[0], "name": r[1], "type": r[2], "validated": bool(r[3]), "def_sha256": _hash_str(r[4])}
            for r in conn.execute(text(f"""
                SELECT n.nspname || '.' || c.relname, con.conname, con.contype::text, con.convalidated, pg_get_constraintdef(con.oid)
                FROM pg_constraint con
                JOIN pg_class c ON c.oid = con.conrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname IN ({schemas_sql}) ORDER BY 1, 2
            """)).all()
        ]
        indexes_def = [
            {"schema": r[0], "table": r[1], "name": r[2], "def_sha256": _hash_str(r[3])}
            for r in conn.execute(text(f"""
                SELECT schemaname, tablename, indexname, indexdef
                FROM pg_indexes WHERE schemaname IN ({schemas_sql}) ORDER BY 1, 2, 3
            """)).all()
        ]
        triggers_def = [
            {"table": r[0], "name": r[1], "enabled": r[2], "def_sha256": _hash_str(r[3])}
            for r in conn.execute(text(f"""
                SELECT n.nspname || '.' || c.relname, t.tgname, t.tgenabled::text, pg_get_triggerdef(t.oid)
                FROM pg_trigger t
                JOIN pg_class c ON c.oid = t.tgrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE NOT t.tgisinternal AND n.nspname IN ({schemas_sql}) ORDER BY 1, 2
            """)).all()
        ]
        functions_def = [
            {"schema": r[0], "name": r[1], "def_sha256": _hash_str(r[2])}
            for r in conn.execute(text(f"""
                SELECT n.nspname, p.proname || '(' || pg_get_function_identity_arguments(p.oid) || ')', pg_get_functiondef(p.oid)
                FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname IN ({schemas_sql}) AND p.prokind = 'f' ORDER BY 1, 2
            """)).all()
        ]
        views_def = [
            {"schema": r[0], "name": r[1], "def_sha256": _hash_str(r[2] or "")}
            for r in conn.execute(text(f"""
                SELECT schemaname, viewname, definition
                FROM pg_views WHERE schemaname IN ({schemas_sql}) ORDER BY 1, 2
            """)).all()
        ]
        matviews_def = [
            {"schema": r[0], "name": r[1], "def_sha256": _hash_str(r[2] or "")}
            for r in conn.execute(text(f"""
                SELECT schemaname, matviewname, definition
                FROM pg_matviews WHERE schemaname IN ({schemas_sql}) ORDER BY 1, 2
            """)).all()
        ]
        grants_def = [
            {"schema": r[0], "table": r[1], "grantee": r[2], "privilege": r[3]}
            for r in conn.execute(text(f"""
                SELECT table_schema, table_name, grantee, privilege_type
                FROM information_schema.table_privileges
                WHERE table_schema IN ({schemas_sql})
                ORDER BY 1, 2, 3, 4
            """)).all()
        ]
        seqs = {}
        seq_rows = conn.execute(text(f"""
            SELECT
                s.schemaname,
                s.sequencename,
                s.data_type::text,
                s.start_value,
                s.increment_by,
                s.min_value,
                s.max_value,
                s.cache_size,
                s.cycle,
                (
                    SELECT tn.nspname || '.' || t.relname || '.' || a.attname
                    FROM pg_depend d
                    JOIN pg_class sc ON sc.oid = d.objid
                    JOIN pg_namespace sn ON sn.oid = sc.relnamespace
                    JOIN pg_class t ON t.oid = d.refobjid
                    JOIN pg_namespace tn ON tn.oid = t.relnamespace
                    JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
                    WHERE sc.relkind = 'S' AND d.deptype IN ('a', 'i')
                      AND sn.nspname = s.schemaname AND sc.relname = s.sequencename
                    LIMIT 1
                ) AS owner
            FROM pg_sequences s
            WHERE s.schemaname IN ({schemas_sql})
            ORDER BY 1, 2
        """)).mappings().all()
        for sr in seq_rows:
            sch, sq = str(sr["schemaname"]), str(sr["sequencename"])
            r = conn.execute(text(f"SELECT last_value, is_called FROM {sch}.{sq}")).first()
            seqs[f"{sch}.{sq}"] = {
                "schema": sch,
                "name": sq,
                "data_type": str(sr["data_type"]),
                "start_value": str(sr["start_value"]),
                "increment_by": str(sr["increment_by"]),
                "min_value": str(sr["min_value"]),
                "max_value": str(sr["max_value"]),
                "cache_size": str(sr["cache_size"]),
                "cycle": bool(sr["cycle"]),
                "owner": str(sr["owner"]) if sr["owner"] is not None else None,
                "last_value": str(r[0]) if r else None,
                "is_called": bool(r[1]) if r else False,
            }

        chain = audit.verify_chain(conn)
        agent_counts = {
            "competitive_recs": int(conn.execute(text("SELECT count(*) FROM recs.recommendation WHERE agent='competitive'")).scalar_one()),
            "inventory_recs": int(conn.execute(text("SELECT count(*) FROM inventory.recommendation")).scalar_one()),
            "commodity_recs": int(conn.execute(text("SELECT count(*) FROM commodity.recommendation")).scalar_one()),
            "commercial_recs": int(conn.execute(text("SELECT count(*) FROM commercial.recommendation")).scalar_one()),
            "promotion_recs": int(conn.execute(text("SELECT count(*) FROM promotion.recommendation")).scalar_one()),
        }
        fin = {
            "agent_recommendation_counts": agent_counts,
            "promo_rec_by_status": {r[0]: int(r[1]) for r in conn.execute(text("SELECT status, count(*) FROM promotion.recommendation GROUP BY status ORDER BY status")).all()},
            "promo_approved_budget_gbp": str(conn.execute(text("SELECT COALESCE(SUM(b.reserved_amount),0) FROM promotion.budget_reservation b JOIN promotion.recommendation r ON r.recommendation_id=b.recommendation_id WHERE r.status='APPROVED'")).scalar_one()),
            "promo_reserved_budget_gbp": str(conn.execute(text("SELECT COALESCE(SUM(reserved_amount),0) FROM promotion.budget_reservation WHERE status='RESERVED'")).scalar_one()),
            "promo_portfolio_count": int(conn.execute(text("SELECT count(*) FROM promotion.portfolio_plan")).scalar_one()),
            "promo_total_funding_applied_gbp": str(conn.execute(text("SELECT COALESCE(SUM(funding_applied),0) FROM promotion.recommendation")).scalar_one()),
            "events_outbox_count": int(conn.execute(text("SELECT count(*) FROM events.outbox")).scalar_one()),
            "events_receipt_count": int(conn.execute(text("SELECT count(*) FROM events.consumer_receipt")).scalar_one()),
            "audit_log_count": int(chain["rows"]),
            "audit_chain_valid": bool(chain["valid"]),
        }

    eng.dispose()
    snapshot = {
        "postgresql_version": pg_ver, "encoding": encoding, "timezone": tz,
        "database_size_bytes": db_size, "migrations": migrations,
        "table_count": len(tables),
        "populated_table_count": sum(1 for c in table_counts.values() if c > 0),
        "table_counts": table_counts, "table_hashes": table_hashes,
        "columns_def_sha256": _hash_str(json.dumps(columns_def, sort_keys=True)),
        "constraints_def": constraints_def, "indexes_def": indexes_def,
        "triggers_def": triggers_def, "functions_def": functions_def,
        "views_def": views_def, "matviews_def": matviews_def,
        "grants_def_sha256": _hash_str(json.dumps(grants_def, sort_keys=True)),
        "sequences": seqs, "financial_aggregates": fin,
    }
    return snapshot, {"total_tables": len(tables), "populated_count": snapshot["populated_table_count"], "tables": pop_report}


def _compare_snapshots(src: dict, dst: dict) -> dict:
    per_table, mismatches = [], []
    for t in sorted(set(src["table_counts"]) | set(dst["table_counts"])):
        ok = t in src["table_counts"] and t in dst["table_counts"] and src["table_counts"][t] == dst["table_counts"][t] and src["table_hashes"][t] == dst["table_hashes"][t]
        per_table.append({"table": t, "src_count": src["table_counts"].get(t), "dst_count": dst["table_counts"].get(t), "hash_match": ok, "status": "PASS" if ok else "FAIL"})
        if not ok:
            mismatches.append(t)
    def_parity = {
        "migrations_match": src["migrations"] == dst["migrations"],
        "columns_def_match": src["columns_def_sha256"] == dst["columns_def_sha256"],
        "constraints_def_match": src["constraints_def"] == dst["constraints_def"],
        "indexes_def_match": src["indexes_def"] == dst["indexes_def"],
        "triggers_def_match": src["triggers_def"] == dst["triggers_def"],
        "functions_def_match": src["functions_def"] == dst["functions_def"],
        "views_def_match": src["views_def"] == dst["views_def"],
        "matviews_def_match": src["matviews_def"] == dst["matviews_def"],
        "grants_def_match": src["grants_def_sha256"] == dst["grants_def_sha256"],
        "sequences_match": src["sequences"] == dst["sequences"],
        "financial_aggregates_match": src["financial_aggregates"] == dst["financial_aggregates"],
    }
    all_ok = (len(mismatches) == 0) and all(def_parity.values())
    return {"all_passed": all_ok, "table_mismatches": mismatches, "definition_parity": def_parity, "per_table": per_table}


def _functional_acceptance(restore_url: str, fx: dict, label: str) -> dict:
    """Execute full F01-F30 functional acceptance matrix independently on a restored database."""
    from fastapi.testclient import TestClient
    import numpy as np

    from api.main import create_app
    from contracts.commodity import EvidenceOrigin as CmdtOrigin, FxQuote, MarketQuote, ProductExposure
    from contracts.forecasting import CalibrationScope, ForecastStatus, ForecastStep, ForecastTargetType, QuantileEstimate, SeriesForecastResult
    from contracts.inventory import EvidenceOrigin as InvOrigin, MovementType, StockMovement
    from engines.commodity_cost import compute_product_cost_impact
    from engines.commodity_market import normalize_quote, validate_quote
    from engines.forecasting.baselines import forecast_seasonal_naive
    from engines.inventory import build_snapshot, deterministic_uuid
    from infra import commodity_store, forecast_store, inventory_store
    from infra.events.consumer import run_worker_once
    from infra.events.reference_consumers import INVENTORY_PROJECTION_CONSUMER, REFERENCE_HANDLERS

    eng = get_engine(restore_url)
    app = create_app(restore_url, auth_mode="demo")
    client = TestClient(app)
    hdr_dir = {"X-UC4-Demo-Principal": "demo.category.director"}
    hdr_viewer = {"X-UC4-Demo-Principal": "demo.viewer"}
    hdr_oils = {"X-UC4-Demo-Principal": "demo.oils.manager"}

    checks: dict[str, bool] = {}
    details: dict[str, dict] = {}

    def rec_check(fid: str, name: str, passed: bool, *, inputs=None, expected=None, actual=None, generated_ids=None, before_after=None) -> None:
        checks[name] = bool(passed)
        details[fid] = {
            "check_id": fid,
            "name": name,
            "status": "PASS" if passed else "FAIL",
            "inputs": inputs,
            "expected": expected,
            "actual": actual,
            "generated_ids": generated_ids,
            "before_after": before_after,
        }

    # --- F01-F11: Retained prior recovery functional checks ---
    with eng.connect() as conn:
        c_cnt = int(conn.execute(text("SELECT count(*) FROM recs.recommendation WHERE agent='competitive'")).scalar_one())
        rec_check("F01", "competitive_rec_readable", c_cnt > 0, expected=">0", actual=c_cnt)
        inv_id_r = conn.execute(text("SELECT recommendation_id FROM inventory.recommendation WHERE recommendation_id=:id"), {"id": UUID(fx["inv_rec_id"])}).scalar_one()
        rec_check("F02", "inventory_rec_readable", inv_id_r is not None, expected=fx["inv_rec_id"], actual=str(inv_id_r))
        cmdt_id_r = conn.execute(text("SELECT recommendation_id FROM commodity.recommendation WHERE recommendation_id=:id"), {"id": UUID(fx["cmdt_rec_id"])}).scalar_one()
        rec_check("F03", "commodity_rec_readable", cmdt_id_r is not None, expected=fx["cmdt_rec_id"], actual=str(cmdt_id_r))
        comm_id_r = conn.execute(text("SELECT recommendation_id FROM commercial.recommendation WHERE recommendation_id=:id"), {"id": UUID(fx["comm_rec_id"])}).scalar_one()
        rec_check("F04", "commercial_rec_readable", comm_id_r is not None, expected=fx["comm_rec_id"], actual=str(comm_id_r))
        p_st = conn.execute(text("SELECT status FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": UUID(fx["rid_approved"])}).scalar_one()
        rec_check("F05", "promo_approved_readable", p_st == "APPROVED", expected="APPROVED", actual=p_st)
        ch_b = audit.verify_chain(conn)
        rec_check("F06", "audit_chain_valid_before", bool(ch_b["valid"]), expected=True, actual=ch_b)

    with eng.begin() as conn:
        rep = lookup_portfolio_replay(conn, world_version=fx["world_version"], scenario_id="baseline", category="snacks", idempotency_key=fx["portfolio_idempotency_key"], request_fingerprint=fx["portfolio_request_fingerprint"])
        rec_check("F07", "portfolio_replay_idempotent", rep is not None and rep["plan_id"] == fx["plan_id"] and rep["replayed"] is True, expected={"plan_id": fx["plan_id"], "replayed": True}, actual={"plan_id": rep["plan_id"] if rep else None, "replayed": rep["replayed"] if rep else None})

    try:
        with eng.begin() as conn:
            record_decision(conn, recommendation_id=UUID(fx["rid_approved"]), decision="APPROVED", decided_by="dir2", decided_role="category_director", reason="dup", shown_checksum=fx["chk_approved"], acknowledged_estimate=True, acknowledged_risks=True)
        rec_check("F08", "double_approve_blocked", False, expected="ALREADY_DECIDED_OR_SUPERSEDED", actual="NO_ERROR")
    except PromotionConflictError as exc:
        rec_check("F08", "double_approve_blocked", exc.code == "ALREADY_DECIDED_OR_SUPERSEDED", expected="ALREADY_DECIDED_OR_SUPERSEDED", actual=exc.code)

    with eng.begin() as conn:
        dec = record_decision(conn, recommendation_id=UUID(fx["rid_pending"]), decision="APPROVED", decided_by=f"r3b2v.{label}", decided_role="category_director", reason="post-restore approval", shown_checksum=fx["chk_pending"], acknowledged_estimate=True, acknowledged_risks=True)
        rec_check("F09", "pending_rec_reviewable", dec["status"] == "APPROVED", expected="APPROVED", actual=dec["status"], generated_ids={"decision_id": dec["decision_id"]})

    try:
        with eng.begin() as conn:
            conn.execute(text("TRUNCATE audit.log"))
        rec_check("F10", "truncate_audit_p0001", False, expected="P0001", actual="NO_ERROR")
    except DBAPIError as exc:
        ok10 = isinstance(exc.orig, pg_errors.RaiseException) and getattr(exc.orig, "sqlstate", None) == "P0001" and "append-only" in str(exc.orig).lower()
        rec_check("F10", "truncate_audit_p0001", ok10, expected="RaiseException/P0001/append-only", actual=f"{type(exc.orig).__name__}/{getattr(exc.orig, 'sqlstate', None)}")

    with eng.connect() as conn:
        ch_a = audit.verify_chain(conn)
        rec_check("F11", "audit_chain_valid_after", bool(ch_a["valid"]), expected=True, actual=ch_a)

    # --- F12-F16: Database-backed FastAPI detail & evidence retrieval ---
    r12 = client.get(f"/api/recommendations/{fx['comp_approved_id']}", headers=hdr_dir)
    b12 = r12.json() if r12.status_code == 200 else {}
    rec_check("F12", "api_competitive_detail", r12.status_code == 200 and str(b12.get("id")) == fx["comp_approved_id"] and b12.get("status") == "APPROVED", inputs={"rec_id": fx["comp_approved_id"]}, expected={"http": 200, "status": "APPROVED"}, actual={"http": r12.status_code, "id": b12.get("id"), "status": b12.get("status")})

    r13 = client.get(f"/api/inventory/recommendations/{fx['inv_rec_id']}", headers=hdr_dir)
    r13s = client.get("/api/inventory/summary", headers=hdr_dir)
    b13 = r13.json() if r13.status_code == 200 else {}
    rec_check("F13", "api_inventory_detail_and_summary", r13.status_code == 200 and r13s.status_code == 200 and str(b13.get("recommendation_id")) == fx["inv_rec_id"], inputs={"rec_id": fx["inv_rec_id"]}, expected={"http": 200, "recommendation_id": fx["inv_rec_id"]}, actual={"http_detail": r13.status_code, "http_summary": r13s.status_code, "sku": b13.get("sku")})

    r14 = client.get(f"/api/commodity/recommendations/{fx['cmdt_rec_id']}", headers=hdr_dir)
    r14e = client.get(f"/api/commodity/recommendations/{fx['cmdt_rec_id']}/evidence", headers=hdr_dir)
    b14 = r14.json() if r14.status_code == 200 else {}
    b14e = r14e.json() if r14e.status_code == 200 else {}
    rec_check("F14", "api_commodity_detail_and_evidence", r14.status_code == 200 and r14e.status_code == 200 and str(b14.get("recommendation_id")) == fx["cmdt_rec_id"] and bool(b14e.get("evidence_fingerprint")), inputs={"rec_id": fx["cmdt_rec_id"]}, expected={"http": 200, "has_fingerprint": True}, actual={"http_detail": r14.status_code, "http_ev": r14e.status_code, "commodity_id": b14.get("commodity_id")})

    r15 = client.get(f"/api/commercial/recommendations/{fx['comm_rec_id']}", headers=hdr_dir)
    r15a = client.get(f"/api/commercial/recommendations/{fx['comm_rec_id']}/alternatives", headers=hdr_dir)
    b15 = r15.json() if r15.status_code == 200 else {}
    b15a = r15a.json() if r15a.status_code == 200 else {}
    rec_check("F15", "api_commercial_detail_and_alternatives", r15.status_code == 200 and r15a.status_code == 200 and str(b15.get("recommendation_id")) == fx["comm_rec_id"] and len(b15a.get("alternatives") or []) >= 2, inputs={"rec_id": fx["comm_rec_id"]}, expected={"http": 200, "alternatives_ge_2": True}, actual={"http_detail": r15.status_code, "http_alts": r15a.status_code, "alt_count": len(b15a.get("alternatives") or [])})

    r16 = client.get(f"/api/promotion/recommendations/{fx['rid_approved']}", headers=hdr_dir)
    r16p = client.get(f"/api/promotion/portfolios/{fx['plan_id']}", headers=hdr_dir)
    b16 = r16.json() if r16.status_code == 200 else {}
    b16p = r16p.json() if r16p.status_code == 200 else {}
    rec_check("F16", "api_promotion_detail_and_portfolio", r16.status_code == 200 and r16p.status_code == 200 and str(b16.get("recommendation_id")) == fx["rid_approved"] and str(b16p.get("plan_id")) == fx["plan_id"], inputs={"rec_id": fx["rid_approved"], "plan_id": fx["plan_id"]}, expected={"http": 200, "lines_ge_1": True}, actual={"http_rec": r16.status_code, "http_port": r16p.status_code, "line_count": len(b16p.get("lines") or [])})

    # --- F17: Duplicate worker delivery against restored receipt (claimed, processed, zero duplicate effect) ---
    with eng.begin() as conn:
        rcpt_row = conn.execute(text("""
            SELECT cr.event_id, cr.consumer_id, d.delivery_id, d.attempt_count
            FROM events.consumer_receipt cr
            JOIN events.delivery d ON d.event_id = cr.event_id AND d.consumer_id = cr.consumer_id
            WHERE cr.consumer_id = :c
            LIMIT 1
        """), {"c": INVENTORY_PROJECTION_CONSUMER}).mappings().first()
        proj_before = int(conn.execute(text("SELECT count(*) FROM events.inventory_evidence_projection")).scalar_one())
        rcpt_before = int(conn.execute(text("SELECT count(*) FROM events.consumer_receipt")).scalar_one())
        att_before = int(rcpt_row["attempt_count"]) if rcpt_row else 0
        if rcpt_row:
            conn.execute(text("UPDATE events.delivery SET status='PENDING', completed_at=NULL, next_attempt_at=clock_timestamp() WHERE delivery_id=:d"), {"d": rcpt_row["delivery_id"]})
    w17 = run_worker_once(eng, worker_id=f"f17-{label}", handlers=REFERENCE_HANDLERS) if rcpt_row else {}
    with eng.connect() as conn:
        proj_after = int(conn.execute(text("SELECT count(*) FROM events.inventory_evidence_projection")).scalar_one())
        rcpt_after = int(conn.execute(text("SELECT count(*) FROM events.consumer_receipt")).scalar_one())
        deliv_after = conn.execute(text("SELECT status, attempt_count FROM events.delivery WHERE delivery_id=:d"), {"d": rcpt_row["delivery_id"]}).mappings().first() if rcpt_row else None
    ok17 = (
        rcpt_row is not None
        and w17.get("claimed", 0) >= 1
        and w17.get("succeeded", 0) >= 1
        and deliv_after is not None
        and deliv_after["status"] == "SUCCEEDED"
        and int(deliv_after["attempt_count"]) > att_before
        and proj_before == proj_after
        and rcpt_before == rcpt_after
    )
    rec_check("F17", "duplicate_worker_delivery_no_dup_effect", ok17, generated_ids={"delivery_id": str(rcpt_row["delivery_id"]) if rcpt_row else None, "event_id": str(rcpt_row["event_id"]) if rcpt_row else None}, before_after={"proj": [proj_before, proj_after], "rcpt": [rcpt_before, rcpt_after], "attempt_count": [att_before, int(deliv_after["attempt_count"]) if deliv_after else None]}, actual={"worker": w17, "delivery_status": deliv_after["status"] if deliv_after else None})

    # --- F18: Publish genuinely new event and process with real registered worker ---
    now_new = FX.BUSINESS_NOW + timedelta(days=1)
    wv_f = f"r3b-{label}-new"
    sku_f18 = f"F18-SKU-{label.upper()}"
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO core.store (store_id,name,region,format,source,world_version) VALUES (:s,'F18 Store','SOUTH','SUPERMARKET','f18',:w) ON CONFLICT DO NOTHING"), {"s": f"S-F18-{label}", "w": wv_f})
        conn.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES (:sku,:sku,'snacks','NATIONAL',1,'kg',6.0000,'GBP',false,'f18',:w) ON CONFLICT DO NOTHING"), {"sku": sku_f18, "w": wv_f})
        conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-30',10.00,'f18',:w) ON CONFLICT DO NOTHING"), {"sku": sku_f18, "w": wv_f})
        conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-30',500,'f18',:w) ON CONFLICT DO NOTHING"), {"sku": sku_f18, "s": f"S-F18-{label}", "w": wv_f})
        register_promotion_subscriptions(conn)
        ev18_res = publish_event(conn, EventEnvelope(
            event_id=uuid4(), event_type="promotion.campaign_plan.requested.v1", schema_version="1.0.0",
            producer="r3b2v3b_restore_test", aggregate_type="promotion_campaign", aggregate_id=f"f18-{label}",
            aggregate_version=1, occurred_at=now_new, available_at=now_new, correlation_id=uuid4(),
            idempotency_key=f"f18-ev-{label}", world_version=wv_f, scenario_id="baseline",
            scope_key=f"sku={sku_f18}",
            payload=PromotionCampaignPlanRequestedPayload(
                campaign_ref=f"CAMP-F18-{label}", sku=sku_f18, category="snacks", store_scope=f"S-F18-{label}",
                business_date="2026-11-30", window_start="2026-12-01", window_end="2026-12-08",
                regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0000"),
                baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=500,
                incremental_fixed_cost=Decimal("20.00"),
            ),
        ))
    w18 = run_worker_once(eng, worker_id=f"f18-{label}", handlers={PROMOTION_CONSUMER_ID: handle_promotion_event})
    with eng.connect() as conn:
        f18_recs = int(conn.execute(text("SELECT count(*) FROM promotion.recommendation WHERE world_version=:w AND sku=:s"), {"w": wv_f, "s": sku_f18}).scalar_one())
        f18_rcpt = int(conn.execute(text("SELECT count(*) FROM events.consumer_receipt WHERE event_id=:e AND consumer_id=:c"), {"e": ev18_res.event_id, "c": PROMOTION_CONSUMER_ID}).scalar_one())
    rec_check("F18", "new_event_processed_by_real_worker", w18.get("succeeded") == 1 and f18_recs == 1 and f18_rcpt == 1, generated_ids={"event_id": str(ev18_res.event_id)}, actual={"worker": w18, "recs": f18_recs, "receipts": f18_rcpt})

    # --- F19: New inventory ledger movement with verified ATP change ---
    donor_id = fx["donor_id"]
    mv19_id = deterministic_uuid("f19-mv", label, fx["world_version"])
    with eng.begin() as conn:
        inventory_store.append_movements(conn, [StockMovement(
            movement_id=mv19_id, idempotency_key=f"f19-mv-{label}", sku=FX.SKU_APP, location_id=donor_id,
            business_date=FX.AS_OF_DATE + timedelta(days=1), event_time=now_new, available_at=now_new,
            movement_type=MovementType.SUPPLIER_RECEIPT, quantity=25, source_ref=f"po:f19-{label}",
            evidence_origin=InvOrigin.SCENARIO_FIXTURE, source_system=f"f19_{label}",
            world_version=fx["world_version"], scenario_id=FX.SCENARIO_ID,
        )])
    ev19 = inventory_store.load_inventory_evidence(eng, scenario_id=FX.SCENARIO_ID, sku=FX.SKU_APP, location_id=donor_id, world_version=fx["world_version"])
    snap19 = build_snapshot(
        sku=FX.SKU_APP, location_id=donor_id, scenario_id=FX.SCENARIO_ID,
        business_cutoff=now_new, knowledge_cutoff=now_new,
        movements=ev19["movements"], reservations=ev19["reservations"], shipments=ev19["shipments"],
        eta_revisions=ev19["eta_revisions"], receipt_links=ev19["receipt_links"],
        safety_stock=FX.INV_SAFETY_STOCK, world_version=fx["world_version"], source_system=f"f19_{label}",
    )
    with eng.begin() as conn:
        inventory_store.persist_snapshot(conn, snap19)
    rec_check("F19", "new_inventory_movement_atp_delta", snap19.physical_stock == FX.INV_EXPECTED_PHYSICAL + 25 and snap19.usable_atp == FX.INV_EXPECTED_USABLE_ATP + 25, generated_ids={"movement_id": str(mv19_id), "snapshot_id": str(snap19.snapshot_id)}, before_after={"physical": [FX.INV_EXPECTED_PHYSICAL, snap19.physical_stock], "usable_atp": [FX.INV_EXPECTED_USABLE_ATP, snap19.usable_atp]})

    # --- F20: New forecasting run with actual calculated outputs ---
    hist20 = np.asarray(FX.FC_HISTORY_28D, dtype=np.float64)
    raw20 = forecast_seasonal_naive(hist20, horizon=7, season_length=7)
    fc20_origin = FX.AS_OF_DATE + timedelta(days=1)
    fc20_rid = uuid4()
    steps20 = tuple(
        ForecastStep(
            horizon_step=i, target_date=fc20_origin + timedelta(days=i),
            point_forecast=Decimal(str(round(float(v), 4))), raw_point_forecast=Decimal(str(round(float(raw20.raw_forecasts[i - 1]), 4))),
            clipped=raw20.clipped,
            quantiles=QuantileEstimate(
                p10=max(Decimal("0"), Decimal(str(round(float(v) - 2.0, 4)))), p25=max(Decimal("0"), Decimal(str(round(float(v) - 1.0, 4)))),
                p50=Decimal(str(round(float(v), 4))), p75=Decimal(str(round(float(v) + 1.0, 4))),
                p90=Decimal(str(round(float(v) + 2.0, 4))), p95=Decimal(str(round(float(v) + 3.0, 4))),
                calibration_scope=CalibrationScope.SERIES, calibration_samples=16,
            ),
            status=ForecastStatus.ESTIMATE,
        )
        for i, v in enumerate(raw20.forecasts, start=1)
    )
    with eng.begin() as conn:
        forecast_store.persist_forecast_run(
            conn, run_id=fc20_rid, idempotency_key=f"f20-fc-{label}",
            results=[SeriesForecastResult(
                model_id=raw20.model_id, model_version=raw20.model_version, world_version=fx["world_version"],
                scenario_id=FX.SCENARIO_ID, sku=FX.SKU_APP, store_id=fx["store_id"], origin_date=fc20_origin,
                target_type=ForecastTargetType.OBSERVED_SALES, steps=steps20, status=ForecastStatus.ESTIMATE, diagnostics=raw20.diagnostics,
            )],
            feature_fingerprint=_hash_str(f"f20-feat-{label}"), evidence_fingerprint=_hash_str(f"f20-ev-{label}"),
            knowledge_cutoff=now_new,
        )
        fc20_pts = int(conn.execute(text("SELECT count(*) FROM forecasting.daily_forecast WHERE run_id=:r"), {"r": fc20_rid}).scalar_one())
    rec_check("F20", "new_forecast_run_calculated", fc20_pts == 7, generated_ids={"run_id": str(fc20_rid)}, expected=7, actual=fc20_pts)

    # --- F21: New commodity quote processing & cost calculation ---
    fx21 = FxQuote(
        fx_quote_id=UUID(fx["fx_quote_id"]), base_currency="USD", quote_currency="GBP",
        rate=FX.CMDT_USD_TO_GBP_FX, effective_date=FX.AS_OF_DATE - timedelta(days=7),
        available_at=FX.BUSINESS_NOW - timedelta(days=7, hours=2), source_id="r3b2va1_fx",
        evidence_origin=CmdtOrigin.SYNTHETIC_FEED,
    )
    q21_raw = validate_quote(MarketQuote(
        quote_id=deterministic_uuid("f21-q", label), source_obs_id=f"OBS-F21-{label}",
        commodity_id=FX.CMDT_USD_ID, price=Decimal("300.00"), currency="USD", unit="tonne",
        effective_at=now_new, published_at=now_new + timedelta(minutes=1), ingested_at=now_new + timedelta(minutes=2),
        source_id=f"f21_{label}", evidence_origin=CmdtOrigin.SYNTHETIC_FEED,
    ), as_of_date=fc20_origin)
    q21_norm = normalize_quote(q21_raw, canonical_unit="tonne", fx_quotes=[fx21], knowledge_cutoff=now_new + timedelta(minutes=5))
    exp21 = ProductExposure(
        exposure_id=FX.CMDT_EXPOSURE_ID, sku=FX.SKU_APP, commodity_id=FX.CMDT_USD_ID,
        material_qty_per_unit=FX.CMDT_USD_EXPOSURE_TONNES, measurement_unit="tonne",
        supplier_pass_through=FX.CMDT_USD_PASS_THROUGH, contract_ref=FX.CMDT_CONTRACT_REF,
        valid_from=date(2026, 1, 1), evidence_origin=CmdtOrigin.ASSUMPTION,
    )
    ce21 = compute_product_cost_impact(
        exposure=exp21, previous_unit_cost=FX.CMDT_PREV_UNIT_COST,
        old_commodity_price_gbp=FX.CMDT_USD_NORMALIZED_GBP,
        new_commodity_price_gbp=q21_norm.normalized_price_gbp,
        as_of_date=fc20_origin, inventory_coverage_days=10,
    )
    with eng.begin() as conn:
        commodity_store.persist_market_quote(conn, q21_raw, q21_norm, world_version=fx["world_version"], scenario_id=FX.SCENARIO_ID)
        ce21_id = commodity_store.persist_cost_estimate(
            conn, ce21, world_version=fx["world_version"], scenario_id=FX.SCENARIO_ID,
            as_of_date=fc20_origin, evidence_fingerprint=_hash_str(f"f21-ce-{label}"),
        )
    rec_check("F21", "new_commodity_quote_and_cost_calc", q21_norm.normalized_price_gbp == Decimal("235.5000") and ce21.projected_unit_cost > FX.CMDT_PREV_UNIT_COST, generated_ids={"quote_id": str(q21_raw.quote_id), "cost_estimate_id": str(ce21_id)}, expected={"normalized_gbp": "235.5000"}, actual={"normalized_gbp": str(q21_norm.normalized_price_gbp), "projected_unit_cost": str(ce21.projected_unit_cost)})

    # --- F22: New commercial decision using restored upstream evidence (+ fresh eligible forecast window from F20) ---
    from agents.commercial.data import resolve_eligible_forecast_window

    with eng.connect() as conn:
        f22_fc_id, _, _, _ = resolve_eligible_forecast_window(
            conn,
            world_version=fx["world_version"],
            scenario_id=FX.SCENARIO_ID,
            sku=FX.SKU_APP,
            origin_date=fc20_origin,
            location_scope="NATIONAL",
        )
        promo_src_r = conn.execute(text("SELECT action, status, currency, recommended_promo_price, fulfilled_units, funding_applied, delta_vs_baseline, incremental_fixed_cost, requires_escalation, content_checksum, evidence_fingerprint FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": UUID(fx["rid_approved"])}).mappings().one()
    p_src22 = {
        "action": promo_src_r["action"], "source_status": promo_src_r["status"], "currency": promo_src_r["currency"],
        "promo_price": str(promo_src_r["recommended_promo_price"]), "expected_demand_units": FX.PROMO_DEMAND_UNITS,
        "available_stock_units": FX.PROMO_AVAILABLE_STOCK, "fulfilled_units": int(promo_src_r["fulfilled_units"]),
        "funding_applied": str(promo_src_r["funding_applied"]), "delta_vs_baseline": str(promo_src_r["delta_vs_baseline"]),
        "funding_per_unit": str(FX.PROMO_FUNDING_PER_UNIT), "funding_cap": str(FX.PROMO_FUNDING_CAP),
        "funding_verified": True, "funding_currency": "GBP",
        "incremental_fixed_cost": str(promo_src_r["incremental_fixed_cost"]), "requires_escalation": bool(promo_src_r["requires_escalation"]),
        "content_checksum": promo_src_r["content_checksum"], "evidence_fingerprint": promo_src_r["evidence_fingerprint"],
    }
    comm22_state = run_commercial_agent(
        sku=FX.SKU_APP, category=FX.CATEGORY, world_version=fx["world_version"], origin_date=fc20_origin,
        current_price=FX.COMM_CURRENT_PRICE, match_price=FX.COMM_MATCH_PRICE,
        unit_cost=FX.COMM_UNIT_COST, projected_unit_cost=FX.COMM_UNIT_COST,
        hold_demand=FX.COMM_HOLD_DEMAND, match_demand=FX.COMM_MATCH_DEMAND, available_inventory=FX.COMM_AVAILABLE_STOCK,
        scenario_id=FX.SCENARIO_ID, inventory_ref_id=UUID(fx["inv_rec_id"]),
        commodity_ref_id=UUID(fx["cmdt_cost_estimate_id"]), forecast_run_id=f22_fc_id,
        promotion_ref_id=UUID(fx["rid_approved"]), promotion_source=p_src22,
    )
    comm22_rec = comm22_state["recommendation"]
    with eng.begin() as conn:
        commercial_decision_store.persist_agent_run(conn, run_id=comm22_state["run_id"], agent_version=COMM_VER, world_version=fx["world_version"], origin_date=fc20_origin, policy_version=comm22_rec.policy_version, status="SUCCEEDED", scenario_id=FX.SCENARIO_ID, recommendation_count=1)
        commercial_decision_store.persist_recommendation(conn, comm22_rec, idempotency_key=f"f22-comm-{label}")
        comm22_chk = conn.execute(text("SELECT content_checksum FROM commercial.recommendation WHERE recommendation_id=:id"), {"id": comm22_rec.recommendation_id}).scalar_one()
    comm22_dec = commercial_decision_store.decide_recommendation(
        eng, recommendation_id=comm22_rec.recommendation_id, actor_id=f"f22.{label}", actor_role="category_director",
        outcome="APPROVED", reason="F22 post-restore commercial decision", shown_checksum=comm22_chk,
    )
    rec_check("F22", "new_commercial_decision_with_restored_refs", comm22_dec["outcome"] == "APPROVED", generated_ids={"recommendation_id": str(comm22_rec.recommendation_id), "approval_id": comm22_dec["approval_id"]}, actual=comm22_dec["outcome"])

    # --- F23: New promotion planning, reservation & approval ---
    _, pol_digest = load_promotion_policy()
    sku_f23 = f"F23-SKU-{label.upper()}"
    cyc_f23 = f"CYC-F23-{label.upper()}"
    ik_f23 = f"f23-port-{label}"
    specs_f23 = [{"candidate_id": f"F23-C1-{label}", "sku": sku_f23, "store_scope": fx["store_id"], "window_start": "2027-01-05", "window_end": "2027-01-12", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "conservative_demand_units": 140, "upside_demand_units": 160, "incremental_fixed_cost": "20.00"}]
    fp_f23 = compute_caller_intent_fingerprint(mode="candidates_json", world_version=fx["world_version"], scenario_id=FX.SCENARIO_ID, category=FX.CATEGORY, cycle_id=cyc_f23, business_date=FX.AS_OF_DATE, explicit_knowledge_cutoff=None, budget_limit=None, raw_specs=specs_f23, policy_digest=pol_digest)
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES (:sku,:sku,'snacks','NATIONAL',1,'kg',6.0000,'GBP',false,'f23',:w) ON CONFLICT DO NOTHING"), {"sku": sku_f23, "w": fx["world_version"]})
        conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',10.00,'f23',:w) ON CONFLICT DO NOTHING"), {"sku": sku_f23, "w": fx["world_version"]})
        conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',500,'f23',:w) ON CONFLICT DO NOTHING"), {"sku": sku_f23, "s": fx["store_id"], "w": fx["world_version"]})
        create_planning_cycle(conn, cycle_id=cyc_f23, world_version=fx["world_version"], scenario_id=FX.SCENARIO_ID, category=FX.CATEGORY, cycle_start=date(2027, 1, 1), cycle_end=date(2027, 1, 31), budget_limit=Decimal("500.00"))
        s23, c23_d, u23_d = {}, {}, {}
        c23 = _build_candidates_from_db(conn, world_version=fx["world_version"], scenario_id=FX.SCENARIO_ID, category=FX.CATEGORY, business_date=FX.AS_OF_DATE, knowledge_cutoff=FX.BUSINESS_NOW, specs=specs_f23, source_inputs_out=s23, conservative_demand_out=c23_d, upside_demand_out=u23_d)
        p23 = plan_and_persist_portfolio(conn, world_version=fx["world_version"], scenario_id=FX.SCENARIO_ID, category=FX.CATEGORY, business_date=FX.AS_OF_DATE, knowledge_cutoff=FX.BUSINESS_NOW, caller_intent_fingerprint=fp_f23, candidates=c23, cycle_id=cyc_f23, idempotency_key=ik_f23, source_inputs_by_candidate_id=s23, conservative_demand_by_candidate_id=c23_d, upside_demand_by_candidate_id=u23_d)
        rid23 = UUID(p23["recommendation_ids"][f"F23-C1-{label}"])
        chk23 = conn.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid23}).scalar_one()
        dec23 = record_decision(conn, recommendation_id=rid23, decision="APPROVED", decided_by=f"f23.{label}", decided_role="category_director", reason="F23 post-restore promo approval", shown_checksum=chk23, acknowledged_estimate=True, acknowledged_risks=True)
        res23_cnt = int(conn.execute(text("SELECT count(*) FROM promotion.budget_reservation WHERE recommendation_id=:id AND status='RESERVED'"), {"id": rid23}).scalar_one())
    rec_check("F23", "new_promotion_plan_reserve_approve", dec23["status"] == "APPROVED" and res23_cnt == 1, generated_ids={"plan_id": p23["plan_id"], "rec_id": str(rid23)}, actual={"status": dec23["status"], "reservations": res23_cnt})

    # --- F24: Duplicate approval rejection across ALL 5 agent domains ---
    dup_ok: dict[str, bool] = {}
    try:
        comp_det = comp_repo.get_recommendation(eng, UUID(fx["comp_approved_id"]))
        comp_repo.decide(eng, UUID(fx["comp_approved_id"]), "APPROVED", "dup", "dup", comp_det["shown_checksum"], acknowledge_unvalidated_assumptions=True)
        dup_ok["competitive"] = False
    except comp_repo.Conflict:
        dup_ok["competitive"] = True
    try:
        with eng.connect() as conn:
            ic = conn.execute(text("SELECT content_checksum FROM inventory.recommendation WHERE recommendation_id=:id"), {"id": UUID(fx["inv_rec_id"])}).scalar_one()
        inventory_recommendation_store.decide_recommendation(eng, recommendation_id=UUID(fx["inv_rec_id"]), actor_id="dup", actor_role="inventory_manager", outcome="APPROVED", reason="dup", shown_checksum=ic)
        dup_ok["inventory"] = False
    except inventory_recommendation_store.InventoryRecConflict:
        dup_ok["inventory"] = True
    try:
        with eng.connect() as conn:
            mc = conn.execute(text("SELECT content_checksum FROM commodity.recommendation WHERE recommendation_id=:id"), {"id": UUID(fx["cmdt_rec_id"])}).scalar_one()
        commodity_recommendation_store.decide_recommendation(eng, recommendation_id=UUID(fx["cmdt_rec_id"]), actor_id="dup", actor_role="commodity_manager", outcome="APPROVED", reason="dup", shown_checksum=mc)
        dup_ok["commodity"] = False
    except commodity_recommendation_store.CommodityRecConflict:
        dup_ok["commodity"] = True
    try:
        with eng.connect() as conn:
            cc = conn.execute(text("SELECT content_checksum FROM commercial.recommendation WHERE recommendation_id=:id"), {"id": UUID(fx["comm_rec_id"])}).scalar_one()
        commercial_decision_store.decide_recommendation(eng, recommendation_id=UUID(fx["comm_rec_id"]), actor_id="dup", actor_role="category_director", outcome="APPROVED", reason="dup", shown_checksum=cc)
        dup_ok["commercial"] = False
    except commercial_decision_store.CommercialRecConflict:
        dup_ok["commercial"] = True
    try:
        with eng.begin() as conn:
            record_decision(conn, recommendation_id=rid23, decision="APPROVED", decided_by="dup", decided_role="category_director", reason="dup", shown_checksum=chk23, acknowledged_estimate=True, acknowledged_risks=True)
        dup_ok["promotion"] = False
    except PromotionConflictError:
        dup_ok["promotion"] = True
    rec_check("F24", "duplicate_approval_blocked_all_5_domains", all(dup_ok.values()), expected={k: True for k in dup_ok}, actual=dup_ok)

    # --- F25: Unauthorized decision rejection via implemented auth contract ---
    body25 = {"decision": "APPROVED", "reason": "unauth check", "shown_checksum": fx["chk_approved"], "acknowledged_estimate": True, "acknowledged_risks": True}
    r25_v = client.post(f"/api/promotion/recommendations/{fx['rid_approved']}/approve", json=body25, headers=hdr_viewer)
    r25_c = client.post(f"/api/promotion/recommendations/{fx['rid_approved']}/approve", json=body25, headers=hdr_oils)
    rec_check("F25", "unauthorized_decision_rejected_403", r25_v.status_code == 403 and r25_c.status_code == 403, expected={"viewer": 403, "wrong_category": 403}, actual={"viewer": r25_v.status_code, "wrong_category": r25_c.status_code})

    # --- F26: New audit append with valid chain continuity ---
    with eng.begin() as conn:
        cnt_b = int(audit.verify_chain(conn)["rows"])
        audit.append(conn, f"f26.{label}", "r3b2v3b.restore.verify", f"restore:{label}", {"check": "F26"})
        ch26 = audit.verify_chain(conn)
    rec_check("F26", "new_audit_append_chain_valid", bool(ch26["valid"]) and int(ch26["rows"]) == cnt_b + 1, before_after={"rows": [cnt_b, int(ch26["rows"])]}, actual=ch26)

    # --- F27: New outbox, delivery & receipt integrity for F18/F23 ---
    with eng.connect() as conn:
        f27_out = int(conn.execute(text("SELECT count(*) FROM events.outbox WHERE idempotency_key=:ik OR aggregate_id=:aid"), {"ik": f"f18-ev-{label}", "aid": str(rid23)}).scalar_one())
        f27_rcp = int(conn.execute(text("SELECT count(*) FROM events.consumer_receipt WHERE event_id=:e"), {"e": ev18_res.event_id}).scalar_one())
    rec_check("F27", "new_outbox_delivery_receipt_integrity", f27_out >= 2 and f27_rcp == 1, actual={"outbox_new": f27_out, "f18_receipts": f27_rcp})

    # --- F28: Sequence-generated identifiers advance without collision ---
    with eng.begin() as conn:
        seq_info = conn.execute(text("""
            SELECT s.schemaname || '.' || s.sequencename AS fqname,
                   tn.nspname || '.' || t.relname AS tbl,
                   a.attname AS col
            FROM pg_sequences s
            LEFT JOIN pg_class sc ON sc.relname = s.sequencename
            LEFT JOIN pg_namespace sn ON sn.oid = sc.relnamespace AND sn.nspname = s.schemaname
            LEFT JOIN pg_depend d ON d.objid = sc.oid AND d.deptype IN ('a', 'i')
            LEFT JOIN pg_class t ON t.oid = d.refobjid
            LEFT JOIN pg_namespace tn ON tn.oid = t.relnamespace
            LEFT JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
            WHERE s.schemaname IN ('audit','core','facts','recs','decisions','inventory','forecasting','commodity','commercial','promotion','events')
            ORDER BY (s.schemaname = 'audit') DESC, 1
            LIMIT 1
        """)).mappings().first()
        if seq_info is not None:
            fq = str(seq_info["fqname"])
            pre_lv = int(conn.execute(text(f"SELECT last_value FROM {fq}")).scalar_one())
            max_existing = 0
            if seq_info["tbl"] and seq_info["col"]:
                max_existing = int(conn.execute(text(f"SELECT COALESCE(MAX({seq_info['col']}), 0) FROM {seq_info['tbl']}")).scalar_one())
            id_a = int(conn.execute(text(f"SELECT nextval('{fq}')")).scalar_one())
            id_b = int(conn.execute(text(f"SELECT nextval('{fq}')")).scalar_one())
            seq_ok = id_a > max_existing and id_b > id_a
            rec_check("F28", "sequence_identifiers_advance_without_collision", seq_ok, expected={"id_a_gt_max": True, "id_b_gt_id_a": True}, actual={"sequence": fq, "pre_last_value": pre_lv, "max_existing": max_existing, "id_a": id_a, "id_b": id_b})
        else:
            rec_check("F28", "sequence_identifiers_advance_without_collision", False, expected="at least one app sequence", actual=None)

    # --- F29: Repeated execution & idempotency verification ---
    with eng.begin() as conn:
        rep29 = lookup_portfolio_replay(conn, world_version=fx["world_version"], scenario_id=FX.SCENARIO_ID, category=FX.CATEGORY, idempotency_key=ik_f23, request_fingerprint=fp_f23)
        p29_cnt = int(conn.execute(text("SELECT count(*) FROM promotion.portfolio_plan WHERE idempotency_key=:ik"), {"ik": ik_f23}).scalar_one())
    rec_check("F29", "repeated_execution_idempotent", rep29 is not None and rep29["replayed"] is True and rep29["plan_id"] == p23["plan_id"] and p29_cnt == 1, actual={"replayed": rep29["replayed"] if rep29 else None, "plan_count": p29_cnt})

    # --- F30: Final restored database referential AND independent post-restore financial integrity ---
    from decimal import ROUND_HALF_UP as _RHU

    def _r2(v: Decimal) -> Decimal:
        return v.quantize(Decimal("0.01"), rounding=_RHU)

    with eng.connect() as conn:
        ch30 = audit.verify_chain(conn)
        orphan_res = int(conn.execute(text("SELECT count(*) FROM promotion.budget_reservation b LEFT JOIN promotion.recommendation r ON r.recommendation_id=b.recommendation_id WHERE r.recommendation_id IS NULL")).scalar_one())
        dup_rcpts = int(conn.execute(text("SELECT count(*) FROM (SELECT event_id, consumer_id FROM events.consumer_receipt GROUP BY 1,2 HAVING count(*)>1) t")).scalar_one())
        mv_bal = int(conn.execute(text("SELECT COALESCE(SUM(quantity),0) FROM inventory.stock_movement WHERE world_version=:w AND scenario_id='baseline' AND sku=:sku AND location_id=:loc"), {"w": fx["world_version"], "sku": FX.SKU_APP, "loc": donor_id}).scalar_one())

        # Independent recalculation of NEW F23 promotion (reg=10, promo=9, cost=6.0000, base=80, exp=150, cons=140, ups=160, stock=500, fixed=20.00, no funding)
        p23_row = conn.execute(text("""
            SELECT r.status, r.fulfilled_units, r.available_stock_units, r.unmet_demand_units,
                   r.funding_applied, r.net_contribution, r.delta_vs_baseline,
                   r.conservative_delta, r.upside_delta, r.incremental_fixed_cost,
                   b.status AS res_status, b.reserved_amount
            FROM promotion.recommendation r
            JOIN promotion.budget_reservation b ON b.recommendation_id = r.recommendation_id
            WHERE r.recommendation_id = :id
        """), {"id": rid23}).mappings().one()
        f23_exp_base = _r2((Decimal("10.00") - Decimal("6.0000")) * Decimal(80))       # 320.00
        f23_exp_net = _r2((Decimal("9.00") - Decimal("6.0000")) * Decimal(150) - Decimal("20.00"))  # 430.00
        f23_exp_delta = _r2(f23_exp_net - f23_exp_base)                                # 110.00
        f23_exp_cons = _r2((Decimal("9.00") - Decimal("6.0000")) * Decimal(140) - Decimal("20.00") - f23_exp_base)  # 80.00
        f23_exp_ups = _r2((Decimal("9.00") - Decimal("6.0000")) * Decimal(160) - Decimal("20.00") - f23_exp_base)   # 140.00
        f23_exp_res_amt = _r2((Decimal("10.00") - Decimal("9.00")) * Decimal(150) + Decimal("20.00"))  # 170.00
        f23_fin_ok = (
            p23_row["status"] == "APPROVED"
            and p23_row["res_status"] == "RESERVED"
            and int(p23_row["fulfilled_units"]) == 150
            and int(p23_row["unmet_demand_units"]) == 0
            and _r2(Decimal(str(p23_row["funding_applied"]))) == Decimal("0.00")
            and _r2(Decimal(str(p23_row["net_contribution"]))) == f23_exp_net
            and _r2(Decimal(str(p23_row["delta_vs_baseline"]))) == f23_exp_delta
            and _r2(Decimal(str(p23_row["conservative_delta"]))) == f23_exp_cons
            and _r2(Decimal(str(p23_row["upside_delta"]))) == f23_exp_ups
            and _r2(Decimal(str(p23_row["reserved_amount"]))) == f23_exp_res_amt
        )

        # Independent recalculation of NEW F22 commercial decision (hold=399.50, match=454.35, diff=54.85)
        c22_row = conn.execute(text("""
            SELECT status, selected_action, alternatives, gross_margin_impact_vs_hold
            FROM commercial.recommendation WHERE recommendation_id = :id
        """), {"id": comm22_rec.recommendation_id}).mappings().one()
        c22_alts = c22_row["alternatives"] if isinstance(c22_row["alternatives"], list) else json.loads(c22_row["alternatives"])
        c22_by = {a["action_type"]: a for a in c22_alts}
        c22_exp_hold = _r2((FX.COMM_CURRENT_PRICE - FX.COMM_UNIT_COST) * Decimal(FX.COMM_HOLD_DEMAND))
        c22_exp_match = _r2((FX.COMM_MATCH_PRICE - FX.COMM_UNIT_COST) * Decimal(FX.COMM_MATCH_DEMAND))
        c22_exp_diff = _r2(c22_exp_match - c22_exp_hold)
        c22_fin_ok = (
            c22_row["status"] == "APPROVED"
            and _r2(Decimal(str(c22_by["HOLD_CURRENT_PRICE"]["expected_product_contribution"]))) == c22_exp_hold
            and _r2(Decimal(str(c22_by["MATCH_COMPETITOR"]["expected_product_contribution"]))) == c22_exp_match
            and _r2(Decimal(str(c22_by["MATCH_COMPETITOR"]["incremental_contribution_vs_hold"]))) == c22_exp_diff
        )

        ok30 = bool(ch30["valid"]) and orphan_res == 0 and dup_rcpts == 0 and mv_bal == FX.INV_EXPECTED_PHYSICAL + 25 and f23_fin_ok and c22_fin_ok
    rec_check("F30", "final_referential_and_financial_integrity", ok30, actual={"audit_valid": ch30["valid"], "orphan_reservations": orphan_res, "duplicate_receipts": dup_rcpts, "ledger_balance": mv_bal, "f23_promo_recalc_ok": f23_fin_ok, "f23_expected": {"net": str(f23_exp_net), "delta": str(f23_exp_delta), "cons": str(f23_exp_cons), "ups": str(f23_exp_ups), "reserved": str(f23_exp_res_amt)}, "f22_commercial_recalc_ok": c22_fin_ok, "f22_expected": {"hold": str(c22_exp_hold), "match": str(c22_exp_match), "diff": str(c22_exp_diff)}})

    client.close()
    eng.dispose()
    return {
        "database_label": label,
        "all_passed": all(checks.values()),
        "passed_count": sum(checks.values()),
        "total_checks": len(checks),
        "checks": checks,
        "details": details,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--admin-url", required=True)
    ap.add_argument("--container-name", required=True)
    ap.add_argument("--output-dir", required=True)
    args = ap.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tag = uuid4().hex[:6]
    src_db, r1_db, r2_db = f"r3b2v_source_{tag}", f"r3b2v_restore_1_{tag}", f"r3b2v_restore_2_{tag}"
    src_url = _recreate_disposable_db(args.admin_url, src_db)
    r1_url = _recreate_disposable_db(args.admin_url, r1_db)
    r2_url = _recreate_disposable_db(args.admin_url, r2_db)
    log_lines: list[str] = []

    def log(msg: str) -> None:
        print(msg)
        log_lines.append(msg)

    applied = migrate(src_url, reset=False)
    fx = _populate_all_five_agents(src_url)
    log(f"SOURCE {src_db}: migrations={len(applied)}, agents_executed={fx['agents_executed']}, comp_recs={fx['competitive_rec_count']}")

    src_snap, pop_report = _capture_full_snapshot(src_url)
    pop_report["dlq_lifecycle"] = fx["dlq_lifecycle"]
    pop_report["workflow_note"] = (
        "61/64 tables populated via production services/engines/agents/workers or core master fixtures; "
        "3 promotion source tables (campaign, historical_performance, response_evidence) explicitly classified as RAW_SOURCE_FIXTURE."
    )
    if not src_snap["financial_aggregates"]["audit_chain_valid"]:
        raise RuntimeError("PRE_BACKUP_AUDIT_CHAIN_INVALID")
    for k, v in src_snap["financial_aggregates"]["agent_recommendation_counts"].items():
        if v <= 0:
            raise RuntimeError(f"PRE_BACKUP_AGENT_MISSING_RECS: {k}={v}")

    (out_dir / "source-snapshot.json").write_text(json.dumps(src_snap, indent=2), encoding="utf-8")
    (out_dir / "operational-population-report.json").write_text(json.dumps(pop_report, indent=2), encoding="utf-8")
    recon_src = run_reconciliation(src_url, label="source")
    (out_dir / "business-reconciliation-source.json").write_text(json.dumps(recon_src, indent=2), encoding="utf-8")
    log(f"RECON [source]: {recon_src['passed']}/{recon_src['total_assertions']} PASS | POP={src_snap['populated_table_count']}/{src_snap['table_count']}")
    if not recon_src["all_passed"]:
        failed = [a["case_id"] for a in recon_src["assertions"] if a["status"] == "FAIL"]
        log(f"FAILED ASSERTIONS [source]: {failed}")

    t0 = time.perf_counter()
    dump_path = f"/tmp/{src_db}.dump"
    subprocess.run(["docker", "exec", args.container_name, "pg_dump", "-U", "uc4", "-Fc", "-f", dump_path, src_db], check=True, capture_output=True, text=True)
    dump_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    dump_bytes = subprocess.check_output(["docker", "exec", args.container_name, "cat", dump_path])
    dump_sha = _sha256_bytes(dump_bytes)
    dump_ver = subprocess.check_output(["docker", "exec", args.container_name, "pg_dump", "--version"], text=True).strip()
    rest_ver = subprocess.check_output(["docker", "exec", args.container_name, "pg_restore", "--version"], text=True).strip()
    log(f"DUMP: {len(dump_bytes)} bytes in {dump_ms}ms (sha256={dump_sha[:16]}...)")

    parities, funcs, metrics = {}, {}, {}
    for idx, (dbname, rurl) in enumerate(((r1_db, r1_url), (r2_db, r2_url)), start=1):
        tr0 = time.perf_counter()
        subprocess.run(["docker", "exec", args.container_name, "pg_restore", "-U", "uc4", "--exit-on-error", "--no-owner", "-d", dbname, dump_path], check=True, capture_output=True, text=True)
        rest_ms = round((time.perf_counter() - tr0) * 1000.0, 2)
        rsnap, _ = _capture_full_snapshot(rurl)
        (out_dir / f"restore-snapshot-{idx}.json").write_text(json.dumps(rsnap, indent=2), encoding="utf-8")
        par = _compare_snapshots(src_snap, rsnap)
        parities[f"restore_{idx}"] = par
        recon_r = run_reconciliation(rurl, label=f"restore_{idx}")
        (out_dir / f"business-reconciliation-restore-{idx}.json").write_text(json.dumps(recon_r, indent=2), encoding="utf-8")
        fn = _functional_acceptance(rurl, fx, f"restore_{idx}")
        funcs[f"restore_{idx}"] = fn
        metrics[f"restore_{idx}"] = {"database": dbname, "restore_ms": rest_ms, "parity_passed": par["all_passed"], "reconciliation_passed": recon_r["all_passed"], "functional_passed": fn["all_passed"]}
        log(f"RESTORE #{idx} ({dbname}): parity={'PASS' if par['all_passed'] else 'FAIL'} recon={'PASS' if recon_r['all_passed'] else 'FAIL'} ({recon_r['passed']}/{recon_r['total_assertions']}) func={'PASS' if fn['all_passed'] else 'FAIL'} ({sum(fn['checks'].values())}/{len(fn['checks'])}) {rest_ms}ms")

    src_after, _ = _capture_full_snapshot(src_url)
    (out_dir / "final-source-snapshot.json").write_text(json.dumps(src_after, indent=2), encoding="utf-8")
    source_unchanged = _compare_snapshots(src_snap, src_after)["all_passed"]
    all_ok = all(p["all_passed"] for p in parities.values()) and all(f["all_passed"] for f in funcs.values()) and source_unchanged and recon_src["all_passed"] and all(m["reconciliation_passed"] for m in metrics.values())
    log(f"SOURCE unchanged: {source_unchanged} | ALL_PASSED: {all_ok}")

    (out_dir / "recovery-parity-report.json").write_text(json.dumps({"command": redact_argv(sys.argv), "all_passed": all_ok, "source_unchanged": source_unchanged, "restores": parities}, indent=2), encoding="utf-8")
    (out_dir / "recovery-functional-report.json").write_text(json.dumps(funcs, indent=2), encoding="utf-8")
    (out_dir / "recovery-metrics.json").write_text(json.dumps({
        "command": redact_argv(sys.argv), "pg_dump_version": dump_ver, "pg_restore_version": rest_ver,
        "agents_executed": fx["agents_executed"], "agent_recommendation_counts": src_snap["financial_aggregates"]["agent_recommendation_counts"],
        "populated_tables": src_snap["populated_table_count"], "total_tables": src_snap["table_count"],
        "dump_size_bytes": len(dump_bytes), "dump_sha256": dump_sha, "dump_ms": dump_ms,
        "restores": metrics,
        "note": "Measured local disposable recovery timings only; not a production RTO/RPO commitment.",
    }, indent=2), encoding="utf-8")
    (out_dir / "recovery-run.log").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
