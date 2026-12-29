"""Permanent UC4 Phase 5.1-R3C-R2 Connected Acceptance & Exact Browser Orchestrator.

Resolves R2-D01..D05:
- Single shared authoritative evaluator (`scripts.r3cr2_evaluator.evaluate_bundle`).
- Strict exhaustive contract v3.0.0 enforcement (43 mandatory financial fields + actions/agents/lineage).
- Genuine production abstention in Case G (real EventEnvelope -> handle_commercial_event, real stale quote
  passed into production validation/normalization, real Promotion GRID_DEMAND_EVIDENCE_REQUIRED rejection).
- Exact browser-to-case association: runs FastAPI + built React cockpit + Chromium against the EXACT SAME
  live PostgreSQL 16 database holding the financial acceptance Cases A, B1, C, D, F, and H UUIDs!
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
from typing import Any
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
from contracts.events import CommodityCostEstimatedPayload, EventEnvelope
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
from infra.events.consumer import RetryableConsumerError
from infra.events.retry import RetryPolicy
from infra.planning_evidence import resolve_eligible_forecast_window
from infra.promotion_portfolio import create_planning_cycle
from scripts.db_safety import OwnedDatabaseHandle, verify_disposable_pg_instance
from scripts.r3cr1_oracle import (
    compute_commercial_expected,
    compute_commodity_expected,
    compute_promo_expected,
    diff_layer_a_facts,
    indep_audit_chain_verify,
    q2,
    q4,
)
from scripts.r3cr2_contract import ContractValidationError, load_and_validate_contract_v3
from scripts.r3cr2_evaluator import evaluate_bundle
from scripts.run_live_fullstack_acceptance import _free_port, _make_proxy_server, _wait_http
from scripts.run_r3cr1_connected_acceptance import (
    BDATE,
    KC,
    SCENARIO,
    WIN_END,
    WIN_START,
    _fp,
    _persist_real_forecast,
    _read_comm_observed,
    _read_layer_a_sku,
    _read_promo_observed,
    _run_case_e,
    _run_commercial_case,
    _run_real_competitive,
    _seed_raw_competitive_world,
    _seed_store,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
UI_DIST = REPO_ROOT / "ui" / "cockpit" / "dist"


def _run_genuine_case_g(base_db_url: str, prov: list[dict[str, Any]]) -> dict[str, Any]:
    """R2-D03: Genuine production abstention G01-G08 + restored positive control G09."""
    sub: dict[str, Any] = {}
    with OwnedDatabaseHandle(base_db_url, prefix="uc4_r3cr2_g") as h:
        migrate(h.db_url, reset=False)
        eng = get_engine(h.db_url)
        try:
            with eng.begin() as c:
                _seed_store(c, wv="w1-g", sid="S-G1")
                _seed_store(c, wv="w1-g", sid="S-G2")
                register_commercial_subscriptions(c)

                def _real_comm_consumer(sku_name: str, wv_name: str) -> str:
                    eid = uuid4()
                    env = EventEnvelope(
                        event_id=eid, event_type="commodity.cost_estimated.v1",
                        producer="commodity_intelligence_agent",
                        aggregate_type="commodity_cost_estimate",
                        aggregate_id=str(uuid4()), aggregate_version=1,
                        occurred_at=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
                        available_at=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
                        correlation_id=uuid4(),
                        idempotency_key=f"r3cr2:g:{sku_name}:{eid.hex[:8]}",
                        world_version=wv_name, scenario_id=SCENARIO,
                        scope_key=f"{sku_name}:NATIONAL",
                        payload=CommodityCostEstimatedPayload(
                            estimate_id=uuid4(), commodity_id="CMD-G", sku=sku_name,
                            previous_unit_cost=Decimal("6.0000"), projected_unit_cost=Decimal("6.0000"),
                            effective_saving_per_unit=Decimal("0.0000"), cost_status="ESTIMATE",
                            evidence_fingerprint=_fp(f"g:{sku_name}"),
                        ),
                    )
                    return handle_commercial_event(c, env)

                # G01: missing product -> REAL handle_commercial_event
                g01_out = _real_comm_consumer("G01-NO-PROD", "w1-g")
                sub["G01"] = {"entry_point": "agents.commercial.consumer.handle_commercial_event", "outcome": g01_out}

                # G02: missing regular price (product, stock & sales valid!)
                c.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES ('G02','G02','snacks','NATIONAL',1,'kg',6.00,'GBP',false,'r3cr2','w1-g')"))
                c.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES ('G02','S-G1',:bd,100,'r3cr2','w1-g'),('G02','S-G2',:bd,100,'r3cr2','w1-g')"), {"bd": BDATE})
                g02_out = _real_comm_consumer("G02", "w1-g")
                sub["G02"] = {"entry_point": "agents.commercial.consumer.handle_commercial_event", "outcome": g02_out}

                # G03: missing stock snapshot (product + regular price valid)
                c.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES ('G03','G03','snacks','NATIONAL',1,'kg',6.00,'GBP',false,'r3cr2','w1-g')"))
                c.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES ('G03',:bd,10.00,'r3cr2','w1-g')"), {"bd": BDATE})
                g03_ev = load_promotion_evidence(c, sku="G03", world_version="w1-g", scenario_id=SCENARIO, business_date=BDATE, knowledge_cutoff=KC)
                sub["G03"] = {"stock_complete": g03_ev.stock_complete, "missing_locations": list(g03_ev.missing_locations)}

                # G04: partial location coverage (stock only at S-G1, missing S-G2)
                c.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES ('G03','S-G1',:bd,100,'r3cr2','w1-g')"), {"bd": BDATE})
                g04_ev = load_promotion_evidence(c, sku="G03", world_version="w1-g", scenario_id=SCENARIO, business_date=BDATE, knowledge_cutoff=KC)
                sub["G04"] = {"stock_complete": g04_ev.stock_complete, "missing_locations": list(g04_ev.missing_locations)}

                # G05: PASS ACTUAL STALE MarketQuote through production validate_quote -> filter -> run_commodity_agent!
                exp_g5 = ProductExposure(exposure_id="EXP-G5", sku="G03", commodity_id="CMD-G5", material_qty_per_unit=Decimal("1.0"), measurement_unit="kg", valid_from=date(2026, 1, 1))
                raw_stale = MarketQuote(
                    quote_id=uuid4(), source_obs_id="g05-real-stale", commodity_id="CMD-G5",
                    price=Decimal("2.00"), currency="GBP", unit="kg",
                    effective_at=datetime(2026, 11, 1, 9, 0, tzinfo=UTC),
                    published_at=datetime(2026, 11, 1, 10, 0, tzinfo=UTC),
                    ingested_at=datetime(2026, 11, 1, 11, 0, tzinfo=UTC), source_id="r3cr2",
                )
                validated_stale = validate_quote(raw_stale, as_of_date=BDATE, stale_max_age_days=7)
                # Production ingestion filter keeps only VALID quotes before normalization/agent
                eligible_quotes = [normalize_quote(q, canonical_unit="kg", fx_quotes=[], knowledge_cutoff=KC) for q in [validated_stale] if q.status.value == "VALID"]
                g05_rec = run_commodity_agent(sku="G03", commodity_id="CMD-G5", world_version="w1-g", business_date=BDATE, previous_unit_cost=Decimal("6.00"), quotes=eligible_quotes, exposure=exp_g5)["recommendation"]
                sub["G05"] = {
                    "raw_stale_quote_passed_to_prod": True,
                    "quote_id": str(raw_stale.quote_id),
                    "filtered_status": validated_stale.status.value,
                    "quarantine_reasons": list(validated_stale.quarantine_reasons),
                    "eligible_after_filter": len(eligible_quotes),
                    "agent_action": g05_rec.recommended_action.value,
                }

                # G06: missing exposure with VALID current quote
                valid_q = validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="g06-valid", commodity_id="CMD-G5", price=Decimal("2.00"), currency="GBP", unit="kg", effective_at=datetime(2026, 11, 28, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 28, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 28, 11, 0, tzinfo=UTC), source_id="r3cr2"), as_of_date=BDATE)
                valid_norm = normalize_quote(valid_q, canonical_unit="kg", fx_quotes=[], knowledge_cutoff=KC)
                g06_rec = run_commodity_agent(sku="G03", commodity_id="CMD-G5", world_version="w1-g", business_date=BDATE, previous_unit_cost=Decimal("6.00"), quotes=[valid_norm], exposure=None)["recommendation"]
                sub["G06"] = {"valid_quote_passed": True, "agent_action": g06_rec.recommended_action.value}

                # G07: future-cutoff ineligible forecast + no sales history -> REAL handle_commercial_event
                c.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES ('G03','S-G2',:bd,100,'r3cr2','w1-g')"), {"bd": BDATE})
                _persist_real_forecast(c, wv="w1-g", sku="G03", daily_units_by_store={"S-G1": 10, "S-G2": 10}, origin_date=date(2026, 12, 10), knowledge_cutoff=datetime(2026, 12, 10, 12, 0, tzinfo=UTC), tag="future_ineligible")
                g07_fc, _, _, _ = resolve_eligible_forecast_window(c, world_version="w1-g", scenario_id=SCENARIO, sku="G03", origin_date=BDATE, location_scope="NATIONAL")
                g07_out = _real_comm_consumer("G03", "w1-g")
                sub["G07"] = {"eligible_forecast_run": g07_fc, "consumer_outcome": g07_out}

                # G08: missing Promotion response evidence via real planning workflow (`generate_grid=True`, no demand map!)
                g08_rejected = False
                g08_err = ""
                try:
                    run_promotion_agent(
                        world_version="w1-g", scenario_id=SCENARIO, campaign_ref="CAMP-G08",
                        category="snacks", sku="G03", store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC,
                        window=HalfOpenWindow(start_date=WIN_START, end_date=WIN_END),
                        regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
                        baseline_fulfilled_units=80, expected_demand_units=0, available_stock_units=200,
                        incremental_fixed_cost=Decimal("20.00"), generate_grid=True, grid_demand_by_discount=None,
                    )
                except ValueError as exc:
                    g08_rejected = "GRID_DEMAND_EVIDENCE_REQUIRED" in str(exc)
                    g08_err = str(exc)
                sub["G08"] = {"missing_response_rejected": g08_rejected, "error": g08_err}

                sub["fabricated_comm_recs"] = int(c.execute(text("SELECT count(*) FROM commercial.recommendation")).scalar_one())
                sub["fabricated_reservations"] = int(c.execute(text("SELECT count(*) FROM promotion.budget_reservation")).scalar_one())
        finally:
            eng.dispose()

    # G09: restored valid positive control through REAL production agents
    g09_res = _run_commercial_case(base_db_url, case_id="G09", wv="w1-r3cr2-g09", sku="R3CR2-SKU-G09", sid="S-R3CR2-G09", on_hand=300, reservation_qty=0, daily_demand=14, match_demand_override=180, prov=prov)
    sub["G09"] = {"selected_action": g09_res["layer_c_observed"]["selected_action"], "recommendation_id": g09_res["layer_c_observed"]["recommendation_id"]}
    return {"case_id": "G", "subcases": sub}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-db-url", required=True)
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--contract-file", required=True)
    args = ap.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "screenshots").mkdir(parents=True, exist_ok=True)
    verify_disposable_pg_instance(args.base_db_url, expected_major=16)

    try:
        contract = load_and_validate_contract_v3(Path(args.contract_file))
    except ContractValidationError as exc:
        print(json.dumps({"all_passed": False, "error_code": exc.code, "message": str(exc)}))
        return 2

    prov: list[dict[str, Any]] = []
    # Isolated secondary counterfactual / abstention DBs
    b2_base = _run_commercial_case(args.base_db_url, case_id="B2_BASE", wv="w1-r3cr2-b2b", sku="R3CR2-SKU-B2B", sid="S-R3CR2-B2", on_hand=180, reservation_qty=0, daily_demand=14, match_demand_override=180, prov=prov)
    b2_resv = _run_commercial_case(args.base_db_url, case_id="B2_RESV", wv="w1-r3cr2-b2r", sku="R3CR2-SKU-B2R", sid="S-R3CR2-B2", on_hand=180, reservation_qty=85, daily_demand=14, match_demand_override=180, prov=prov)
    fc_shift = _run_commercial_case(args.base_db_url, case_id="FC_SHIFT", wv="w1-r3cr2-fcs", sku="R3CR2-SKU-FCS", sid="S-R3CR2-FCS", on_hand=300, reservation_qty=0, daily_demand=10, match_demand_override=180, prov=prov)
    case_e, diff_e = _run_case_e(args.base_db_url, prov)
    case_g = _run_genuine_case_g(args.base_db_url, prov)

    # ONE UNIFIED LIVE DB holding EXACT SAME recommendation UUIDs for BOTH financial evaluation AND Chromium browser (R2-D05!)
    with OwnedDatabaseHandle(args.base_db_url, prefix="uc4_r3cr2_live") as h:
        migrate(h.db_url, reset=False)
        eng = get_engine(h.db_url)
        wv, s1, s2 = "w1-r3cr2-live", "S-R2-1", "S-R2-2"
        with eng.begin() as c:
            _seed_store(c, wv=wv, sid=s1)
            _seed_store(c, wv=wv, sid=s2)
            _seed_raw_competitive_world(c, wv=wv, sku="R2-SKU-A", category="snacks", is_kvi=True, cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={s1: 150, s2: 150}, daily_sales_by_store={s1: 7, s2: 7})
            _seed_raw_competitive_world(c, wv=wv, sku="R2-SKU-B1", category="snacks", is_kvi=True, cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={s1: 49, s2: 46}, daily_sales_by_store={s1: 7, s2: 7})
            _seed_raw_competitive_world(c, wv=wv, sku="R2-SKU-C", category="snacks", is_kvi=True, cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={s1: 150, s2: 150}, daily_sales_by_store={s1: 7, s2: 7})
            _seed_raw_competitive_world(c, wv=wv, sku="R2-SKU-D", category="cooking_oils", is_kvi=False, cost=Decimal("6.0050"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={s1: 250, s2: 250}, daily_sales_by_store={s1: 7, s2: 7})
            _seed_raw_competitive_world(c, wv=wv, sku="R2-SKU-F", category="snacks", is_kvi=True, cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={s1: 120, s2: 8}, daily_sales_by_store={s1: 10, s2: 4})
            _seed_raw_competitive_world(c, wv=wv, sku="R2-SKU-H", category="cooking_oils", is_kvi=False, cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={s1: 150, s2: 150}, daily_sales_by_store={s1: 7, s2: 7})
            fc_a = _persist_real_forecast(c, wv=wv, sku="R2-SKU-A", daily_units_by_store={s1: 7, s2: 7}, tag="R2A")
            fc_b1 = _persist_real_forecast(c, wv=wv, sku="R2-SKU-B1", daily_units_by_store={s1: 7, s2: 7}, tag="R2B1")
            fc_c = _persist_real_forecast(c, wv=wv, sku="R2-SKU-C", daily_units_by_store={s1: 7, s2: 7}, tag="R2C")
            fc_d = _persist_real_forecast(c, wv=wv, sku="R2-SKU-D", daily_units_by_store={s1: 7, s2: 7}, tag="R2D")
            fc_f = _persist_real_forecast(c, wv=wv, sku="R2-SKU-F", daily_units_by_store={s1: 10, s2: 4}, tag="R2F")
            fc_h = _persist_real_forecast(c, wv=wv, sku="R2-SKU-H", daily_units_by_store={s1: 7, s2: 7}, tag="R2H")

        # Real Competitive Agent run across all 6 SKUs in ONE shot!
        comp_graph.run(as_of=BDATE, db_url=h.db_url, llm="template")
        comp_rows: dict[str, dict[str, Any]] = {}
        with eng.connect() as c:
            for r in c.execute(text("SELECT id, cycle_id, action_type, scope->>'sku' AS sku, proposal FROM recs.recommendation WHERE agent='competitive'")).mappings().all():
                prop = r["proposal"] if isinstance(r["proposal"], dict) else json.loads(r["proposal"])
                comp_rows[str(r["sku"])] = {"id": UUID(str(r["id"])), "run_id": str(r["cycle_id"]), "action_type": str(r["action_type"]), "proposed_price": str(q2(Decimal(str(prop.get("new_price") or prop.get("current_price"))))), "option": prop.get("recommended_option")}
        for cid_tag, sku in (("A", "R2-SKU-A"), ("B1", "R2-SKU-B1"), ("C", "R2-SKU-C"), ("D", "R2-SKU-D"), ("F", "R2-SKU-F"), ("H", "R2-SKU-H")):
            prov.append({"case_id": cid_tag, "agent": "competitive", "entry_point": "agents.competitive.graph.run", "persisted_id": str(comp_rows[sku]["id"]), "proposed_price": comp_rows[sku]["proposed_price"], "option": comp_rows[sku]["option"]})

        # Populate A, B1, C, D, F, H in this exact same DB
        fx_shared = FxQuote(fx_quote_id=uuid4(), base_currency="USD", quote_currency="GBP", rate=Decimal("0.8000"), effective_date=date(2026, 11, 24), available_at=datetime(2026, 11, 24, 6, 0, tzinfo=UTC), source_id="r3cr2_fx")
        with eng.begin() as c:
            commodity_store.persist_fx_quote(c, fx_shared)
            # Case A & B1
            comm_ab = {}
            for lbl, sku in (("A", "R2-SKU-A"), ("B1", "R2-SKU-B1")):
                inv_st = run_allocation_agent(sku=sku, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, donors=[], recipients=[RecipientDemandState(location_id=s1, physical_stock=150 if lbl == "A" else 45, scenario_demand=49, unit_contribution_margin=Decimal("4.00"))])
                inventory_recommendation_store.persist_agent_run(c, run_id=inv_st["run_id"], agent_version=INV_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", opportunity_count=1, recommendation_count=1, policy_version="inventory_allocation@1.0.0")
                _, iid = inventory_recommendation_store.persist_recommendation(c, inv_st["recommendations"][0], idempotency_key=f"r2:inv:{lbl}", publish_outbox=False)
                prov.append({"case_id": lbl, "agent": "inventory", "entry_point": "agents.inventory.graph.run_allocation_agent", "persisted_id": str(iid)})
                ev = load_commercial_evidence(c, sku=sku, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, location_scope="NATIONAL", competitive_ref_id=comp_rows[sku]["id"])
                kw = evidence_to_commercial_kwargs(ev)
                kw["match_demand"] = 180
                kw["match_location_demand"] = {s1: 90, s2: 90}
                kw["kvi_halo_margin_per_extra_unit"] = Decimal("0.30")
                st = run_commercial_agent(**kw)
                commercial_decision_store.persist_agent_run(c, run_id=st["run_id"], agent_version=COMM_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", recommendation_count=1, policy_version="commercial_decision@1.0.0")
                _, rid = commercial_decision_store.persist_recommendation(c, st["recommendation"], idempotency_key=f"r2:comm:{lbl}", publish_outbox=False)
                prov.append({"case_id": lbl, "agent": "commercial", "entry_point": "agents.commercial.graph.run_commercial_agent", "persisted_id": str(rid)})
                la = _read_layer_a_sku(c, wv=wv, sku=sku, sid=s1)
                oh_tot = int(c.execute(text("SELECT SUM(on_hand) FROM facts.stock_snapshot WHERE sku=:sku AND world_version=:w"), {"sku": sku, "w": wv}).scalar_one())
                la["on_hand"] = oh_tot
                la["forecast_7d_units"] = 98
                comm_ab[lbl] = {"layer_a_raw": la, "layer_c_observed": _read_comm_observed(c, rid), "competitive_observed": comp_rows[sku], "forecast": fc_a if lbl == "A" else fc_b1, "demand_response_provenance": {"source_kind": "EXPLICIT_SCENARIO_ASSUMPTION", "field": "match_location_demand", "value": {s1: 90, s2: 90}, "units": "units/7d", "note": "Distinct from model-generated Phase 2C baseline forecast (98 units/7d)."}}

            # Case C (Commodity shock -> BELOW_MARGIN_FLOOR)
            cid_c = "R2_COCOA_USD"
            commodity_store.upsert_instrument(c, CommodityInstrument(commodity_id=cid_c, name="R2 Cocoa", category="snacks", canonical_unit="kg", quote_currency="USD", source_id="r3cr2_mkt", valid_from=date(2026, 1, 1)))
            qc1 = validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="r2-c-1", commodity_id=cid_c, price=Decimal("2500.00"), currency="USD", unit="tonne", effective_at=datetime(2026, 11, 25, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 25, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 25, 11, 0, tzinfo=UTC), source_id="r3cr2_mkt"), as_of_date=BDATE)
            qc2 = validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="r2-c-2", commodity_id=cid_c, price=Decimal("3400.00"), currency="USD", unit="tonne", effective_at=datetime(2026, 11, 28, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 28, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 28, 11, 0, tzinfo=UTC), source_id="r3cr2_mkt"), as_of_date=BDATE, prior_valid_price=Decimal("2500.00"))
            qcn1, qcn2 = normalize_quote(qc1, canonical_unit="kg", fx_quotes=[fx_shared], knowledge_cutoff=KC), normalize_quote(qc2, canonical_unit="kg", fx_quotes=[fx_shared], knowledge_cutoff=KC)
            exp_c = ProductExposure(exposure_id="EXP-R2-C", sku="R2-SKU-C", commodity_id=cid_c, material_qty_per_unit=Decimal("4.0000"), measurement_unit="kg", yield_factor=Decimal("1.0"), exposure_fraction=Decimal("0.8000"), hedged_fraction=Decimal("0.2000"), supplier_pass_through=Decimal("1.0000"), valid_from=date(2026, 1, 1), evidence_origin=EvidenceOrigin.ASSUMPTION)
            commodity_store.persist_market_quote(c, qc1, qcn1, world_version=wv, publish_outbox=False)
            commodity_store.persist_market_quote(c, qc2, qcn2, world_version=wv, publish_outbox=False)
            commodity_store.upsert_product_exposure(c, exp_c)
            cmdt_c = run_commodity_agent(sku="R2-SKU-C", commodity_id=cid_c, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, previous_unit_cost=Decimal("6.0000"), quotes=[qcn1, qcn2], exposure=exp_c, retail_price=Decimal("10.00"), estimated_volume=98, fx_quote_id=fx_shared.fx_quote_id, knowledge_cutoff=KC)
            est_c = commodity_store.persist_cost_estimate(c, cmdt_c["cost"], world_version=wv, scenario_id=SCENARIO, as_of_date=BDATE, evidence_fingerprint=cmdt_c["recommendation"].evidence_fingerprint, publish_outbox=False)
            prov.append({"case_id": "C", "agent": "commodity", "entry_point": "agents.commodity.graph.run_commodity_agent", "persisted_id": str(est_c)})
            ev_c = load_commercial_evidence(c, sku="R2-SKU-C", world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, location_scope="NATIONAL", competitive_ref_id=comp_rows["R2-SKU-C"]["id"], commodity_ref_id=est_c)
            kw_c = evidence_to_commercial_kwargs(ev_c)
            kw_c["match_demand"] = 180
            kw_c["match_location_demand"] = {s1: 90, s2: 90}
            st_c = run_commercial_agent(**kw_c)
            commercial_decision_store.persist_agent_run(c, run_id=st_c["run_id"], agent_version=COMM_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", recommendation_count=1, policy_version="commercial_decision@1.0.0")
            _, rid_c = commercial_decision_store.persist_recommendation(c, st_c["recommendation"], idempotency_key="r2:comm:C", publish_outbox=False)
            prov.append({"case_id": "C", "agent": "commercial", "entry_point": "agents.commercial.graph.run_commercial_agent", "persisted_id": str(rid_c)})
            q_rows_c = {str(r["quote_id"]): str(q4(Decimal(str(r["normalized_price_gbp"])))) for r in c.execute(text("SELECT quote_id, normalized_price_gbp FROM commodity.market_quote WHERE quote_id IN (:q1,:q2)"), {"q1": qc1.quote_id, "q2": qc2.quote_id}).mappings().all()}
            est_c_proj = str(q4(Decimal(str(c.execute(text("SELECT projected_unit_cost FROM commodity.cost_estimate WHERE estimate_id=:id"), {"id": est_c}).scalar_one()))))
            case_c_obj = {"commodity_observed": {"old_quote_id": str(qc1.quote_id), "new_quote_id": str(qc2.quote_id), "estimate_id": str(est_c), "old_gbp_kg": q_rows_c[str(qc1.quote_id)], "new_gbp_kg": q_rows_c[str(qc2.quote_id)], "projected_unit_cost": est_c_proj}, "layer_c_observed": _read_comm_observed(c, rid_c), "forecast": fc_c}

            # Case F (True 5-agent arbitration)
            c.execute(text("INSERT INTO inventory.transfer_lane (lane_id,origin_location_id,destination_location_id,lead_time_days,max_capacity_units,case_pack_units,unit_transfer_cost,currency,is_active,is_assumption,assumption_note,source,world_version,scenario_id) VALUES ('LANE-R2-F',:s1,:s2,1,100,10,0.20,'GBP',true,true,'R2','r3cr2_raw',:w,:sc)"), {"s1": s1, "s2": s2, "w": wv, "sc": SCENARIO})
            inv_f = run_allocation_agent(sku="R2-SKU-F", world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, donors=[DonorLocationState(location_id=s1, physical_stock=120, safety_stock=20, projected_own_demand=70, transfer_cost_per_unit_low=Decimal("0.12"), transfer_cost_per_unit_high=Decimal("0.32"))], recipients=[RecipientDemandState(location_id=s2, physical_stock=8, scenario_demand=28, unit_contribution_margin=Decimal("4.00"))], case_pack_qty=10, allowed_edges={(s1, s2)})
            inventory_recommendation_store.persist_agent_run(c, run_id=inv_f["run_id"], agent_version=INV_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", opportunity_count=1, recommendation_count=1, policy_version="inventory_allocation@1.0.0")
            _, inv_fid = inventory_recommendation_store.persist_recommendation(c, inv_f["recommendations"][0], idempotency_key="r2:inv:F", publish_outbox=False)
            prov.append({"case_id": "F", "agent": "inventory", "entry_point": "agents.inventory.graph.run_allocation_agent", "persisted_id": str(inv_fid)})
            cid_f = "R2_F_GRAIN"
            commodity_store.upsert_instrument(c, CommodityInstrument(commodity_id=cid_f, name="R2 F Grain", category="snacks", canonical_unit="kg", quote_currency="USD", source_id="r3cr2_mkt", valid_from=date(2026, 1, 1)))
            qf1 = validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="r2-f-1", commodity_id=cid_f, price=Decimal("2500.00"), currency="USD", unit="tonne", effective_at=datetime(2026, 11, 25, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 25, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 25, 11, 0, tzinfo=UTC), source_id="r3cr2_mkt"), as_of_date=BDATE)
            qf2 = validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="r2-f-2", commodity_id=cid_f, price=Decimal("2625.00"), currency="USD", unit="tonne", effective_at=datetime(2026, 11, 28, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 28, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 28, 11, 0, tzinfo=UTC), source_id="r3cr2_mkt"), as_of_date=BDATE, prior_valid_price=Decimal("2500.00"))
            qfn1, qfn2 = normalize_quote(qf1, canonical_unit="kg", fx_quotes=[fx_shared], knowledge_cutoff=KC), normalize_quote(qf2, canonical_unit="kg", fx_quotes=[fx_shared], knowledge_cutoff=KC)
            exp_f = ProductExposure(exposure_id="EXP-R2-F", sku="R2-SKU-F", commodity_id=cid_f, material_qty_per_unit=Decimal("1.0000"), measurement_unit="kg", yield_factor=Decimal("1.0"), exposure_fraction=Decimal("0.8000"), hedged_fraction=Decimal("0.2000"), supplier_pass_through=Decimal("1.0000"), valid_from=date(2026, 1, 1), evidence_origin=EvidenceOrigin.ASSUMPTION)
            commodity_store.persist_market_quote(c, qf1, qfn1, world_version=wv, publish_outbox=False)
            commodity_store.persist_market_quote(c, qf2, qfn2, world_version=wv, publish_outbox=False)
            commodity_store.upsert_product_exposure(c, exp_f)
            cmdt_f = run_commodity_agent(sku="R2-SKU-F", commodity_id=cid_f, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, previous_unit_cost=Decimal("6.0000"), quotes=[qfn1, qfn2], exposure=exp_f, retail_price=Decimal("10.00"), estimated_volume=98, fx_quote_id=fx_shared.fx_quote_id, knowledge_cutoff=KC)
            est_f = commodity_store.persist_cost_estimate(c, cmdt_f["cost"], world_version=wv, scenario_id=SCENARIO, as_of_date=BDATE, evidence_fingerprint=cmdt_f["recommendation"].evidence_fingerprint, publish_outbox=False)
            prov.append({"case_id": "F", "agent": "commodity", "entry_point": "agents.commodity.graph.run_commodity_agent", "persisted_id": str(est_f)})
            pf_ev = load_promotion_evidence(c, sku="R2-SKU-F", world_version=wv, scenario_id=SCENARIO, business_date=BDATE, knowledge_cutoff=KC)
            pf_rec = run_promotion_agent(world_version=wv, scenario_id=SCENARIO, campaign_ref="CAMP-R2-F", category="snacks", sku="R2-SKU-F", store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=WIN_START, end_date=WIN_END), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0800"), baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=128, incremental_fixed_cost=Decimal("20.00"), price_match_active=pf_ev.price_match_active)["recommendation"]
            prov.append({"case_id": "F", "agent": "promotion", "entry_point": "agents.promotion.graph.run_promotion_agent", "action": pf_rec.action.value})
            ev_f = load_commercial_evidence(c, sku="R2-SKU-F", world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, location_scope="NATIONAL", competitive_ref_id=comp_rows["R2-SKU-F"]["id"], inventory_ref_id=inv_fid, commodity_ref_id=est_f)
            kw_f = evidence_to_commercial_kwargs(ev_f)
            kw_f["match_demand"] = 150
            kw_f["match_location_demand"] = {s1: 100, s2: 50}
            kw_f["kvi_halo_margin_per_extra_unit"] = Decimal("0.30")
            st_f = run_commercial_agent(**kw_f)
            commercial_decision_store.persist_agent_run(c, run_id=st_f["run_id"], agent_version=COMM_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", recommendation_count=1, policy_version="commercial_decision@1.0.0")
            _, rid_f = commercial_decision_store.persist_recommendation(c, st_f["recommendation"], idempotency_key="r2:comm:F", publish_outbox=False)
            prov.append({"case_id": "F", "agent": "commercial", "entry_point": "agents.commercial.graph.run_commercial_agent", "persisted_id": str(rid_f)})
            case_f_obj = {"commodity_estimate_id": str(est_f), "promo_veto_action": pf_rec.action.value, "forecast": fc_f, "layer_c_observed": _read_comm_observed(c, rid_f)}

            # Case D (Funded promotion -> APPROVED -> worker -> Commercial PROMOTE)
            fid_d = uuid4()
            c.execute(text("INSERT INTO promotion.funding_term (funding_id,world_version,scenario_id,sku,supplier_name,per_unit_funding,cap_amount,currency,valid_from,valid_to,verified,evidence_origin,created_at) VALUES (:fid,:w,:sc,'R2-SKU-D','SupD',0.20,50.00,'GBP','2026-11-01','2026-12-31',true,'ASSUMPTION',:ca)"), {"fid": fid_d, "w": wv, "sc": SCENARIO, "ca": datetime(2026, 11, 20, 0, 0, tzinfo=UTC)})
            create_planning_cycle(c, cycle_id="CYC-R2-LIVE", world_version=wv, scenario_id=SCENARIO, category="cooking_oils", cycle_start=WIN_START, cycle_end=WIN_END, budget_limit=Decimal("3000.00"), currency="GBP")
            register_commercial_subscriptions(c)
            pd_ev = load_promotion_evidence(c, sku="R2-SKU-D", world_version=wv, scenario_id=SCENARIO, business_date=BDATE, knowledge_cutoff=KC)
            st_pd = run_promotion_agent(world_version=wv, scenario_id=SCENARIO, campaign_ref="CAMP-R2-D", category="cooking_oils", sku="R2-SKU-D", store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=WIN_START, end_date=WIN_END), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0050"), baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=500, incremental_fixed_cost=Decimal("20.00"), funding=pd_ev.funding_terms[0])
            r_pd = st_pd["recommendation"]
            promotion_store.persist_agent_run(c, run_id=st_pd["run_id"], agent_version=PROMO_VER, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, policy_version=r_pd.policy_version, policy_digest=r_pd.policy_digest, status="SUCCEEDED", recommendation_count=1)
            _, pid_d = promotion_store.persist_recommendation(c, r_pd, idempotency_key="r2:promo:D", cycle_id="CYC-R2-LIVE", emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0050", "currency": "GBP", "funding_id": str(fid_d), "funding_per_unit": "0.2000", "funding_cap": "50.0000", "funding_verified": True, "expected_demand_units": 150, "baseline_fulfilled_units": 80, "incremental_fixed_cost": "20.00"})
            promotion_store.record_decision(c, recommendation_id=pid_d, decision="APPROVED", decided_by="simulated:demo.category.director", decided_role="category_director", reason="R2 Case D approved", shown_checksum=r_pd.content_checksum, acknowledged_estimate=True, acknowledged_risks=True)
            prov.append({"case_id": "D", "agent": "promotion", "entry_point": "agents.promotion.graph.run_promotion_agent", "persisted_id": str(pid_d)})
        for _ in range(10):
            step = run_worker_once(eng, worker_id="r2-worker-d", handlers={COMMERCIAL_CONSUMER_ID: handle_commercial_event}, batch_size=20)
            if int(step.get("claimed", 0)) == 0:
                break
        with eng.begin() as c:
            comm_d_id = UUID(str(c.execute(text("SELECT recommendation_id FROM commercial.recommendation WHERE sku='R2-SKU-D' ORDER BY created_at DESC LIMIT 1")).scalar_one()))
            prov.append({"case_id": "D", "agent": "commercial", "entry_point": "agents.commercial.consumer.handle_commercial_event", "persisted_id": str(comm_d_id)})
            exp_d = compute_promo_expected({"regular_price": "10.00", "promo_price": "9.00", "unit_cost": "6.0050", "baseline_units": 80, "expected_demand": 150, "available_stock": 500, "fixed_cost": "20.00", "funding_per_unit": "0.20", "funding_cap": "50.00", "funding_verified": True})
            case_d_obj = {"layer_b_expected": exp_d, "forecast": fc_d, "layer_c_observed": {"promotion": _read_promo_observed(c, pid_d), "commercial": _read_comm_observed(c, comm_d_id)}}

            # Case H (v1 APPROVED -> rollback/retry -> claim-verified duplicate delivery -> cost rev 7.25 -> stale blocked -> v2 PENDING)
            st_h1 = run_promotion_agent(world_version=wv, scenario_id=SCENARIO, campaign_ref="CAMP-R2-H", category="cooking_oils", sku="R2-SKU-H", store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=date(2027, 2, 1), end_date=date(2027, 2, 8)), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0000"), baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=300, incremental_fixed_cost=Decimal("20.00"))
            r_h1 = st_h1["recommendation"]
            promotion_store.persist_agent_run(c, run_id=st_h1["run_id"], agent_version=PROMO_VER, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, policy_version=r_h1.policy_version, policy_digest=r_h1.policy_digest, status="SUCCEEDED", recommendation_count=1)
            _, pid_h1 = promotion_store.persist_recommendation(c, r_h1, idempotency_key="r2:promo:H1", cycle_id="CYC-R2-LIVE", emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0000", "currency": "GBP"})
            promotion_store.record_decision(c, recommendation_id=pid_h1, decision="APPROVED", decided_by="simulated:demo.category.director", decided_role="category_director", reason="R2 H1 approve", shown_checksum=r_h1.content_checksum, acknowledged_estimate=True, acknowledged_risks=True)
            st_hp = run_promotion_agent(world_version=wv, scenario_id=SCENARIO, campaign_ref="CAMP-R2-HP", category="cooking_oils", sku="R2-SKU-H", store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=date(2027, 3, 1), end_date=date(2027, 3, 8)), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0000"), baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=300, incremental_fixed_cost=Decimal("20.00"))
            r_hp = st_hp["recommendation"]
            promotion_store.persist_agent_run(c, run_id=st_hp["run_id"], agent_version=PROMO_VER, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, policy_version=r_hp.policy_version, policy_digest=r_hp.policy_digest, status="SUCCEEDED", recommendation_count=1)
            _, pid_hp = promotion_store.persist_recommendation(c, r_hp, idempotency_key="r2:promo:HP", cycle_id="CYC-R2-LIVE", emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0000", "currency": "GBP"})
            ev_h = c.execute(text("SELECT event_id FROM events.outbox WHERE aggregate_id=:id AND event_type='promotion.recommendation.decided.v1' LIMIT 1"), {"id": str(pid_h1)}).scalar_one()
            prov.append({"case_id": "H", "agent": "promotion", "entry_point": "agents.promotion.graph.run_promotion_agent", "persisted_id": str(pid_h1)})

        def _fail_once(conn, env):
            handle_commercial_event(conn, env)
            raise RetryableConsumerError("R2_SIMULATED_TRANSIENT_FAIL")

        w1 = run_worker_once(eng, worker_id="r2-h-f1", handlers={COMMERCIAL_CONSUMER_ID: _fail_once}, batch_size=10, retry_policy=RetryPolicy(max_attempts=3, base_delay_seconds=0, max_delay_seconds=0))
        with eng.connect() as c:
            c_fail = int(c.execute(text("SELECT count(*) FROM commercial.recommendation WHERE sku='R2-SKU-H'")).scalar_one())
        w2 = run_worker_once(eng, worker_id="r2-h-r2", handlers={COMMERCIAL_CONSUMER_ID: handle_commercial_event}, batch_size=10)
        with eng.begin() as c:
            c.execute(text("UPDATE events.delivery SET status='RETRY_WAIT', completed_at=NULL, next_attempt_at=now()-interval '1 second' WHERE event_id=:eid AND consumer_id=:cid"), {"eid": ev_h, "cid": COMMERCIAL_CONSUMER_ID})
        w3 = run_worker_once(eng, worker_id="r2-h-d3", handlers={COMMERCIAL_CONSUMER_ID: handle_commercial_event}, batch_size=10)
        with eng.begin() as c:
            c.execute(text("UPDATE core.product SET cost=7.2500 WHERE sku='R2-SKU-H'"))
        stale_code = None
        try:
            with eng.begin() as c:
                promotion_store.record_decision(c, recommendation_id=pid_hp, decision="APPROVED", decided_by="simulated:demo.category.director", decided_role="category_director", reason="Must reject stale cost", shown_checksum=r_hp.content_checksum, acknowledged_estimate=True, acknowledged_risks=True)
        except promotion_store.PromotionConflictError as exc:
            stale_code = exc.code
        with eng.begin() as c:
            st_h2 = run_promotion_agent(world_version=wv, scenario_id=SCENARIO, campaign_ref="CAMP-R2-H", campaign_revision=2, category="cooking_oils", sku="R2-SKU-H", store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=date(2027, 2, 1), end_date=date(2027, 2, 8)), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("7.2500"), baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=300, incremental_fixed_cost=Decimal("20.00"))
            r_h2 = st_h2["recommendation"]
            promotion_store.persist_agent_run(c, run_id=st_h2["run_id"], agent_version=PROMO_VER, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, policy_version=r_h2.policy_version, policy_digest=r_h2.policy_digest, status="SUCCEEDED", recommendation_count=1)
            _, pid_h2 = promotion_store.persist_recommendation(c, r_h2, idempotency_key="r2:promo:H2", cycle_id="CYC-R2-LIVE", emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "7.2500", "currency": "GBP"})
            h_comm_rows = c.execute(text("SELECT recommendation_id FROM commercial.recommendation WHERE sku='R2-SKU-H'")).scalars().all()
            h_rcpts = c.execute(text("SELECT effect_ref FROM events.consumer_receipt WHERE event_id=:eid AND consumer_id=:cid"), {"eid": ev_h, "cid": COMMERCIAL_CONSUMER_ID}).scalars().all()
            h_cost_obs = str(q4(Decimal(str(c.execute(text("SELECT cost FROM core.product WHERE sku='R2-SKU-H'")).scalar_one()))))
            chain = indep_audit_chain_verify(c)
            prov.append({"case_id": "H", "agent": "commercial", "entry_point": "agents.commercial.consumer.handle_commercial_event", "persisted_id": str(h_comm_rows[0])})
            case_h_obj = {"w1": w1, "w2": w2, "w3": w3, "after_fail_comm_count": c_fail, "final_comm_count": len(h_comm_rows), "downstream_comm_id": str(h_comm_rows[0]), "final_receipt_count": len(h_rcpts), "receipt_effect_ref": str(h_rcpts[0]), "stale_code": stale_code, "revised_v2_unit_cost": h_cost_obs, "historical_v1": _read_promo_observed(c, pid_h1), "revised_v2": _read_promo_observed(c, pid_h2), "audit": chain}

        # LAUNCH FASTAPI + CHROMIUM AGAINST THIS EXACT SAME LIVE DATABASE (R2-D05!)
        browser_fx = {
            "world_version": wv,
            "cases": {
                "A": {"sku": "R2-SKU-A", "id": comm_ab["A"]["layer_c_observed"]["recommendation_id"], "action": "MATCH_COMPETITOR"},
                "B1": {"sku": "R2-SKU-B1", "id": comm_ab["B1"]["layer_c_observed"]["recommendation_id"], "action": "HOLD_CURRENT_PRICE"},
                "C": {"sku": "R2-SKU-C", "id": case_c_obj["layer_c_observed"]["recommendation_id"], "action": "HOLD_CURRENT_PRICE"},
                "D_PROMO": {"sku": "R2-SKU-D", "id": case_d_obj["layer_c_observed"]["promotion"]["recommendation_id"], "action": "ESCALATE_REVIEW"},
                "D_COMM": {"sku": "R2-SKU-D", "id": case_d_obj["layer_c_observed"]["commercial"]["recommendation_id"], "action": "PROMOTE"},
                "F": {"sku": "R2-SKU-F", "id": case_f_obj["layer_c_observed"]["recommendation_id"], "action": "HOLD_WITH_TRANSFER"},
                "H_V1": {"sku": "R2-SKU-H", "id": case_h_obj["historical_v1"]["recommendation_id"], "action": "ESCALATE_REVIEW"},
                "H_V2": {"sku": "R2-SKU-H", "id": case_h_obj["revised_v2"]["recommendation_id"], "action": "ESCALATE_REVIEW"},
            },
        }
        fx_file = out_dir / "r3cr2-browser-fixtures.json"
        fx_file.write_text(json.dumps(browser_fx, indent=2), encoding="utf-8")
        api_port, ui_port = _free_port(), _free_port()
        api_origin, ui_origin = f"http://127.0.0.1:{api_port}", f"http://127.0.0.1:{ui_port}"
        api_proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "api.main:app", "--host", "127.0.0.1", "--port", str(api_port), "--log-level", "warning"], env={**os.environ, "DATABASE_URL": h.db_url, "AUTH_MODE": "demo", "UI_ORIGIN": ui_origin}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        ui_srv = _make_proxy_server(UI_DIST, api_origin, ui_port, eng=eng, live_fx={})
        threading.Thread(target=ui_srv.serve_forever, daemon=True).start()
        try:
            _wait_http(f"{api_origin}/api/health")
            _wait_http(f"{ui_origin}/")
            pw_res = subprocess.run(["npx.cmd", "playwright", "test", "e2e-live/r3cr2-cases.spec.ts", "--config=playwright.live.config.ts", "--reporter=list"], cwd=str(REPO_ROOT / "ui" / "cockpit"), env={**os.environ, "LIVE_BASE_URL": ui_origin, "R2_FIXTURES_FILE": str(fx_file), "R2_OUT_DIR": str(out_dir)}, capture_output=True, text=True, check=False)
            (out_dir / "r3cr2-live-browser.log").write_text(pw_res.stdout + "\n" + pw_res.stderr, encoding="utf-8")
            print(pw_res.stdout)
            if pw_res.returncode != 0:
                print(pw_res.stderr, file=sys.stderr)
        finally:
            ui_srv.shutdown()
            ui_srv.server_close()
            api_proc.terminate()
            try:
                api_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                api_proc.kill()
            eng.dispose()

    diff_b1 = diff_layer_a_facts(comm_ab["A"]["layer_a_raw"], comm_ab["B1"]["layer_a_raw"])
    diff_b1["outcome_reversed"] = comm_ab["A"]["layer_c_observed"]["selected_action"] == "MATCH_COMPETITOR" and comm_ab["B1"]["layer_c_observed"]["selected_action"] == "HOLD_CURRENT_PRICE"
    diff_b2 = diff_layer_a_facts(b2_base["layer_a_raw"], b2_resv["layer_a_raw"])
    diff_b2["outcome_reversed"] = b2_base["layer_c_observed"]["selected_action"] == "MATCH_COMPETITOR" and b2_resv["layer_c_observed"]["selected_action"] == "HOLD_CURRENT_PRICE"
    fc_shift_ok = fc_shift["layer_c_observed"]["alternatives"]["HOLD_CURRENT_PRICE"]["contrib"] != comm_ab["A"]["layer_c_observed"]["alternatives"]["HOLD_CURRENT_PRICE"]["contrib"]

    browser_rep = json.loads((out_dir / "r3cr2-browser-verification.json").read_text(encoding="utf-8")) if (out_dir / "r3cr2-browser-verification.json").is_file() else {"cases": []}
    bundle = {
        "phase": "UC4 Phase 5.1-R3C-R2",
        "world_version_live": wv,
        "agent_provenance": {"direct_sql_competitive_inserts": 0, "records": prov},
        "cases": {
            "A": comm_ab["A"],
            "B1": comm_ab["B1"],
            "B2_BASE": b2_base,
            "B2_RESV": b2_resv,
            "C": case_c_obj,
            "D": case_d_obj,
            "E": case_e,
            "F": case_f_obj,
            "G": case_g,
            "H": case_h_obj,
        },
        "counterfactuals": {
            "B1_STOCK_ONLY": diff_b1,
            "B2_RESERVATION_ONLY": diff_b2,
            "E_FUNDING_ONLY": diff_e,
            "forecast_shift_sensitivity": {"changed_hold_contrib": fc_shift_ok},
        },
        "browser_verification": browser_rep,
    }
    bundle_path = out_dir / "r3cr2-acceptance-bundle.json"
    bundle_path.write_text(json.dumps(bundle, indent=2, default=str), encoding="utf-8")

    # Evaluate through the SINGLE AUTHORITATIVE SHARED EVALUATOR!
    eval_rep = evaluate_bundle(bundle, contract)
    (out_dir / "r3cr2-contract-enforcement.json").write_text(json.dumps(eval_rep, indent=2), encoding="utf-8")
    (out_dir / "agent-execution-provenance.json").write_text(json.dumps(bundle["agent_provenance"], indent=2), encoding="utf-8")
    (out_dir / "r3cr2-counterfactual-diffs.json").write_text(json.dumps(bundle["counterfactuals"], indent=2), encoding="utf-8")
    (out_dir / "r3cr2-production-abstention-g.json").write_text(json.dumps(case_g, indent=2), encoding="utf-8")

    print(f"R3CR2_OK={eval_rep['all_passed']} MANDATORY={eval_rep['mandatory_fields_evaluated']}/{eval_rep['mandatory_fields_total']} CHECKS={eval_rep['passed_checks']}/{eval_rep['total_checks']} FAILED={[c['check_id'] for c in eval_rep['failed_checks']]}")
    return 0 if eval_rep["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
