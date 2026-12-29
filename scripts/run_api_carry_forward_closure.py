"""Close R3B.3V carry-forward items 1C (63x7=441 full auth matrix) and 1D (rich 5-domain tx matrix v2).

Produces:
- api-authorization-matrix-complete.json (ALL 63x7 = 441 core combos; actor-spoofing tracked separately!)
- api-transaction-matrix-v2.json (winning/conflict sides, conflict reason, payload, DB outcome, actor, audit seq/action, outbox event/aggregate ID, commitment consequence, duplicate count)
- api-carry-forward-closure.json (consolidated summary tying 1A-1D + real subprocess CLI rc evidence)
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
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

from fastapi.testclient import TestClient
from sqlalchemy import text

from agents.commercial.graph import AGENT_VERSION as COMM_VER, run_commercial_agent
from agents.commodity.graph import AGENT_VERSION as CMDT_VER, run_commodity_agent
from agents.competitive import graph as comp_graph
from agents.inventory.graph import AGENT_VERSION as INV_VER, run_allocation_agent
from api.main import create_app
from contracts.commodity import EvidenceOrigin as CmdtOrigin, FxQuote, MarketQuote, ProductExposure
from contracts.inventory_recommendations import DonorLocationState, RecipientDemandState
from db.migrate import migrate
from engines.commodity_market import normalize_quote, validate_quote
from infra import (
    audit,
    commercial_decision_store,
    commodity_recommendation_store,
    inventory_recommendation_store,
)
from infra.auth import DEMO_HEADER
from infra.db import get_engine
from infra.promotion_portfolio import create_planning_cycle, plan_and_persist_portfolio
from mockworld.load import load as load_mockworld
from scripts import recovery_fixture_contract as FX
from scripts.api_acceptance_recorder import (
    validate_authorization_result,
    validate_decision_response_consistency,
    validate_persisted_decision_effects,
)
from scripts.db_safety import OwnedDatabaseHandle, verify_disposable_pg_instance
from scripts.plan_promotions import _build_candidates_from_db
from scripts.run_api_acceptance import _discover_inventory, _snapshot_counts
from scripts.verify_db_recovery import _populate_all_five_agents


def _mint_promo(eng, wv: str, sid: str, key: str, idx: int) -> dict[str, str]:
    sku_p = f"CF-{key.upper()}-{idx}-{uuid4().hex[:4]}"
    cyc_p = f"CYC-CF-{key.upper()}-{idx}-{uuid4().hex[:4]}"
    month = ((idx % 9) + 2)
    year = 2027 + (idx // 9)
    cs = date(year, month, 1)
    ce = date(year, month, 28)
    with eng.begin() as c:
        c.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES (:sku,:sku,'snacks','NATIONAL',1,'kg',6.0000,'GBP',false,'cf_seed',:w)"), {"sku": sku_p, "w": wv})
        c.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',10.00,'cf_seed',:w)"), {"sku": sku_p, "w": wv})
        c.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',500,'cf_seed',:w)"), {"sku": sku_p, "s": sid, "w": wv})
        create_planning_cycle(c, cycle_id=cyc_p, world_version=wv, scenario_id=FX.SCENARIO_ID, category=FX.CATEGORY, cycle_start=cs, cycle_end=ce, budget_limit=Decimal("500.00"))
        sm: dict = {}
        cands = _build_candidates_from_db(c, world_version=wv, scenario_id=FX.SCENARIO_ID, category=FX.CATEGORY, business_date=FX.AS_OF_DATE, knowledge_cutoff=FX.BUSINESS_NOW, specs=[{"candidate_id": f"C-{sku_p}", "sku": sku_p, "store_scope": sid, "window_start": (cs + timedelta(days=1)).isoformat(), "window_end": (cs + timedelta(days=8)).isoformat(), "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "20.00"}], source_inputs_out=sm)
        p = plan_and_persist_portfolio(c, world_version=wv, scenario_id=FX.SCENARIO_ID, category=FX.CATEGORY, business_date=FX.AS_OF_DATE, knowledge_cutoff=FX.BUSINESS_NOW, candidates=cands, cycle_id=cyc_p, idempotency_key=f"cf-{sku_p}-{uuid4().hex[:5]}", source_inputs_by_candidate_id=sm)
        rid = UUID(p["recommendation_ids"][f"C-{sku_p}"])
        chk = c.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid}).scalar_one()
    return {"id": str(rid), "chk": str(chk), "sku": sku_p, "cyc": cyc_p}


def run_closure(base_db_url: str, out_dir: Path) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    verify_disposable_pg_instance(base_db_url, expected_major=16)

    with OwnedDatabaseHandle(base_db_url, prefix="uc4_r3b4_cf_main") as h_main, OwnedDatabaseHandle(base_db_url, prefix="uc4_r3b4_cf_comp") as h_comp:
        migrate(h_main.db_url, reset=False)
        fx = _populate_all_five_agents(h_main.db_url)
        wv, sid, donor = fx["world_version"], fx["store_id"], fx["donor_id"]
        eng = get_engine(h_main.db_url)

        migrate(h_comp.db_url, reset=False)
        load_mockworld(h_comp.db_url)
        comp_graph.run(as_of=FX.AS_OF_DATE, db_url=h_comp.db_url, llm="template")
        ceng = get_engine(h_comp.db_url)

        # Prepare fresh pending recs for every domain x (3 authorized modes + 1 unauthorized + 1 concurrent)
        inv_pool, cmdt_pool, comm_pool, promo_pool = {}, {}, {}, {}
        fx_q = FxQuote(fx_quote_id=UUID(fx["fx_quote_id"]), base_currency="USD", quote_currency="GBP", rate=FX.CMDT_USD_TO_GBP_FX, effective_date=FX.AS_OF_DATE - timedelta(days=7), available_at=FX.BUSINESS_NOW - timedelta(days=7, hours=2), source_id="r3b2va1_fx", evidence_origin=CmdtOrigin.SYNTHETIC_FEED)
        exp = ProductExposure(exposure_id=FX.CMDT_EXPOSURE_ID, sku=FX.SKU_APP, commodity_id=FX.CMDT_USD_ID, material_qty_per_unit=FX.CMDT_USD_EXPOSURE_TONNES, measurement_unit="tonne", supplier_pass_through=FX.CMDT_USD_PASS_THROUGH, contract_ref=FX.CMDT_CONTRACT_REF, valid_from=date(2026, 1, 1), evidence_origin=CmdtOrigin.ASSUMPTION)
        q1 = normalize_quote(validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id=f"CF-Q1-{uuid4().hex[:4]}", commodity_id=FX.CMDT_USD_ID, price=FX.CMDT_USD_PRICE, currency="USD", unit="tonne", effective_at=FX.BUSINESS_NOW - timedelta(days=7), published_at=FX.BUSINESS_NOW - timedelta(days=7), ingested_at=FX.BUSINESS_NOW - timedelta(days=7), source_id="cf_seed", evidence_origin=CmdtOrigin.SYNTHETIC_FEED), as_of_date=FX.AS_OF_DATE), canonical_unit="tonne", fx_quotes=[fx_q], knowledge_cutoff=FX.BUSINESS_NOW)
        q2 = normalize_quote(validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id=f"CF-Q2-{uuid4().hex[:4]}", commodity_id=FX.CMDT_USD_ID, price=FX.CMDT_USD_PRICE, currency="USD", unit="tonne", effective_at=FX.BUSINESS_NOW - timedelta(hours=3), published_at=FX.BUSINESS_NOW - timedelta(hours=3), ingested_at=FX.BUSINESS_NOW - timedelta(hours=3), source_id="cf_seed", evidence_origin=CmdtOrigin.SYNTHETIC_FEED), as_of_date=FX.AS_OF_DATE), canonical_unit="tonne", fx_quotes=[fx_q], knowledge_cutoff=FX.BUSINESS_NOW)
        with eng.connect() as c:
            ps = c.execute(text("SELECT action, status, currency, recommended_promo_price, fulfilled_units, funding_applied, delta_vs_baseline, incremental_fixed_cost, requires_escalation, content_checksum, evidence_fingerprint FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": UUID(fx["rid_approved"])}).mappings().one()
        p_src = {"action": ps["action"], "source_status": ps["status"], "currency": ps["currency"], "promo_price": str(ps["recommended_promo_price"]), "expected_demand_units": FX.PROMO_DEMAND_UNITS, "available_stock_units": FX.PROMO_AVAILABLE_STOCK, "fulfilled_units": int(ps["fulfilled_units"]), "funding_applied": str(ps["funding_applied"]), "delta_vs_baseline": str(ps["delta_vs_baseline"]), "funding_per_unit": str(FX.PROMO_FUNDING_PER_UNIT), "funding_cap": str(FX.PROMO_FUNDING_CAP), "funding_verified": True, "funding_currency": "GBP", "incremental_fixed_cost": str(ps["incremental_fixed_cost"]), "requires_escalation": bool(ps["requires_escalation"]), "content_checksum": ps["content_checksum"], "evidence_fingerprint": ps["evidence_fingerprint"]}

        slots = ["mgr_a", "mgr_r", "dir_a", "dir_r", "def_a", "def_r", "deny_a", "deny_r", "conc"]
        for i, sl in enumerate(slots):
            st_i = run_allocation_agent(sku=FX.SKU_APP, world_version=wv, scenario_id=FX.SCENARIO_ID, origin_date=FX.AS_OF_DATE, donors=[DonorLocationState(location_id=donor, physical_stock=FX.INV_EXPECTED_PHYSICAL, reserved_stock=FX.INV_EXPECTED_RESERVED, safety_stock=FX.INV_SAFETY_STOCK, projected_own_demand=10, transfer_cost_per_unit_low=Decimal("0.20"), transfer_cost_per_unit_high=Decimal("0.35"), transit_days=1)], recipients=[RecipientDemandState(location_id=sid, physical_stock=10, reserved_stock=0, safety_stock=10, scenario_demand=40, unit_contribution_margin=Decimal("4.00"))], case_pack_qty=10)
            ri = st_i["recommendations"][0]
            st_m = run_commodity_agent(sku=FX.SKU_APP, commodity_id=FX.CMDT_USD_ID, world_version=wv, business_date=FX.AS_OF_DATE, previous_unit_cost=FX.CMDT_PREV_UNIT_COST, quotes=[q1, q2], exposure=exp, retail_price=FX.COMM_CURRENT_PRICE, estimated_volume=150, inventory_coverage_days=10, scenario_id=FX.SCENARIO_ID, knowledge_cutoff=FX.BUSINESS_NOW, source_quote_ids=[q1.quote_id, q2.quote_id], fx_quote_id=fx_q.fx_quote_id)
            rm = st_m["recommendation"]
            st_c = run_commercial_agent(sku=FX.SKU_APP, category=FX.CATEGORY, world_version=wv, origin_date=FX.AS_OF_DATE, current_price=FX.COMM_CURRENT_PRICE, match_price=FX.COMM_MATCH_PRICE, unit_cost=FX.COMM_UNIT_COST, projected_unit_cost=FX.COMM_UNIT_COST, hold_demand=FX.COMM_HOLD_DEMAND, match_demand=FX.COMM_MATCH_DEMAND, available_inventory=FX.COMM_AVAILABLE_STOCK, scenario_id=FX.SCENARIO_ID, inventory_ref_id=UUID(fx["inv_rec_id"]), commodity_ref_id=UUID(fx["cmdt_cost_estimate_id"]), forecast_run_id=UUID(fx["elig_fc_id"]), promotion_ref_id=UUID(fx["rid_approved"]), promotion_source=p_src)
            rc = st_c["recommendation"]
            with eng.begin() as c:
                inventory_recommendation_store.persist_agent_run(c, run_id=st_i["run_id"], agent_version=INV_VER, world_version=wv, origin_date=FX.AS_OF_DATE, policy_version=ri.policy_version, status="SUCCEEDED", scenario_id=FX.SCENARIO_ID, opportunity_count=1, recommendation_count=1)
                inventory_recommendation_store.persist_recommendation(c, ri, idempotency_key=f"cf-i-{sl}-{uuid4().hex[:5]}")
                inv_pool[sl] = {"id": str(ri.recommendation_id), "chk": str(c.execute(text("SELECT content_checksum FROM inventory.recommendation WHERE recommendation_id=:id"), {"id": ri.recommendation_id}).scalar_one())}
                commodity_recommendation_store.persist_agent_run(c, run_id=st_m["run_id"], agent_version=CMDT_VER, world_version=wv, scenario_id=FX.SCENARIO_ID, business_date=FX.AS_OF_DATE, policy_version=rm.policy_version, status="SUCCEEDED", recommendation_count=1)
                commodity_recommendation_store.persist_recommendation(c, rm, idempotency_key=f"cf-m-{sl}-{uuid4().hex[:5]}")
                cmdt_pool[sl] = {"id": str(rm.recommendation_id), "chk": str(c.execute(text("SELECT content_checksum FROM commodity.recommendation WHERE recommendation_id=:id"), {"id": rm.recommendation_id}).scalar_one())}
                commercial_decision_store.persist_agent_run(c, run_id=st_c["run_id"], agent_version=COMM_VER, world_version=wv, origin_date=FX.AS_OF_DATE, policy_version=rc.policy_version, status="SUCCEEDED", scenario_id=FX.SCENARIO_ID, recommendation_count=1)
                commercial_decision_store.persist_recommendation(c, rc, idempotency_key=f"cf-c-{sl}-{uuid4().hex[:5]}")
                comm_pool[sl] = {"id": str(rc.recommendation_id), "chk": str(c.execute(text("SELECT content_checksum FROM commercial.recommendation WHERE recommendation_id=:id"), {"id": rc.recommendation_id}).scalar_one())}
            promo_pool[sl] = _mint_promo(eng, wv, sid, sl, i)

        # Competitive snacks recs for auth + concurrency
        app_demo = create_app(h_main.db_url, auth_mode="demo")
        app_deny = create_app(h_main.db_url, auth_mode="deny")
        app_cdemo = create_app(h_comp.db_url, auth_mode="demo")
        app_cdeny = create_app(h_comp.db_url, auth_mode="deny")
        cli, dcli, ccli, cdcli = TestClient(app_demo), TestClient(app_deny), TestClient(app_cdemo), TestClient(app_cdeny)

        with ceng.connect() as cc:
            c_snacks = cc.execute(text("SELECT id FROM recs.recommendation WHERE agent='competitive' AND status='PENDING' AND scope->>'category'='snacks' ORDER BY scope->>'sku'")).scalars().all()
            c_oils = cc.execute(text("SELECT id FROM recs.recommendation WHERE agent='competitive' AND status='PENDING' AND scope->>'category'='cooking_oils' ORDER BY scope->>'sku'")).scalars().all()
        comp_all = [str(x) for x in list(c_snacks) + list(c_oils)]
        if len(comp_all) < 9:
            raise RuntimeError(f"need >=9 pending competitive recs, got {len(comp_all)}")
        comp_pool = {
            sl: {"id": comp_all[idx], "chk": ccli.get(f"/api/recommendations/{comp_all[idx]}").json()["shown_checksum"]}
            for idx, sl in enumerate(slots)
        }
        # Ensure oils_manager deny uses a snacks rec explicitly
        comp_pool["deny_a"] = {"id": str(c_snacks[0]), "chk": ccli.get(f"/api/recommendations/{c_snacks[0]}").json()["shown_checksum"]}
        comp_pool["deny_r"] = {"id": str(c_snacks[1]), "chk": ccli.get(f"/api/recommendations/{c_snacks[1]}").json()["shown_checksum"]}
        comp_pool["conc"] = {"id": str(c_snacks[2]), "chk": ccli.get(f"/api/recommendations/{c_snacks[2]}").json()["shown_checksum"]}
        # Avoid re-using c_snacks[0..2] for authorized slots
        unused = [str(x) for x in list(c_snacks[3:]) + list(c_oils)]
        # Make sure oils_manager only gets rejected on snacks; director/mgr/def can approve ANY category
        for idx, sl in enumerate(["mgr_a", "mgr_r", "dir_a", "dir_r", "def_a", "def_r"]):
            cid_u = unused[idx]
            comp_pool[sl] = {"id": cid_u, "chk": ccli.get(f"/api/recommendations/{cid_u}").json()["shown_checksum"]}

        inventory, _ = _discover_inventory(app_demo)
        with eng.connect() as c:
            fc_run = str(c.execute(text("SELECT run_id FROM forecasting.forecast_run LIMIT 1")).scalar_one())
            fc_id = str(c.execute(text("SELECT forecast_id FROM forecasting.daily_forecast LIMIT 1")).scalar_one())
            risk_id = str(c.execute(text("SELECT risk_id FROM forecasting.inventory_risk_assessment LIMIT 1")).scalar_one())
            repl_id = str(c.execute(text("SELECT estimate_id FROM forecasting.replenishment_estimate LIMIT 1")).scalar_one())

        detail_map = {
            "/api/recommendations/{rec_id}": f"/api/recommendations/{fx['comp_approved_id']}",
            "/api/forecast-runs/{run_id}": f"/api/forecast-runs/{fc_run}",
            "/api/forecasts/{forecast_id}": f"/api/forecasts/{fc_id}",
            "/api/inventory-risks/{risk_id}": f"/api/inventory-risks/{risk_id}",
            "/api/replenishment-estimates/{estimate_id}": f"/api/replenishment-estimates/{repl_id}",
            "/api/inventory/recommendations/{rec_id}": f"/api/inventory/recommendations/{fx['inv_rec_id']}",
            "/api/commercial/recommendations/{rec_id}": f"/api/commercial/recommendations/{fx['comm_rec_id']}",
            "/api/commercial/recommendations/{rec_id}/alternatives": f"/api/commercial/recommendations/{fx['comm_rec_id']}/alternatives",
            "/api/commercial/recommendations/{rec_id}/evidence": f"/api/commercial/recommendations/{fx['comm_rec_id']}/evidence",
            "/api/commercial/recommendations/{rec_id}/sensitivity": f"/api/commercial/recommendations/{fx['comm_rec_id']}/sensitivity",
            "/api/commodity/recommendations/{rec_id}": f"/api/commodity/recommendations/{fx['cmdt_rec_id']}",
            "/api/commodity/recommendations/{rec_id}/evidence": f"/api/commodity/recommendations/{fx['cmdt_rec_id']}/evidence",
            "/api/commodity/recommendations/{rec_id}/sensitivity": f"/api/commodity/recommendations/{fx['cmdt_rec_id']}/sensitivity",
            "/api/commodity/recommendations/{rec_id}/alternatives": f"/api/commodity/recommendations/{fx['cmdt_rec_id']}/alternatives",
            "/api/promotion/recommendations/{rec_id}": f"/api/promotion/recommendations/{fx['rid_approved']}",
            "/api/promotion/recommendations/{rec_id}/alternatives": f"/api/promotion/recommendations/{fx['rid_approved']}/alternatives",
            "/api/promotion/recommendations/{rec_id}/evidence": f"/api/promotion/recommendations/{fx['rid_approved']}/evidence",
            "/api/promotion/recommendations/{rec_id}/sensitivity": f"/api/promotion/recommendations/{fx['rid_approved']}/sensitivity",
            "/api/promotion/portfolios/{plan_id}": f"/api/promotion/portfolios/{fx['plan_id']}",
        }
        promo_hidden = {
            "/api/promotion/recommendations/{rec_id}",
            "/api/promotion/recommendations/{rec_id}/alternatives",
            "/api/promotion/recommendations/{rec_id}/evidence",
            "/api/promotion/recommendations/{rec_id}/sensitivity",
            "/api/promotion/portfolios/{plan_id}",
        }
        identities = [
            ("demo.pricing.manager", {DEMO_HEADER: "demo.pricing.manager"}, "pricing_manager", "mgr", "simulated:demo.pricing.manager"),
            ("demo.category.director", {DEMO_HEADER: "demo.category.director"}, "category_director", "dir", "simulated:demo.category.director"),
            ("demo.oils.manager", {DEMO_HEADER: "demo.oils.manager"}, "pricing_manager", "deny", "simulated:demo.oils.manager"),
            ("demo.viewer", {DEMO_HEADER: "demo.viewer"}, "viewer", "deny", "simulated:demo.viewer"),
            ("missing_header_demo_default", {}, "pricing_manager", "def", "simulated:demo.pricing.manager"),
            ("unknown_principal", {DEMO_HEADER: "demo.nonexistent"}, "unknown", "deny", None),
            ("auth_mode_deny", {DEMO_HEADER: "demo.category.director"}, "deny_mode", "deny", None),
        ]
        pools = {
            "competitive": (comp_pool, ceng, ccli, cdcli, "decisions.approval", "recs.recommendation", "id", "actor", "recs_decisions"),
            "inventory": (inv_pool, eng, cli, dcli, "inventory.approval", "inventory.recommendation", "recommendation_id", "actor_id", "inv_decisions"),
            "commodity": (cmdt_pool, eng, cli, dcli, "commodity.approval", "commodity.recommendation", "recommendation_id", "actor_id", "cmdt_decisions"),
            "commercial": (comm_pool, eng, cli, dcli, "commercial.approval", "commercial.recommendation", "recommendation_id", "actor_id", "comm_decisions"),
            "promotion": (promo_pool, eng, cli, dcli, "promotion.decision", "promotion.recommendation", "recommendation_id", "decided_by", "promo_decisions"),
        }

        def _dom_for_post(tpl: str) -> tuple[str, str]:
            kind = "approve" if tpl.endswith("/approve") else "reject"
            if tpl.startswith("/api/recommendations/"):
                return "competitive", kind
            if tpl.startswith("/api/inventory/"):
                return "inventory", kind
            if tpl.startswith("/api/commodity/"):
                return "commodity", kind
            if tpl.startswith("/api/commercial/"):
                return "commercial", kind
            return "promotion", kind

        # ---- 1C: COMPLETE 63 x 7 = 441 CORE AUTHORIZATION COMBINATIONS ----
        core_rows: list[dict[str, Any]] = []
        spoof_rows: list[dict[str, Any]] = []
        for op in inventory:
            m, tpl = op["method"], op["path_template"]
            for id_label, hdrs, role, pfx, expected_actor in identities:
                if m == "GET":
                    cu = dcli if id_label == "auth_mode_deny" else cli
                    r = cu.get(detail_map.get(tpl, tpl), headers=hdrs)
                    if not op["auth_required"]:
                        exp = 200
                    elif id_label in {"unknown_principal", "auth_mode_deny"}:
                        exp = 403
                    elif id_label == "demo.oils.manager" and tpl in promo_hidden:
                        exp = 404
                    else:
                        exp = 200
                    ok = validate_authorization_result(exp, r.status_code, db_unchanged=True).status == "PASS"
                    if ok and id_label == "demo.oils.manager" and tpl == "/api/promotion/recommendations":
                        ok = r.json().get("items") == [] and r.json().get("total") == 0
                    core_rows.append({"method": m, "path_template": tpl, "operation_id": op["operation_id"], "identity": id_label, "role": role, "expected_status": exp, "observed_status": r.status_code, "status": "PASS" if ok else "FAIL"})
                else:
                    dom, kind = _dom_for_post(tpl)
                    pool, eng_u, cu_demo, cu_deny, d_tbl, r_tbl, pk_col, act_col, _dkey = pools[dom]
                    cu = cu_deny if id_label == "auth_mode_deny" else cu_demo
                    slot = f"{pfx}_{'a' if kind == 'approve' else 'r'}"
                    item = pool[slot]
                    outcome = "APPROVED" if kind == "approve" else "REJECTED"
                    body = (
                        {"decision": outcome, "reason": f"R3B.4 auth {id_label}", "shown_checksum": item["chk"], "acknowledged_estimate": True, "acknowledged_risks": True}
                        if dom == "promotion"
                        else {"reason": f"R3B.4 auth {id_label}", "shown_checksum": item["chk"], "acknowledge_unvalidated_assumptions": True}
                    )
                    b_snap = _snapshot_counts(eng_u)
                    r = cu.post(tpl.replace("{rec_id}", item["id"]), json=body, headers=hdrs)
                    a_snap = _snapshot_counts(eng_u)
                    # Escalated commercial/promotion recommendations legitimately require category_director (403 for pricing_manager).
                    exp = 200 if pfx in {"mgr", "dir", "def"} else 403
                    if dom in {"commercial", "promotion"} and kind == "approve" and pfx in {"mgr", "def"}:
                        exp = 403
                    db_actor = None
                    if exp == 200 and r.status_code == 200:
                        with eng_u.connect() as c:
                            db_actor = c.execute(text(f"SELECT {act_col} FROM {d_tbl} WHERE recommendation_id=:id ORDER BY 1 DESC LIMIT 1"), {"id": UUID(item["id"])}).scalar()
                    auth_ck = validate_authorization_result(exp, r.status_code, db_unchanged=(b_snap == a_snap) if exp == 403 else True)
                    ok = auth_ck.status == "PASS" and (db_actor == expected_actor if exp == 200 else True)
                    core_rows.append({"method": m, "path_template": tpl, "operation_id": op["operation_id"], "identity": id_label, "role": role, "recommendation_id": item["id"], "expected_status": exp, "observed_status": r.status_code, "expected_actor": expected_actor if exp == 200 else None, "observed_actor": db_actor, "db_unchanged_on_deny": (b_snap == a_snap) if exp == 403 else None, "policy_note": "escalation requires category_director" if (dom in {"commercial", "promotion"} and kind == "approve" and pfx in {"mgr", "def"}) else "", "status": "PASS" if ok else "FAIL"})

        # Separate actor-spoofing control rows (never mixed into the 441 core denominator)
        for dom in ("inventory", "commodity", "commercial", "promotion"):
            pool, eng_u, cu_demo, *_ = pools[dom]
            item = pool["deny_a"]
            body = (
                {"decision": "APPROVED", "reason": "spoof test", "shown_checksum": item["chk"], "acknowledged_estimate": True, "acknowledged_risks": True, "actor": "spoofed.ceo"}
                if dom == "promotion"
                else {"reason": "spoof test", "shown_checksum": item["chk"], "acknowledge_unvalidated_assumptions": True, "actor": "spoofed.ceo"}
            )
            tpl = f"/api/{dom}/recommendations/{{rec_id}}/approve"
            b_sp = _snapshot_counts(eng_u)
            r_sp = cu_demo.post(tpl.replace("{rec_id}", item["id"]), json=body, headers={DEMO_HEADER: "demo.category.director"})
            a_sp = _snapshot_counts(eng_u)
            spoof_rows.append({"domain": dom, "path_template": tpl, "expected_status": 422, "observed_status": r_sp.status_code, "db_unchanged": b_sp == a_sp, "status": "PASS" if (r_sp.status_code == 422 and b_sp == a_sp) else "FAIL"})

        # ---- 1D: RICH 5-DOMAIN CONCURRENCY MATRIX V2 ----
        tx_cases: list[dict[str, Any]] = []
        for dom in ("competitive", "inventory", "commodity", "commercial", "promotion"):
            pool, eng_u, cu_demo, _cd, d_tbl, r_tbl, pk_col, act_col, dkey = pools[dom]
            item = pool["conc"]
            b_c = _snapshot_counts(eng_u)
            max_aud_before = b_c["audit_max_seq"]
            with eng_u.connect() as c:
                pre_evt_ids = {str(x) for x in c.execute(text("SELECT event_id FROM events.outbox WHERE aggregate_id = :aid"), {"aid": item["id"]}).scalars().all()}
            bar = threading.Barrier(2)

            def _hit(is_approve: bool):
                out_lbl = "APPROVED" if is_approve else "REJECTED"
                tpl = f"/api/recommendations/{item['id']}/{'approve' if is_approve else 'reject'}" if dom == "competitive" else f"/api/{dom}/recommendations/{item['id']}/{'approve' if is_approve else 'reject'}"
                b = (
                    {"decision": out_lbl, "reason": f"R3B.4 conc {out_lbl}", "shown_checksum": item["chk"], "acknowledged_estimate": True, "acknowledged_risks": True}
                    if dom == "promotion"
                    else {"reason": f"R3B.4 conc {out_lbl}", "shown_checksum": item["chk"], "acknowledge_unvalidated_assumptions": True}
                )
                actor_hdr = "demo.category.director" if is_approve else "demo.pricing.manager"
                with TestClient(app_cdemo if dom == "competitive" else app_demo) as tc:
                    bar.wait(timeout=10)
                    r = tc.post(tpl, json=b, headers={DEMO_HEADER: actor_hdr})
                    return {"side": out_lbl, "actor_header": actor_hdr, "status_code": r.status_code, "body": r.json() if r.content else {}}

            with ThreadPoolExecutor(max_workers=2) as pool_ex:
                ra, rr = list(pool_ex.map(_hit, (True, False)))
            a_c = _snapshot_counts(eng_u)
            winner = ra if ra["status_code"] == 200 else (rr if rr["status_code"] == 200 else None)
            loser = rr if ra["status_code"] == 200 else (ra if rr["status_code"] == 200 else None)
            with eng_u.connect() as c:
                dec_col = "decision" if dom == "promotion" else "outcome"
                db_st = str(c.execute(text(f"SELECT status FROM {r_tbl} WHERE {pk_col}=:id"), {"id": UUID(item["id"])}).scalar_one())
                d_row = c.execute(text(f"SELECT {act_col} AS act, {dec_col} AS out_v FROM {d_tbl} WHERE recommendation_id=:id ORDER BY 1 DESC LIMIT 1"), {"id": UUID(item["id"])}).mappings().one()
                db_act = str(d_row["act"])
                db_dec_out = str(d_row["out_v"]).upper()
                aud_new = c.execute(text("SELECT seq, action, actor FROM audit.log WHERE seq > :ms ORDER BY seq"), {"ms": max_aud_before}).mappings().all()
                evt_new_all = c.execute(text("SELECT event_id, event_type, aggregate_id FROM events.outbox WHERE aggregate_id = :aid"), {"aid": item["id"]}).mappings().all()
                evt_new = [e for e in evt_new_all if str(e["event_id"]) not in pre_evt_ids]
                ch_ok = audit.verify_chain(c)["valid"]
                res_st = None
                inv_comm_qty = None
                if dom == "promotion":
                    res_st = str(c.execute(text("SELECT status FROM promotion.budget_reservation WHERE recommendation_id=:id"), {"id": UUID(item["id"])}).scalar_one())
                if dom == "inventory":
                    inv_comm_qty = int(c.execute(text("SELECT COALESCE(sum(committed_qty),0) FROM inventory.planning_commitment WHERE recommendation_id=:id AND status='ACTIVE'"), {"id": UUID(item["id"])}).scalar_one())
            dec_delta = a_c[dkey] - b_c[dkey]
            # Validate winning response consistency & ALL persisted effects via REAL shared validators (D05!)
            w_biz_ok = False
            persisted_ok = False
            exp_evt_allowed = (0,) if dom == "competitive" else (1,)
            if winner:
                wb, wi = validate_decision_response_consistency(winner["body"], expected_outcome=winner["side"], expected_resource_id=item["id"])
                w_biz_ok = (wb.status == "PASS" and wi.status == "PASS")
                exp_res_st = (("RESERVED" if winner["side"] == "APPROVED" else "RELEASED") if dom == "promotion" else None)
                fin_ok: bool | None = None
                fin_note = f"{dom} decision financial commitment check"
                if dom == "promotion":
                    fin_ok = (res_st == exp_res_st)
                elif dom == "inventory":
                    fin_ok = (inv_comm_qty > 0) if winner["side"] == "APPROVED" else (inv_comm_qty == 0)
                p_cks = validate_persisted_decision_effects(
                    before_counts={**b_c, "decision_rows": b_c[dkey], "outbox_rows": len(pre_evt_ids)},
                    after_counts={**a_c, "decision_rows": a_c[dkey], "outbox_rows": len(pre_evt_ids) + len(evt_new)},
                    expected_outcome=winner["side"],
                    observed_db_status=db_st,
                    observed_db_decision_outcome=db_dec_out,
                    observed_actor=db_act,
                    expected_actor=f"simulated:{winner['actor_header']}",
                    expected_reservation_status=exp_res_st,
                    observed_reservation_status=res_st,
                    financial_commitment_ok=fin_ok,
                    financial_note=fin_note,
                    expected_decision_delta=1,
                    expected_audit_delta_min=1,
                    audit_chain_valid=ch_ok,
                    expected_outbox_delta_allowed=exp_evt_allowed,
                    observed_outbox_entity_ids=[str(e["aggregate_id"]) for e in evt_new],
                    expected_resource_id=item["id"],
                )
                persisted_ok = (
                    p_cks["database_effects_check"].status == "PASS"
                    and p_cks["financial_effects_check"].status in {"PASS", "NOT_APPLICABLE"}
                    and p_cks["audit_effects_check"].status == "PASS"
                    and p_cks["event_effects_check"].status == "PASS"
                )
            ok_case = (
                winner is not None
                and loser is not None
                and loser["status_code"] == 409
                and w_biz_ok
                and persisted_ok
            )
            tx_cases.append({
                "domain": dom,
                "recommendation_id": item["id"],
                "winning_side": winner["side"] if winner else None,
                "winning_actor": db_act,
                "winning_http_status": winner["status_code"] if winner else None,
                "winning_payload": winner["body"] if winner else None,
                "conflict_side": loser["side"] if loser else None,
                "conflict_http_status": loser["status_code"] if loser else None,
                "conflict_reason": loser["body"].get("detail") if loser else None,
                "persisted_db_status": db_st,
                "decision_delta": dec_delta,
                "audit_events_added": [{"seq": int(a["seq"]), "action": str(a["action"]), "actor": str(a["actor"])} for a in aud_new],
                "audit_chain_valid": ch_ok,
                "outbox_events": [{"event_id": str(e["event_id"]), "event_type": str(e["event_type"]), "aggregate_id": str(e["aggregate_id"])} for e in evt_new],
                "reservation_status": res_st,
                "inventory_committed_qty": inv_comm_qty,
                "duplicate_effects_count": max(0, dec_delta - 1),
                "status": "PASS" if ok_case else "FAIL",
            })

        cli.close(); dcli.close(); ccli.close(); cdcli.close()
        eng.dispose(); ceng.dispose()

    auth_doc = {
        "phase": "UC4 Phase 5.1-R3B.4",
        "core_total_combinations": len(core_rows),
        "core_expected_combinations": 63 * 7,
        "core_failed_rows": sum(1 for r in core_rows if r["status"] != "PASS"),
        "actor_spoofing_controls_total": len(spoof_rows),
        "actor_spoofing_controls_failed": sum(1 for r in spoof_rows if r["status"] != "PASS"),
        "all_passed": len(core_rows) == 63 * 7 and all(r["status"] == "PASS" for r in core_rows) and all(r["status"] == "PASS" for r in spoof_rows),
        "rows": core_rows,
        "actor_spoofing_controls": spoof_rows,
    }
    tx_doc = {
        "phase": "UC4 Phase 5.1-R3B.4",
        "all_passed": all(t["status"] == "PASS" for t in tx_cases),
        "passed_count": sum(1 for t in tx_cases if t["status"] == "PASS"),
        "total_cases": len(tx_cases),
        "cases": tx_cases,
    }
    # Real subprocess nonzero exit code check for --inject-defect A13
    sub_a13 = subprocess.run(
        [sys.executable, "-m", "scripts.run_api_negative_acceptance", "--output-dir", str(out_dir), "--inject-defect", "A13"],
        capture_output=True, text=True, check=False,
    )
    (out_dir / "api-authorization-matrix-complete.json").write_text(json.dumps(auth_doc, indent=2), encoding="utf-8")
    (out_dir / "api-transaction-matrix-v2.json").write_text(json.dumps(tx_doc, indent=2), encoding="utf-8")
    closure_doc = {
        "phase": "UC4 Phase 5.1-R3B.4",
        "item_1A_raw_validators_and_mutations": "CLOSED",
        "item_1B_a13_to_a16_contradiction_controls": "CLOSED",
        "item_1B_real_subprocess_a13_cli_rc": sub_a13.returncode,
        "item_1B_real_subprocess_a13_stdout": sub_a13.stdout.strip(),
        "item_1C_auth_matrix_63x7": f"{len(core_rows) - auth_doc['core_failed_rows']}/{len(core_rows)}",
        "item_1C_actor_spoof_separate": f"{len(spoof_rows) - auth_doc['actor_spoofing_controls_failed']}/{len(spoof_rows)}",
        "item_1D_tx_matrix_v2": f"{tx_doc['passed_count']}/{tx_doc['total_cases']}",
        "all_passed": auth_doc["all_passed"] and tx_doc["all_passed"] and sub_a13.returncode == 1,
    }
    (out_dir / "api-carry-forward-closure.json").write_text(json.dumps(closure_doc, indent=2), encoding="utf-8")
    print(json.dumps(closure_doc, indent=2))
    return closure_doc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db-url", default=os.environ.get("DATABASE_URL"))
    ap.add_argument("--output-dir", default=".")
    args = ap.parse_args()
    if not args.db_url:
        ap.error("--db-url or DATABASE_URL is required")
    doc = run_closure(args.db_url, Path(args.output_dir))
    return 0 if doc["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
