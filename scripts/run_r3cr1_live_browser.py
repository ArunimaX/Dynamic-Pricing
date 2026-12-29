"""Live Browser Acceptance for Actual R3C-R1 Five-Agent Case IDs (R3C-D07).

Spins up an owned disposable PG16 DB populated through REAL production agents
(Competitive, Forecasting, Inventory, Commodity, Promotion, Commercial + Worker),
starts real FastAPI + static UI proxy serving built `ui/cockpit/dist`, and executes
Playwright `e2e-live/r3c-cases.spec.ts` against the exact R3C recommendation IDs.
"""
from __future__ import annotations

import argparse
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from uuid import UUID, uuid4

from sqlalchemy import text

from agents.commercial.consumer import COMMERCIAL_CONSUMER_ID, handle_commercial_event, register_commercial_subscriptions
from agents.commercial.data import evidence_to_commercial_kwargs, load_commercial_evidence
from agents.commercial.graph import AGENT_VERSION as COMM_VER, run_commercial_agent
from agents.commodity.graph import AGENT_VERSION as CMDT_VER, run_commodity_agent
from agents.competitive import graph as comp_graph
from agents.inventory.graph import AGENT_VERSION as INV_VER, run_allocation_agent
from agents.promotion.data import load_promotion_evidence
from agents.promotion.graph import AGENT_VERSION as PROMO_VER, run_promotion_agent
from contracts.commodity import CommodityInstrument, EvidenceOrigin, FxQuote, MarketQuote, ProductExposure
from contracts.inventory_recommendations import DonorLocationState, RecipientDemandState
from contracts.promotion import HalfOpenWindow
from db.migrate import migrate
from engines.commodity_market import normalize_quote, validate_quote
from infra import (
    commercial_decision_store,
    commodity_recommendation_store,
    commodity_store,
    inventory_recommendation_store,
    promotion_store,
)
from infra.db import get_engine
from infra.events import run_worker_once
from infra.promotion_portfolio import create_planning_cycle
from scripts.db_safety import OwnedDatabaseHandle, verify_disposable_pg_instance
from scripts.run_live_fullstack_acceptance import _free_port, _make_proxy_server, _wait_http
from scripts.run_r3cr1_connected_acceptance import (
    BDATE,
    KC,
    SCENARIO,
    WIN_END,
    WIN_START,
    _persist_real_forecast,
    _read_comm_observed,
    _read_promo_observed,
    _seed_raw_competitive_world,
    _seed_store,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
UI_DIST = REPO_ROOT / "ui" / "cockpit" / "dist"


def _populate_showcase_db(db_url: str, eng) -> dict[str, object]:
    wv = "w1-r3cr1-ui"
    s1, s2 = "S-R3C-UI1", "S-R3C-UI2"
    with eng.begin() as c:
        _seed_store(c, wv=wv, sid=s1)
        _seed_store(c, wv=wv, sid=s2)
        # Seed raw products/prices/sales across the SAME 2 stores for all showcase SKUs
        _seed_raw_competitive_world(c, wv=wv, sku="R3C-UI-A", category="snacks", is_kvi=True, cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={s1: 150, s2: 150}, daily_sales_by_store={s1: 7, s2: 7})
        _seed_raw_competitive_world(c, wv=wv, sku="R3C-UI-B", category="snacks", is_kvi=True, cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={s1: 45, s2: 50}, daily_sales_by_store={s1: 7, s2: 7})
        _seed_raw_competitive_world(c, wv=wv, sku="R3C-UI-C", category="snacks", is_kvi=True, cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={s1: 150, s2: 150}, daily_sales_by_store={s1: 7, s2: 7})
        _seed_raw_competitive_world(c, wv=wv, sku="R3C-UI-D", category="cooking_oils", is_kvi=False, cost=Decimal("6.0050"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={s1: 250, s2: 250}, daily_sales_by_store={s1: 7, s2: 7})
        _seed_raw_competitive_world(c, wv=wv, sku="R3C-UI-F", category="snacks", is_kvi=True, cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={s1: 120, s2: 8}, daily_sales_by_store={s1: 10, s2: 4})
        _seed_raw_competitive_world(c, wv=wv, sku="R3C-UI-H", category="cooking_oils", is_kvi=False, cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={s1: 150, s2: 150}, daily_sales_by_store={s1: 7, s2: 7})
        for sku, u1, u2 in (("R3C-UI-A", 7, 7), ("R3C-UI-B", 7, 7), ("R3C-UI-C", 7, 7), ("R3C-UI-D", 7, 7), ("R3C-UI-F", 10, 4), ("R3C-UI-H", 7, 7)):
            _persist_real_forecast(c, wv=wv, sku=sku, daily_units_by_store={s1: u1, s2: u2}, tag=f"ui-{sku}")

    # Run REAL Competitive Agent once across all raw SKUs!
    comp_graph.run(as_of=BDATE, db_url=db_url, llm="template")
    comp_ids: dict[str, UUID] = {}
    with eng.connect() as c:
        for r in c.execute(text("SELECT id, scope->>'sku' AS sku FROM recs.recommendation WHERE agent='competitive'")).mappings().all():
            comp_ids[str(r["sku"])] = UUID(str(r["id"]))

    cases: dict[str, dict[str, object]] = {}
    with eng.begin() as c:
        # Case A & B
        for lbl, sku, m_dem in (("A", "R3C-UI-A", {s1: 90, s2: 90}), ("B", "R3C-UI-B", {s1: 90, s2: 90})):
            ev = load_commercial_evidence(c, sku=sku, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, location_scope="NATIONAL", competitive_ref_id=comp_ids[sku])
            kw = evidence_to_commercial_kwargs(ev)
            kw["match_demand"] = sum(m_dem.values())
            kw["match_location_demand"] = m_dem
            kw["kvi_halo_margin_per_extra_unit"] = Decimal("0.30")
            st = run_commercial_agent(**kw)
            commercial_decision_store.persist_agent_run(c, run_id=st["run_id"], agent_version=COMM_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", recommendation_count=1, policy_version="commercial_decision@1.0.0")
            _, rid = commercial_decision_store.persist_recommendation(c, st["recommendation"], idempotency_key=f"ui:comm:{lbl}", publish_outbox=False)
            cases[lbl] = {"type": "commercial", "sku": sku, "id": str(rid), "observed": _read_comm_observed(c, rid)}

        # Case C (Commodity shock -> BELOW_MARGIN_FLOOR)
        cid_c = "R3C_UI_COCOA"
        inst_c = CommodityInstrument(commodity_id=cid_c, name="UI Cocoa", category="snacks", canonical_unit="kg", quote_currency="USD", source_id="r3cr1_mkt", valid_from=date(2026, 1, 1))
        fx = FxQuote(fx_quote_id=uuid4(), base_currency="USD", quote_currency="GBP", rate=Decimal("0.8000"), effective_date=date(2026, 11, 24), available_at=datetime(2026, 11, 24, 6, 0, tzinfo=UTC), source_id="r3cr1_fx")
        q1 = validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="ui-c-1", commodity_id=cid_c, price=Decimal("2500.00"), currency="USD", unit="tonne", effective_at=datetime(2026, 11, 25, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 25, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 25, 11, 0, tzinfo=UTC), source_id="r3cr1_mkt"), as_of_date=BDATE)
        q2r = validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="ui-c-2", commodity_id=cid_c, price=Decimal("3400.00"), currency="USD", unit="tonne", effective_at=datetime(2026, 11, 28, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 28, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 28, 11, 0, tzinfo=UTC), source_id="r3cr1_mkt"), as_of_date=BDATE, prior_valid_price=Decimal("2500.00"))
        qn1, qn2 = normalize_quote(q1, canonical_unit="kg", fx_quotes=[fx], knowledge_cutoff=KC), normalize_quote(q2r, canonical_unit="kg", fx_quotes=[fx], knowledge_cutoff=KC)
        exp_c = ProductExposure(exposure_id="EXP-UI-C", sku="R3C-UI-C", commodity_id=cid_c, material_qty_per_unit=Decimal("4.0000"), measurement_unit="kg", yield_factor=Decimal("1.0"), exposure_fraction=Decimal("0.8000"), hedged_fraction=Decimal("0.2000"), supplier_pass_through=Decimal("1.0000"), valid_from=date(2026, 1, 1), evidence_origin=EvidenceOrigin.ASSUMPTION)
        commodity_store.upsert_instrument(c, inst_c)
        commodity_store.persist_fx_quote(c, fx)
        commodity_store.persist_market_quote(c, q1, qn1, world_version=wv, publish_outbox=False)
        commodity_store.persist_market_quote(c, q2r, qn2, world_version=wv, publish_outbox=False)
        commodity_store.upsert_product_exposure(c, exp_c)
        cmdt_c = run_commodity_agent(sku="R3C-UI-C", commodity_id=cid_c, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, previous_unit_cost=Decimal("6.0000"), quotes=[qn1, qn2], exposure=exp_c, retail_price=Decimal("10.00"), estimated_volume=98, fx_quote_id=fx.fx_quote_id, knowledge_cutoff=KC)
        est_c = commodity_store.persist_cost_estimate(c, cmdt_c["cost"], world_version=wv, scenario_id=SCENARIO, as_of_date=BDATE, evidence_fingerprint=cmdt_c["recommendation"].evidence_fingerprint, publish_outbox=False)
        commodity_recommendation_store.persist_agent_run(c, run_id=cmdt_c["run_id"], agent_version=CMDT_VER, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, status="SUCCEEDED", recommendation_count=1, policy_version="commodity_intelligence@1.0.0")
        commodity_recommendation_store.persist_recommendation(c, cmdt_c["recommendation"], idempotency_key="ui:cmdt:C", publish_outbox=False)
        ev_c = load_commercial_evidence(c, sku="R3C-UI-C", world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, location_scope="NATIONAL", competitive_ref_id=comp_ids["R3C-UI-C"], commodity_ref_id=est_c)
        kw_c = evidence_to_commercial_kwargs(ev_c)
        kw_c["match_demand"] = 180
        kw_c["match_location_demand"] = {s1: 90, s2: 90}
        st_c = run_commercial_agent(**kw_c)
        commercial_decision_store.persist_agent_run(c, run_id=st_c["run_id"], agent_version=COMM_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", recommendation_count=1, policy_version="commercial_decision@1.0.0")
        _, rid_c = commercial_decision_store.persist_recommendation(c, st_c["recommendation"], idempotency_key="ui:comm:C", publish_outbox=False)
        cases["C"] = {"type": "commercial", "sku": "R3C-UI-C", "id": str(rid_c), "observed": _read_comm_observed(c, rid_c)}

        # Case D (Funded promotion -> approved -> real worker -> Commercial PROMOTE)
        fid_d = uuid4()
        c.execute(text("INSERT INTO promotion.funding_term (funding_id,world_version,scenario_id,sku,supplier_name,per_unit_funding,cap_amount,currency,valid_from,valid_to,verified,evidence_origin,created_at) VALUES (:fid,:w,:sc,'R3C-UI-D','SupD',0.20,50.00,'GBP','2026-11-01','2026-12-31',true,'ASSUMPTION',:ca)"), {"fid": fid_d, "w": wv, "sc": SCENARIO, "ca": datetime(2026, 11, 20, 0, 0, tzinfo=UTC)})
        create_planning_cycle(c, cycle_id="CYC-R3C-UI", world_version=wv, scenario_id=SCENARIO, category="cooking_oils", cycle_start=WIN_START, cycle_end=WIN_END, budget_limit=Decimal("2000.00"), currency="GBP")
        register_commercial_subscriptions(c)
        p_ev_d = load_promotion_evidence(c, sku="R3C-UI-D", world_version=wv, scenario_id=SCENARIO, business_date=BDATE, knowledge_cutoff=KC)
        st_pd = run_promotion_agent(world_version=wv, scenario_id=SCENARIO, campaign_ref="CAMP-UI-D", category="cooking_oils", sku="R3C-UI-D", store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=WIN_START, end_date=WIN_END), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0050"), baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=500, incremental_fixed_cost=Decimal("20.00"), funding=p_ev_d.funding_terms[0])
        r_pd = st_pd["recommendation"]
        promotion_store.persist_agent_run(c, run_id=st_pd["run_id"], agent_version=PROMO_VER, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, policy_version=r_pd.policy_version, policy_digest=r_pd.policy_digest, status="SUCCEEDED", recommendation_count=1)
        _, pid_d = promotion_store.persist_recommendation(c, r_pd, idempotency_key="ui:promo:D", cycle_id="CYC-R3C-UI", emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0050", "currency": "GBP", "funding_id": str(fid_d), "funding_per_unit": "0.2000", "funding_cap": "50.0000", "funding_verified": True, "expected_demand_units": 150, "baseline_fulfilled_units": 80, "incremental_fixed_cost": "20.00"})
        promotion_store.record_decision(c, recommendation_id=pid_d, decision="APPROVED", decided_by="simulated:demo.category.director", decided_role="category_director", reason="R3C-UI Case D approved", shown_checksum=r_pd.content_checksum, acknowledged_estimate=True, acknowledged_risks=True)
        cases["D_PROMO"] = {"type": "promotion", "sku": "R3C-UI-D", "id": str(pid_d), "observed": _read_promo_observed(c, pid_d)}

        # Case F (True 5-agent arbitration -> HOLD_WITH_TRANSFER)
        c.execute(text("INSERT INTO inventory.transfer_lane (lane_id,origin_location_id,destination_location_id,lead_time_days,max_capacity_units,case_pack_units,unit_transfer_cost,currency,is_active,is_assumption,assumption_note,source,world_version,scenario_id) VALUES ('LANE-UI-F',:s1,:s2,1,100,10,0.20,'GBP',true,true,'UI','r3cr1_raw',:w,:sc)"), {"s1": s1, "s2": s2, "w": wv, "sc": SCENARIO})
        inv_f = run_allocation_agent(sku="R3C-UI-F", world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, donors=[DonorLocationState(location_id=s1, physical_stock=120, safety_stock=20, projected_own_demand=70, transfer_cost_per_unit_low=Decimal("0.12"), transfer_cost_per_unit_high=Decimal("0.32"))], recipients=[RecipientDemandState(location_id=s2, physical_stock=8, scenario_demand=28, unit_contribution_margin=Decimal("4.00"))], case_pack_qty=10, allowed_edges={(s1, s2)})
        inventory_recommendation_store.persist_agent_run(c, run_id=inv_f["run_id"], agent_version=INV_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", opportunity_count=1, recommendation_count=1, policy_version="inventory_allocation@1.0.0")
        _, inv_fid = inventory_recommendation_store.persist_recommendation(c, inv_f["recommendations"][0], idempotency_key="ui:inv:F", publish_outbox=False)
        cid_f = "R3C_UI_F_GRAIN"
        inst_f = CommodityInstrument(commodity_id=cid_f, name="UI F Grain", category="snacks", canonical_unit="kg", quote_currency="USD", source_id="r3cr1_mkt", valid_from=date(2026, 1, 1))
        qf1 = validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="ui-f-1", commodity_id=cid_f, price=Decimal("2500.00"), currency="USD", unit="tonne", effective_at=datetime(2026, 11, 25, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 25, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 25, 11, 0, tzinfo=UTC), source_id="r3cr1_mkt"), as_of_date=BDATE)
        qf2 = validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="ui-f-2", commodity_id=cid_f, price=Decimal("2625.00"), currency="USD", unit="tonne", effective_at=datetime(2026, 11, 28, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 28, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 28, 11, 0, tzinfo=UTC), source_id="r3cr1_mkt"), as_of_date=BDATE, prior_valid_price=Decimal("2500.00"))
        qfn1, qfn2 = normalize_quote(qf1, canonical_unit="kg", fx_quotes=[fx], knowledge_cutoff=KC), normalize_quote(qf2, canonical_unit="kg", fx_quotes=[fx], knowledge_cutoff=KC)
        exp_f = ProductExposure(exposure_id="EXP-UI-F", sku="R3C-UI-F", commodity_id=cid_f, material_qty_per_unit=Decimal("1.0000"), measurement_unit="kg", yield_factor=Decimal("1.0"), exposure_fraction=Decimal("0.8000"), hedged_fraction=Decimal("0.2000"), supplier_pass_through=Decimal("1.0000"), valid_from=date(2026, 1, 1), evidence_origin=EvidenceOrigin.ASSUMPTION)
        commodity_store.upsert_instrument(c, inst_f)
        commodity_store.persist_market_quote(c, qf1, qfn1, world_version=wv, publish_outbox=False)
        commodity_store.persist_market_quote(c, qf2, qfn2, world_version=wv, publish_outbox=False)
        commodity_store.upsert_product_exposure(c, exp_f)
        cmdt_f = run_commodity_agent(sku="R3C-UI-F", commodity_id=cid_f, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, previous_unit_cost=Decimal("6.0000"), quotes=[qfn1, qfn2], exposure=exp_f, retail_price=Decimal("10.00"), estimated_volume=98, fx_quote_id=fx.fx_quote_id, knowledge_cutoff=KC)
        est_f = commodity_store.persist_cost_estimate(c, cmdt_f["cost"], world_version=wv, scenario_id=SCENARIO, as_of_date=BDATE, evidence_fingerprint=cmdt_f["recommendation"].evidence_fingerprint, publish_outbox=False)
        ev_f = load_commercial_evidence(c, sku="R3C-UI-F", world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, location_scope="NATIONAL", competitive_ref_id=comp_ids["R3C-UI-F"], inventory_ref_id=inv_fid, commodity_ref_id=est_f)
        kw_f = evidence_to_commercial_kwargs(ev_f)
        kw_f["match_demand"] = 150
        kw_f["match_location_demand"] = {s1: 100, s2: 50}
        kw_f["kvi_halo_margin_per_extra_unit"] = Decimal("0.30")
        st_f = run_commercial_agent(**kw_f)
        commercial_decision_store.persist_agent_run(c, run_id=st_f["run_id"], agent_version=COMM_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", recommendation_count=1, policy_version="commercial_decision@1.0.0")
        _, rid_f = commercial_decision_store.persist_recommendation(c, st_f["recommendation"], idempotency_key="ui:comm:F", publish_outbox=False)
        cases["F"] = {"type": "commercial", "sku": "R3C-UI-F", "id": str(rid_f), "observed": _read_comm_observed(c, rid_f)}

        # Case H (historical v1 APPROVED + revised v2 PENDING after cost change)
        st_h1 = run_promotion_agent(world_version=wv, scenario_id=SCENARIO, campaign_ref="CAMP-UI-H", category="cooking_oils", sku="R3C-UI-H", store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=date(2027, 2, 1), end_date=date(2027, 2, 8)), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0000"), baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=300, incremental_fixed_cost=Decimal("20.00"))
        r_h1 = st_h1["recommendation"]
        promotion_store.persist_agent_run(c, run_id=st_h1["run_id"], agent_version=PROMO_VER, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, policy_version=r_h1.policy_version, policy_digest=r_h1.policy_digest, status="SUCCEEDED", recommendation_count=1)
        _, pid_h1 = promotion_store.persist_recommendation(c, r_h1, idempotency_key="ui:promo:H1", cycle_id="CYC-R3C-UI", emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0000", "currency": "GBP"})
        promotion_store.record_decision(c, recommendation_id=pid_h1, decision="APPROVED", decided_by="simulated:demo.category.director", decided_role="category_director", reason="R3C-UI H1 approved", shown_checksum=r_h1.content_checksum, acknowledged_estimate=True, acknowledged_risks=True)
        c.execute(text("UPDATE core.product SET cost=7.2500 WHERE sku='R3C-UI-H'"))
        st_h2 = run_promotion_agent(world_version=wv, scenario_id=SCENARIO, campaign_ref="CAMP-UI-H", campaign_revision=2, category="cooking_oils", sku="R3C-UI-H", store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=date(2027, 2, 1), end_date=date(2027, 2, 8)), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("7.2500"), baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=300, incremental_fixed_cost=Decimal("20.00"))
        r_h2 = st_h2["recommendation"]
        promotion_store.persist_agent_run(c, run_id=st_h2["run_id"], agent_version=PROMO_VER, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, policy_version=r_h2.policy_version, policy_digest=r_h2.policy_digest, status="SUCCEEDED", recommendation_count=1)
        _, pid_h2 = promotion_store.persist_recommendation(c, r_h2, idempotency_key="ui:promo:H2", cycle_id="CYC-R3C-UI", emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "7.2500", "currency": "GBP"})
        cases["H_V1"] = {"type": "promotion", "sku": "R3C-UI-H", "id": str(pid_h1), "observed": _read_promo_observed(c, pid_h1)}
        cases["H_V2"] = {"type": "promotion", "sku": "R3C-UI-H", "id": str(pid_h2), "observed": _read_promo_observed(c, pid_h2)}

    # Drain worker so Case D promo approval creates its real Commercial PROMOTE row!
    for _ in range(10):
        step = run_worker_once(eng, worker_id="r3cr1-ui-worker", handlers={COMMERCIAL_CONSUMER_ID: handle_commercial_event}, batch_size=20)
        if int(step.get("claimed", 0)) == 0:
            break
    with eng.connect() as c:
        comm_d = c.execute(text("SELECT recommendation_id FROM commercial.recommendation WHERE sku='R3C-UI-D' ORDER BY created_at DESC LIMIT 1")).scalar_one()
        cases["D_COMM"] = {"type": "commercial", "sku": "R3C-UI-D", "id": str(comm_d), "observed": _read_comm_observed(c, UUID(str(comm_d)))}
    return {"world_version": wv, "cases": cases}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-db-url", required=True)
    ap.add_argument("--output-dir", required=True)
    args = ap.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "screenshots").mkdir(parents=True, exist_ok=True)
    verify_disposable_pg_instance(args.base_db_url, expected_major=16)

    with OwnedDatabaseHandle(args.base_db_url, prefix="uc4_r3cr1_ui") as h:
        migrate(h.db_url, reset=False)
        eng = get_engine(h.db_url)
        fx = _populate_showcase_db(h.db_url, eng)
        fx_file = out_dir / "r3cr1-live-browser-fixtures.json"
        fx_file.write_text(json.dumps(fx, indent=2), encoding="utf-8")

        api_port = _free_port()
        ui_port = _free_port()
        api_origin = f"http://127.0.0.1:{api_port}"
        ui_origin = f"http://127.0.0.1:{ui_port}"
        api_proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "api.main:app", "--host", "127.0.0.1", "--port", str(api_port), "--log-level", "warning"],
            env={**os.environ, "DATABASE_URL": h.db_url, "AUTH_MODE": "demo", "UI_ORIGIN": ui_origin},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        ui_srv = _make_proxy_server(UI_DIST, api_origin, ui_port, eng=eng, live_fx={})
        threading.Thread(target=ui_srv.serve_forever, daemon=True).start()
        try:
            _wait_http(f"{api_origin}/api/health")
            _wait_http(f"{ui_origin}/")
            pw_res = subprocess.run(
                ["npx.cmd", "playwright", "test", "e2e-live/r3c-cases.spec.ts", "--config=playwright.live.config.ts", "--reporter=list"],
                cwd=str(REPO_ROOT / "ui" / "cockpit"),
                env={**os.environ, "LIVE_BASE_URL": ui_origin, "LIVE_API_URL": api_origin, "R3C_FIXTURES_FILE": str(fx_file), "R3C_OUT_DIR": str(out_dir)},
                capture_output=True, text=True, check=False,
            )
            (out_dir / "r3cr1-live-browser.log").write_text(pw_res.stdout + "\n" + pw_res.stderr, encoding="utf-8")
            print(pw_res.stdout)
            if pw_res.returncode != 0:
                print(pw_res.stderr, file=sys.stderr)
            print(f"R3CR1_LIVE_BROWSER_OK={pw_res.returncode == 0}")
            return pw_res.returncode
        finally:
            ui_srv.shutdown()
            ui_srv.server_close()
            api_proc.terminate()
            try:
                api_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                api_proc.kill()
            eng.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
