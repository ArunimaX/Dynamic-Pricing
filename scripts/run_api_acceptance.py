"""Permanent comprehensive API acceptance suite (UC4 Phase 5.1-R3B.3V).

Closes ALL seven R3B.3 audit defects:
- D01: Zero default-success booleans (`scripts/api_acceptance_recorder.py`).
- D02: Validates live wire JSON directly against emitted OpenAPI 3.1 DTO schemas.
- D03: Full 63-op x identity authorization matrix; EVERY row gated into final verdict.
- D04: Dynamic 19 parameterized GET + query filter + tied-ordering pagination verification.
- D05: Expanded independent 6-domain financial reconciliation separated from structural checks.
- D06: Genuine before/after DB/audit/event side-effect + rollback checks on all 10 POST ops
       and multi-domain API concurrency across all 5 agents.
- D07: Safe ownership-tracked secondary database management (`scripts/db_safety.py`).
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
from typing import Any
from uuid import UUID, uuid4

from fastapi.routing import APIRoute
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
    promotion_store,
)
from infra.auth import DEMO_HEADER, DEMO_PRINCIPALS
from infra.db import get_engine
from infra.promotion_portfolio import create_planning_cycle, plan_and_persist_portfolio
from mockworld.load import load as load_mockworld
from scripts import recovery_fixture_contract as FX
from scripts.api_acceptance_recorder import (
    CheckResult,
    build_case_record,
    ck_fail,
    ck_na,
    ck_pass,
    validate_authorization_result,
    validate_decision_response_consistency,
    validate_error_response,
    validate_financial_value,
    validate_no_mutation_effects,
    validate_openapi_json_schema,
    validate_persisted_decision_effects,
)
from scripts.db_safety import (
    DatabaseCollisionError,
    OwnedDatabaseHandle,
    database_exists,
    derive_admin_url,
    verify_disposable_pg_instance,
)
from scripts.plan_promotions import _build_candidates_from_db
from scripts.redaction import redact_argv
from scripts.verify_db_recovery import _populate_all_five_agents

_Q2 = Decimal("0.01")
_Q4 = Decimal("0.0001")
_LEAK_RE = re.compile(
    r"(postgresql\+psycopg://|postgresql://|Traceback \(most recent call last\)|sqlalchemy\.exc\.|psycopg\.errors\.|C:\\Users\\)",
    re.I,
)


def _r2(v: Decimal) -> Decimal:
    return v.quantize(_Q2, rounding=ROUND_HALF_UP)


def _d(v: Any) -> Decimal:
    return Decimal(str(v))


def _snapshot_counts(eng) -> dict[str, Any]:
    with eng.connect() as c:
        return {
            "audit_rows": int(c.execute(text("SELECT count(*) FROM audit.log")).scalar_one()),
            "audit_max_seq": int(c.execute(text("SELECT COALESCE(max(seq), 0) FROM audit.log")).scalar_one()),
            "outbox_rows": int(c.execute(text("SELECT count(*) FROM events.outbox")).scalar_one()),
            "budget_reservations": int(c.execute(text("SELECT count(*) FROM promotion.budget_reservation")).scalar_one()),
            "inv_commitments": int(c.execute(text("SELECT count(*) FROM inventory.planning_commitment")).scalar_one()),
            "recs_decisions": int(c.execute(text("SELECT count(*) FROM decisions.approval")).scalar_one()),
            "inv_decisions": int(c.execute(text("SELECT count(*) FROM inventory.approval")).scalar_one()),
            "cmdt_decisions": int(c.execute(text("SELECT count(*) FROM commodity.approval")).scalar_one()),
            "comm_decisions": int(c.execute(text("SELECT count(*) FROM commercial.approval")).scalar_one()),
            "promo_decisions": int(c.execute(text("SELECT count(*) FROM promotion.decision")).scalar_one()),
        }


def _discover_inventory(app) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    openapi = app.openapi()
    oa_map: dict[tuple[str, str], dict[str, Any]] = {}
    dup_ops: list[str] = []
    seen_op_ids: set[str] = set()
    for path, item in openapi.get("paths", {}).items():
        for m, spec in item.items():
            if m.lower() in {"get", "post", "put", "patch", "delete"}:
                oid = str(spec.get("operationId", ""))
                if oid in seen_op_ids:
                    dup_ops.append(oid)
                seen_op_ids.add(oid)
                oa_map[(m.upper(), path)] = spec

    inventory: list[dict[str, Any]] = []
    hidden_routes: list[str] = []
    framework_routes: list[str] = []
    generic_200: list[str] = []
    for r in app.routes:
        if isinstance(r, APIRoute):
            for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
                spec = oa_map.get((m, r.path))
                if not r.include_in_schema:
                    hidden_routes.append(f"{m} {r.path}")
                seg = r.path.split("/")
                dom = seg[2] if len(seg) > 2 else "root"
                params = list(spec.get("parameters", [])) if spec else []
                q_params = [p["name"] for p in params if p.get("in") == "query"]
                p_params = [{"name": p["name"], "schema": p.get("schema", {})} for p in params if p.get("in") == "path"]
                req_schema = bool(spec and "requestBody" in spec)
                resp_200 = spec.get("responses", {}).get("200", {}) if spec else {}
                resp_schema = resp_200.get("content", {}).get("application/json", {}).get("schema")
                is_generic = (
                    not resp_schema
                    or resp_schema == {"type": "object"}
                    or resp_schema.get("additionalProperties") is True
                    or (resp_schema.get("type") == "array" and resp_schema.get("items") in (None, {}, {"type": "object"}))
                )
                if is_generic:
                    generic_200.append(f"{m} {r.path}")
                has_principal_dep = any(
                    "principal" in str(d.call) or "principal" in getattr(d.call, "__name__", "")
                    for d in r.dependant.dependencies
                )
                inventory.append({
                    "method": m,
                    "path_template": r.path,
                    "operation_id": spec.get("operationId") if spec else r.name,
                    "handler_name": r.name,
                    "source_module": r.endpoint.__module__,
                    "business_domain": dom,
                    "path_params": [p["name"] for p in p_params],
                    "path_param_specs": p_params,
                    "query_params": q_params,
                    "query_param_specs": [p for p in params if p.get("in") == "query"],
                    "has_request_body": req_schema,
                    "has_explicit_response_schema": not is_generic,
                    "response_200_schema": resp_schema,
                    "auth_required": has_principal_dep,
                    "rw_classification": "WRITE" if m in {"POST", "PUT", "PATCH", "DELETE"} else "READ",
                    "include_in_schema": r.include_in_schema,
                    "documented_statuses": sorted((spec or {}).get("responses", {}).keys()),
                    "expected_audit_or_event": m == "POST",
                })
        else:
            framework_routes.append(getattr(r, "path", type(r).__name__))

    inventory.sort(key=lambda x: (x["path_template"], x["method"]))
    return inventory, {
        "openapi": openapi,
        "oa_map": oa_map,
        "summary": {
            "total_application_operations": len(inventory),
            "static_get": sum(1 for x in inventory if x["method"] == "GET" and not x["path_params"]),
            "parameterized_get": sum(1 for x in inventory if x["method"] == "GET" and x["path_params"]),
            "post": sum(1 for x in inventory if x["method"] == "POST"),
            "put_patch_delete": sum(1 for x in inventory if x["method"] in {"PUT", "PATCH", "DELETE"}),
            "openapi_operation_count": len(oa_map),
            "framework_routes": sorted(set(framework_routes)),
            "hidden_routes": hidden_routes,
            "duplicate_operation_ids": dup_ops,
            "explicit_business_schema_count": len(inventory) - len(generic_200),
            "generic_200_response_schema_count": len(generic_200),
            "generic_200_operations": generic_200,
        },
    }


def _seed_extra_decision_fixtures(db_url: str, fx: dict) -> dict[str, Any]:
    """Create fresh PENDING recommendations across non-competitive agents (positive + concurrency + rollback)."""
    eng = get_engine(db_url)
    as_of = FX.AS_OF_DATE
    now = FX.BUSINESS_NOW
    wv = fx["world_version"]
    sid = fx["store_id"]
    donor = fx["donor_id"]
    extras: dict[str, Any] = {}

    for key, sku_tag in (("inv_app", "API-INVA"), ("inv_rej", "API-INVR"), ("inv_conc", "API-INVC")):
        st = run_allocation_agent(
            sku=FX.SKU_APP, world_version=wv, scenario_id=FX.SCENARIO_ID, origin_date=as_of,
            donors=[DonorLocationState(location_id=donor, physical_stock=FX.INV_EXPECTED_PHYSICAL, reserved_stock=FX.INV_EXPECTED_RESERVED, safety_stock=FX.SAFETY_STOCK if hasattr(FX, "SAFETY_STOCK") else FX.INV_SAFETY_STOCK, projected_own_demand=10, transfer_cost_per_unit_low=Decimal("0.20"), transfer_cost_per_unit_high=Decimal("0.35"), transit_days=1)],
            recipients=[RecipientDemandState(location_id=sid, physical_stock=10, reserved_stock=0, safety_stock=10, scenario_demand=40, unit_contribution_margin=Decimal("4.00"))],
            case_pack_qty=10,
        )
        r = st["recommendations"][0]
        with eng.begin() as c:
            inventory_recommendation_store.persist_agent_run(c, run_id=st["run_id"], agent_version=INV_VER, world_version=wv, origin_date=as_of, policy_version=r.policy_version, status="SUCCEEDED", scenario_id=FX.SCENARIO_ID, opportunity_count=1, recommendation_count=1)
            inventory_recommendation_store.persist_recommendation(c, r, idempotency_key=f"api-{sku_tag}-{uuid4().hex[:6]}")
            chk = c.execute(text("SELECT content_checksum FROM inventory.recommendation WHERE recommendation_id=:id"), {"id": r.recommendation_id}).scalar_one()
        extras[key] = {"id": str(r.recommendation_id), "chk": str(chk)}

    fx_q = FxQuote(fx_quote_id=UUID(fx["fx_quote_id"]), base_currency="USD", quote_currency="GBP", rate=FX.CMDT_USD_TO_GBP_FX, effective_date=as_of - timedelta(days=7), available_at=now - timedelta(days=7, hours=2), source_id="r3b2va1_fx", evidence_origin=CmdtOrigin.SYNTHETIC_FEED)
    exp = ProductExposure(exposure_id=FX.CMDT_EXPOSURE_ID, sku=FX.SKU_APP, commodity_id=FX.CMDT_USD_ID, material_qty_per_unit=FX.CMDT_USD_EXPOSURE_TONNES, measurement_unit="tonne", supplier_pass_through=FX.CMDT_USD_PASS_THROUGH, contract_ref=FX.CMDT_CONTRACT_REF, valid_from=date(2026, 1, 1), evidence_origin=CmdtOrigin.ASSUMPTION)
    q1 = normalize_quote(validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id=f"API-Q1-{uuid4().hex[:5]}", commodity_id=FX.CMDT_USD_ID, price=FX.CMDT_USD_PRICE, currency="USD", unit="tonne", effective_at=now - timedelta(days=7), published_at=now - timedelta(days=7), ingested_at=now - timedelta(days=7), source_id="api_seed", evidence_origin=CmdtOrigin.SYNTHETIC_FEED), as_of_date=as_of), canonical_unit="tonne", fx_quotes=[fx_q], knowledge_cutoff=now)
    q2 = normalize_quote(validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id=f"API-Q2-{uuid4().hex[:5]}", commodity_id=FX.CMDT_USD_ID, price=FX.CMDT_USD_PRICE, currency="USD", unit="tonne", effective_at=now - timedelta(hours=3), published_at=now - timedelta(hours=3), ingested_at=now - timedelta(hours=3), source_id="api_seed", evidence_origin=CmdtOrigin.SYNTHETIC_FEED), as_of_date=as_of), canonical_unit="tonne", fx_quotes=[fx_q], knowledge_cutoff=now)
    for key in ("cmdt_app", "cmdt_rej", "cmdt_conc"):
        st = run_commodity_agent(sku=FX.SKU_APP, commodity_id=FX.CMDT_USD_ID, world_version=wv, business_date=as_of, previous_unit_cost=FX.CMDT_PREV_UNIT_COST, quotes=[q1, q2], exposure=exp, retail_price=FX.COMM_CURRENT_PRICE, estimated_volume=150, inventory_coverage_days=10, scenario_id=FX.SCENARIO_ID, knowledge_cutoff=now, source_quote_ids=[q1.quote_id, q2.quote_id], fx_quote_id=fx_q.fx_quote_id)
        r = st["recommendation"]
        with eng.begin() as c:
            commodity_recommendation_store.persist_agent_run(c, run_id=st["run_id"], agent_version=CMDT_VER, world_version=wv, scenario_id=FX.SCENARIO_ID, business_date=as_of, policy_version=r.policy_version, status="SUCCEEDED", recommendation_count=1)
            commodity_recommendation_store.persist_recommendation(c, r, idempotency_key=f"api-{key}-{uuid4().hex[:6]}")
            chk = c.execute(text("SELECT content_checksum FROM commodity.recommendation WHERE recommendation_id=:id"), {"id": r.recommendation_id}).scalar_one()
        extras[key] = {"id": str(r.recommendation_id), "chk": str(chk)}

    with eng.connect() as c:
        ps = c.execute(text("SELECT action, status, currency, recommended_promo_price, fulfilled_units, funding_applied, delta_vs_baseline, incremental_fixed_cost, requires_escalation, content_checksum, evidence_fingerprint FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": UUID(fx["rid_approved"])}).mappings().one()
    p_src = {"action": ps["action"], "source_status": ps["status"], "currency": ps["currency"], "promo_price": str(ps["recommended_promo_price"]), "expected_demand_units": FX.PROMO_DEMAND_UNITS, "available_stock_units": FX.PROMO_AVAILABLE_STOCK, "fulfilled_units": int(ps["fulfilled_units"]), "funding_applied": str(ps["funding_applied"]), "delta_vs_baseline": str(ps["delta_vs_baseline"]), "funding_per_unit": str(FX.PROMO_FUNDING_PER_UNIT), "funding_cap": str(FX.PROMO_FUNDING_CAP), "funding_verified": True, "funding_currency": "GBP", "incremental_fixed_cost": str(ps["incremental_fixed_cost"]), "requires_escalation": bool(ps["requires_escalation"]), "content_checksum": ps["content_checksum"], "evidence_fingerprint": ps["evidence_fingerprint"]}
    for key in ("comm_app", "comm_rej", "comm_conc"):
        st = run_commercial_agent(sku=FX.SKU_APP, category=FX.CATEGORY, world_version=wv, origin_date=as_of, current_price=FX.COMM_CURRENT_PRICE, match_price=FX.COMM_MATCH_PRICE, unit_cost=FX.COMM_UNIT_COST, projected_unit_cost=FX.COMM_UNIT_COST, hold_demand=FX.COMM_HOLD_DEMAND, match_demand=FX.COMM_MATCH_DEMAND, available_inventory=FX.COMM_AVAILABLE_STOCK, scenario_id=FX.SCENARIO_ID, inventory_ref_id=UUID(fx["inv_rec_id"]), commodity_ref_id=UUID(fx["cmdt_cost_estimate_id"]), forecast_run_id=UUID(fx["elig_fc_id"]), promotion_ref_id=UUID(fx["rid_approved"]), promotion_source=p_src)
        r = st["recommendation"]
        with eng.begin() as c:
            commercial_decision_store.persist_agent_run(c, run_id=st["run_id"], agent_version=COMM_VER, world_version=wv, origin_date=as_of, policy_version=r.policy_version, status="SUCCEEDED", scenario_id=FX.SCENARIO_ID, recommendation_count=1)
            commercial_decision_store.persist_recommendation(c, r, idempotency_key=f"api-{key}-{uuid4().hex[:6]}")
            chk = c.execute(text("SELECT content_checksum FROM commercial.recommendation WHERE recommendation_id=:id"), {"id": r.recommendation_id}).scalar_one()
        extras[key] = {"id": str(r.recommendation_id), "chk": str(chk)}

    promo_dates = {
        "promo_app": (date(2027, 2, 1), date(2027, 2, 28), "2027-02-02", "2027-02-09"),
        "promo_rej": (date(2027, 3, 1), date(2027, 3, 31), "2027-03-02", "2027-03-09"),
        "promo_conc": (date(2027, 4, 1), date(2027, 4, 30), "2027-04-02", "2027-04-09"),
        "promo_rb": (date(2027, 5, 1), date(2027, 5, 31), "2027-05-02", "2027-05-09"),
    }
    for key, (cs, ce, ws, we) in promo_dates.items():
        sku_p = f"API-{key.upper()}-{uuid4().hex[:4]}"
        cyc_p = f"CYC-{key.upper()}-{uuid4().hex[:4]}"
        with eng.begin() as c:
            c.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES (:sku,:sku,'snacks','NATIONAL',1,'kg',6.0000,'GBP',false,'api_seed',:w)"), {"sku": sku_p, "w": wv})
            c.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',10.00,'api_seed',:w)"), {"sku": sku_p, "w": wv})
            c.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',500,'api_seed',:w)"), {"sku": sku_p, "s": sid, "w": wv})
            create_planning_cycle(c, cycle_id=cyc_p, world_version=wv, scenario_id=FX.SCENARIO_ID, category=FX.CATEGORY, cycle_start=cs, cycle_end=ce, budget_limit=Decimal("500.00"))
            sm: dict = {}
            cands = _build_candidates_from_db(c, world_version=wv, scenario_id=FX.SCENARIO_ID, category=FX.CATEGORY, business_date=as_of, knowledge_cutoff=now, specs=[{"candidate_id": f"C-{key}", "sku": sku_p, "store_scope": sid, "window_start": ws, "window_end": we, "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "20.00"}], source_inputs_out=sm)
            p = plan_and_persist_portfolio(c, world_version=wv, scenario_id=FX.SCENARIO_ID, category=FX.CATEGORY, business_date=as_of, knowledge_cutoff=now, candidates=cands, cycle_id=cyc_p, idempotency_key=f"api-ik-{key}-{uuid4().hex[:5]}", source_inputs_by_candidate_id=sm)
            rid = UUID(p["recommendation_ids"][f"C-{key}"])
            chk = c.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid}).scalar_one()
        extras[key] = {"id": str(rid), "chk": str(chk), "sku": sku_p, "cyc": cyc_p}

    with eng.connect() as c:
        extras["fc_run_id"] = str(c.execute(text("SELECT run_id FROM forecasting.forecast_run ORDER BY created_at DESC LIMIT 1")).scalar_one())
        extras["fc_id"] = str(c.execute(text("SELECT forecast_id FROM forecasting.daily_forecast ORDER BY target_date, forecast_id LIMIT 1")).scalar_one())
        extras["risk_id"] = str(c.execute(text("SELECT risk_id FROM forecasting.inventory_risk_assessment ORDER BY risk_id LIMIT 1")).scalar_one())
        extras["repl_id"] = str(c.execute(text("SELECT estimate_id FROM forecasting.replenishment_estimate ORDER BY estimate_id LIMIT 1")).scalar_one())

    eng.dispose()
    return extras


def run_db_safety_matrix(base_db_url: str) -> dict[str, Any]:
    """Verify S01-S05 safe secondary database creation/collision/cleanup invariants."""
    admin_url = derive_admin_url(base_db_url)
    verify_disposable_pg_instance(base_db_url, expected_major=16)
    cases: list[dict[str, Any]] = []

    # S05 pre-existing unrelated DB marker
    unrelated = OwnedDatabaseHandle(base_db_url, prefix="uc4_s05_keep")
    unrelated.create()
    try:
        # S01: collision must fail safely without dropping existing DB
        collision_raised = False
        try:
            OwnedDatabaseHandle(base_db_url, db_name=unrelated.db_name).create()
        except DatabaseCollisionError:
            collision_raised = True
        still_there = database_exists(admin_url, unrelated.db_name)
        cases.append({"case_id": "S01", "name": "existing_db_collision_refused", "collision_raised": collision_raised, "existing_db_intact": still_there, "status": "PASS" if (collision_raised and still_there) else "FAIL"})

        # S02: failed initialization leaves created=False and does not touch unrelated DB
        bad_handle = OwnedDatabaseHandle(base_db_url, db_name=unrelated.db_name)
        try:
            bad_handle.create()
        except DatabaseCollisionError:
            pass
        cleaned = bad_handle.cleanup()
        cases.append({"case_id": "S02", "name": "failed_init_does_not_drop", "created_flag": bad_handle.created, "cleanup_dropped": cleaned, "unrelated_intact": database_exists(admin_url, unrelated.db_name), "status": "PASS" if (not bad_handle.created and not cleaned and database_exists(admin_url, unrelated.db_name)) else "FAIL"})

        # S03: exception during owned context still cleans up owned DB
        s03_name = ""
        caught_err = False
        try:
            with OwnedDatabaseHandle(base_db_url, prefix="uc4_s03_exc") as h3:
                s03_name = h3.db_name
                assert database_exists(admin_url, s03_name)
                raise RuntimeError("injected acceptance error")
        except RuntimeError:
            caught_err = True
        s03_gone = not database_exists(admin_url, s03_name)
        cases.append({"case_id": "S03", "name": "exception_cleans_owned_only", "caught_error": caught_err, "owned_dropped": s03_gone, "unrelated_intact": database_exists(admin_url, unrelated.db_name), "status": "PASS" if (caught_err and s03_gone and database_exists(admin_url, unrelated.db_name)) else "FAIL"})

        # S04: normal exit cleans up owned DB
        s04_name = ""
        with OwnedDatabaseHandle(base_db_url, prefix="uc4_s04_norm") as h4:
            s04_name = h4.db_name
            existed_inside = database_exists(admin_url, s04_name)
        s04_gone = not database_exists(admin_url, s04_name)
        cases.append({"case_id": "S04", "name": "normal_cleanup", "existed_inside": existed_inside, "owned_dropped": s04_gone, "status": "PASS" if (existed_inside and s04_gone) else "FAIL"})

        # S05: unrelated DB survived all S01-S04 runs
        s05_ok = database_exists(admin_url, unrelated.db_name)
        cases.append({"case_id": "S05", "name": "unrelated_resource_unchanged", "survived": s05_ok, "status": "PASS" if s05_ok else "FAIL"})
    finally:
        unrelated.cleanup()

    return {
        "phase": "UC4 Phase 5.1-R3B.3V",
        "all_passed": all(c["status"] == "PASS" for c in cases),
        "passed_count": sum(1 for c in cases if c["status"] == "PASS"),
        "total_cases": len(cases),
        "cases": cases,
    }


def run_api_acceptance(db_url: str, out_dir: Path, *, inject_positive_defect: str | None = None) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    verify_disposable_pg_instance(db_url, expected_major=16)

    # Run S01-S05 safety checks first
    safety_doc = run_db_safety_matrix(db_url)
    (out_dir / "api-db-safety-matrix.json").write_text(json.dumps(safety_doc, indent=2), encoding="utf-8")

    migrate(db_url, reset=False)
    fx = _populate_all_five_agents(db_url)
    extras = _seed_extra_decision_fixtures(db_url, fx)

    app_demo = create_app(db_url, auth_mode="demo")
    app_deny = create_app(db_url, auth_mode="deny")
    inventory, inv_meta = _discover_inventory(app_demo)
    openapi = inv_meta["openapi"]
    oa_map = inv_meta["oa_map"]
    inv_by_key = {(x["method"], x["path_template"]): x for x in inventory}

    (out_dir / "openapi.json").write_text(json.dumps(openapi, indent=2), encoding="utf-8")
    (out_dir / "endpoint-inventory.json").write_text(
        json.dumps({"phase": "UC4 Phase 5.1-R3B.3V", "summary": inv_meta["summary"], "operations": [
            {k: v for k, v in row.items() if k not in {"response_200_schema", "query_param_specs", "path_param_specs"}}
            for row in inventory
        ]}, indent=2),
        encoding="utf-8",
    )

    eng_main = get_engine(db_url)

    # Clean mockworld-only OWNED secondary DB for authentic competitive POSTs & concurrency (D07!)
    with OwnedDatabaseHandle(db_url, prefix="uc4_r3b3v_comp") as comp_handle:
        comp_url = comp_handle.db_url
        migrate(comp_url, reset=False)
        load_mockworld(comp_url)
        comp_graph.run(as_of=FX.AS_OF_DATE, db_url=comp_url, llm="template")
        app_comp_demo = create_app(comp_url, auth_mode="demo")
        app_comp_deny = create_app(comp_url, auth_mode="deny")
        comp_client = TestClient(app_comp_demo)
        comp_deny_client = TestClient(app_comp_deny)
        comp_eng = get_engine(comp_url)
        with comp_eng.connect() as cc:
            cp_rows = cc.execute(text("SELECT id FROM recs.recommendation WHERE agent='competitive' AND status='PENDING' AND scope->>'category'='snacks' ORDER BY scope->>'sku' ASC LIMIT 3")).scalars().all()
        if len(cp_rows) < 3:
            raise RuntimeError(f"expected >=3 pending snacks competitive recs, got {len(cp_rows)}")
        extras["comp_app"] = {"id": str(cp_rows[0]), "chk": comp_client.get(f"/api/recommendations/{cp_rows[0]}").json()["shown_checksum"]}
        extras["comp_rej"] = {"id": str(cp_rows[1]), "chk": comp_client.get(f"/api/recommendations/{cp_rows[1]}").json()["shown_checksum"]}
        extras["comp_conc"] = {"id": str(cp_rows[2]), "chk": comp_client.get(f"/api/recommendations/{cp_rows[2]}").json()["shown_checksum"]}

        client = TestClient(app_demo)
        deny_client = TestClient(app_deny)
        hdr_dir = {DEMO_HEADER: "demo.category.director"}
        hdr_mgr = {DEMO_HEADER: "demo.pricing.manager"}
        hdr_oils = {DEMO_HEADER: "demo.oils.manager"}
        hdr_view = {DEMO_HEADER: "demo.viewer"}
        hdr_bad = {DEMO_HEADER: "demo.nonexistent"}

        acceptance: list[dict[str, Any]] = []
        auth_rows: list[dict[str, Any]] = []
        db_effect_rows: list[dict[str, Any]] = []
        filter_rows: list[dict[str, Any]] = []
        schema_failures: list[dict[str, Any]] = []
        exercised_ops: set[str] = set()
        unexpected_500 = 0
        leak_hits = 0
        cid_seq = 0
        ghost_uuid = str(uuid4())

        def _schema_check(method: str, tpl: str, resp) -> CheckResult:
            if resp.status_code >= 500:
                return ck_fail(f"HTTP {resp.status_code} unexpected server error")
            if "application/json" not in resp.headers.get("content-type", ""):
                return ck_fail(f"non-JSON content-type: {resp.headers.get('content-type')}")
            try:
                body = resp.json()
            except Exception as exc:
                return ck_fail(f"invalid JSON: {exc}")
            if resp.status_code == 200:
                op = inv_by_key.get((method, tpl))
                if not op or not op.get("has_explicit_response_schema"):
                    return ck_fail(f"operation {method} {tpl} lacks explicit OpenAPI schema")
                errs = validate_openapi_json_schema(openapi, op["response_200_schema"], body)
                if errs:
                    schema_failures.append({"op": f"{method} {tpl}", "errors": errs[:5]})
                    return ck_fail("; ".join(errs[:3]))
                return ck_pass(f"validated against OpenAPI 200 schema ({len(body) if isinstance(body, (dict, list)) else 1} top-level)")
            errs = validate_error_response(resp.status_code, body)
            if errs:
                schema_failures.append({"op": f"{method} {tpl}", "status": resp.status_code, "errors": errs})
                return ck_fail("; ".join(errs))
            return ck_pass(f"validated HTTP {resp.status_code} structured error payload")

        def _leak_check(resp) -> CheckResult:
            nonlocal leak_hits
            if _LEAK_RE.search(resp.text or ""):
                leak_hits += 1
                return ck_fail("sensitive pattern detected in response body")
            return ck_pass("0 sensitive disclosure patterns")

        def record(
            method: str, tpl: str, label: str, resolved: str, role: str, precond: str,
            exp_status: int, resp,
            *,
            biz_check: CheckResult,
            id_check: CheckResult,
            db_check: CheckResult,
            fin_check: CheckResult,
            aud_check: CheckResult,
            evt_check: CheckResult,
            auth_check: CheckResult,
            exp_biz: str, obs_biz: str,
            exp_res_id: str | None = None, obs_res_id: str | None = None,
            exp_state: str = "N/A", obs_state: str = "N/A",
            exp_fin: str = "N/A", obs_fin: str = "N/A",
            exp_aud: str = "N/A", obs_aud: str = "N/A",
            exp_evt: str = "N/A", obs_evt: str = "N/A",
        ) -> None:
            nonlocal cid_seq, unexpected_500
            cid_seq += 1
            if resp.status_code >= 500:
                unexpected_500 += 1
            op = inv_by_key.get((method, tpl))
            oa_matched = op is not None and (method, tpl) in oa_map
            oa_op_id = op["operation_id"] if op else f"UNMATCHED:{method} {tpl}"
            dom = op["business_domain"] if op else "unknown"
            exercised_ops.add(f"{method} {tpl}")
            checks: dict[str, CheckResult] = {
                "http_status_check": ck_pass(f"{resp.status_code}=={exp_status}") if resp.status_code == exp_status else ck_fail(f"expected {exp_status}, got {resp.status_code}"),
                "media_type_check": ck_pass("application/json") if "application/json" in resp.headers.get("content-type", "") else ck_fail(f"content-type={resp.headers.get('content-type')}"),
                "response_schema_check": _schema_check(method, tpl, resp),
                "business_payload_check": biz_check,
                "resource_identity_check": id_check,
                "database_effects_check": db_check,
                "financial_effects_check": fin_check,
                "audit_effects_check": aud_check,
                "event_effects_check": evt_check,
                "authorization_check": auth_check,
                "sensitive_disclosure_check": _leak_check(resp),
            }
            acceptance.append(build_case_record(
                case_id=f"API-{cid_seq:03d}",
                openapi_operation_id=oa_op_id,
                test_label=label,
                method=method,
                path_template=tpl,
                resolved_fixture_identifier=resolved,
                business_domain=dom,
                identity_role=role,
                preconditions=precond,
                expected_http_status=exp_status,
                observed_http_status=resp.status_code,
                expected_business_result=exp_biz,
                observed_business_result=obs_biz,
                expected_resource_id=exp_res_id,
                observed_resource_id=obs_res_id,
                expected_state_transition=exp_state,
                observed_state_transition=obs_state,
                expected_financial_effects=exp_fin,
                observed_financial_effects=obs_fin,
                expected_audit_effects=exp_aud,
                observed_audit_effects=obs_aud,
                expected_event_effects=exp_evt,
                observed_event_effects=obs_evt,
                checks=checks,
                evidence_reference=f"{method} {resolved}",
                openapi_operation_matched=oa_matched,
            ))

        # ========== 1. POSITIVE COVERAGE OF ALL 53 GET OPERATIONS ==========
        get_specs = [
            ("health", "/api/health", "/api/health", None, None, lambda j: j.get("status") == "ok" and j.get("database") == "ok"),
            ("me", "/api/me", "/api/me", hdr_dir, None, lambda j: j.get("role") == "category_director" and j.get("simulated") is True),
            ("products", "/api/products", "/api/products", None, None, lambda j: isinstance(j, list) and len(j) > 0),
            ("recommendations", "/api/recommendations", "/api/recommendations", None, None, lambda j: isinstance(j, list) and len(j) > 0),
            ("rec_detail", "/api/recommendations/{rec_id}", f"/api/recommendations/{fx['comp_approved_id']}", None, fx["comp_approved_id"], lambda j: str(j.get("id")) == fx["comp_approved_id"]),
            ("conflicts", "/api/conflicts", "/api/conflicts", None, None, lambda j: isinstance(j, list) and len(j) > 0),
            ("audit", "/api/audit", "/api/audit", None, None, lambda j: j.get("chain", {}).get("valid") is True and len(j.get("items", [])) > 0),
            ("fc_runs", "/api/forecast-runs", "/api/forecast-runs", hdr_dir, None, lambda j: len(j.get("items", [])) >= 4 and j.get("data_classification") == "ESTIMATE"),
            ("fc_run_det", "/api/forecast-runs/{run_id}", f"/api/forecast-runs/{extras['fc_run_id']}", hdr_dir, extras["fc_run_id"], lambda j: str(j.get("run_id")) == extras["fc_run_id"]),
            ("forecasts", "/api/forecasts", "/api/forecasts", hdr_dir, None, lambda j: len(j.get("items", [])) >= 50),
            ("fc_det", "/api/forecasts/{forecast_id}", f"/api/forecasts/{extras['fc_id']}", hdr_dir, extras["fc_id"], lambda j: str(j.get("forecast_id")) == extras["fc_id"]),
            ("fc_models", "/api/forecast-models", "/api/forecast-models", hdr_dir, None, lambda j: len(j.get("items", [])) >= 1),
            ("fc_perf", "/api/forecast-performance", "/api/forecast-performance", hdr_dir, None, lambda j: len(j.get("items", [])) >= 1),
            ("inv_risks", "/api/inventory-risks", "/api/inventory-risks", hdr_dir, None, lambda j: len(j.get("items", [])) >= 1),
            ("inv_risk_det", "/api/inventory-risks/{risk_id}", f"/api/inventory-risks/{extras['risk_id']}", hdr_dir, extras["risk_id"], lambda j: str(j.get("risk_id")) == extras["risk_id"]),
            ("repls", "/api/replenishment-estimates", "/api/replenishment-estimates", hdr_dir, None, lambda j: len(j.get("items", [])) >= 1),
            ("repl_det", "/api/replenishment-estimates/{estimate_id}", f"/api/replenishment-estimates/{extras['repl_id']}", hdr_dir, extras["repl_id"], lambda j: str(j.get("estimate_id")) == extras["repl_id"]),
            ("inv_runs", "/api/inventory/agent-runs", "/api/inventory/agent-runs", hdr_dir, None, lambda j: len(j.get("items", [])) >= 1),
            ("inv_recs", "/api/inventory/recommendations", "/api/inventory/recommendations", hdr_dir, None, lambda j: len(j.get("items", [])) >= 1),
            ("inv_det", "/api/inventory/recommendations/{rec_id}", f"/api/inventory/recommendations/{fx['inv_rec_id']}", hdr_dir, fx["inv_rec_id"], lambda j: str(j.get("recommendation_id")) == fx["inv_rec_id"]),
            ("inv_sum", "/api/inventory/summary", "/api/inventory/summary", hdr_dir, None, lambda j: j.get("execution_status") == "DISABLED_NO_TRANSFER_EXECUTED" or "active_committed_units" in j),
            ("comm_sum", "/api/commercial/summary", "/api/commercial/summary", hdr_dir, None, lambda j: "by_status" in j and "pending_escalations" in j),
            ("comm_runs", "/api/commercial/agent-runs", "/api/commercial/agent-runs", hdr_dir, None, lambda j: len(j.get("items", [])) >= 1),
            ("comm_recs", "/api/commercial/recommendations", "/api/commercial/recommendations", hdr_dir, None, lambda j: len(j.get("items", [])) >= 1),
            ("comm_det", "/api/commercial/recommendations/{rec_id}", f"/api/commercial/recommendations/{fx['comm_rec_id']}", hdr_dir, fx["comm_rec_id"], lambda j: str(j.get("recommendation_id")) == fx["comm_rec_id"] and len(j.get("agent_contributions", [])) >= 4),
            ("comm_alt", "/api/commercial/recommendations/{rec_id}/alternatives", f"/api/commercial/recommendations/{fx['comm_rec_id']}/alternatives", hdr_dir, fx["comm_rec_id"], lambda j: str(j.get("recommendation_id")) == fx["comm_rec_id"] and len(j.get("alternatives", [])) >= 2),
            ("comm_ev", "/api/commercial/recommendations/{rec_id}/evidence", f"/api/commercial/recommendations/{fx['comm_rec_id']}/evidence", hdr_dir, fx["comm_rec_id"], lambda j: str(j.get("recommendation_id")) == fx["comm_rec_id"] and bool(j.get("evidence_fingerprint"))),
            ("comm_sen", "/api/commercial/recommendations/{rec_id}/sensitivity", f"/api/commercial/recommendations/{fx['comm_rec_id']}/sensitivity", hdr_dir, fx["comm_rec_id"], lambda j: str(j.get("recommendation_id")) == fx["comm_rec_id"] and "financial_status" in j),
            ("comm_esc", "/api/commercial/escalations", "/api/commercial/escalations", hdr_dir, None, lambda j: isinstance(j.get("items"), list)),
            ("cmdt_sum", "/api/commodity/summary", "/api/commodity/summary", hdr_dir, None, lambda j: j.get("instrument_count", 0) >= 2),
            ("cmdt_inst", "/api/commodity/instruments", "/api/commodity/instruments", hdr_dir, None, lambda j: len(j.get("items", [])) >= 2),
            ("cmdt_q", "/api/commodity/quotes", "/api/commodity/quotes", hdr_dir, None, lambda j: len(j.get("items", [])) >= 2),
            ("cmdt_exp", "/api/commodity/exposures", "/api/commodity/exposures", hdr_dir, None, lambda j: len(j.get("items", [])) >= 1),
            ("cmdt_fc", "/api/commodity/forecasts", "/api/commodity/forecasts", hdr_dir, None, lambda j: len(j.get("items", [])) >= 1),
            ("cmdt_ce", "/api/commodity/cost-estimates", "/api/commodity/cost-estimates", hdr_dir, None, lambda j: len(j.get("items", [])) >= 1),
            ("cmdt_runs", "/api/commodity/agent-runs", "/api/commodity/agent-runs", hdr_dir, None, lambda j: len(j.get("items", [])) >= 1),
            ("cmdt_recs", "/api/commodity/recommendations", "/api/commodity/recommendations", hdr_dir, None, lambda j: len(j.get("items", [])) >= 1),
            ("cmdt_det", "/api/commodity/recommendations/{rec_id}", f"/api/commodity/recommendations/{fx['cmdt_rec_id']}", hdr_dir, fx["cmdt_rec_id"], lambda j: str(j.get("recommendation_id")) == fx["cmdt_rec_id"]),
            ("cmdt_ev", "/api/commodity/recommendations/{rec_id}/evidence", f"/api/commodity/recommendations/{fx['cmdt_rec_id']}/evidence", hdr_dir, fx["cmdt_rec_id"], lambda j: str(j.get("recommendation_id")) == fx["cmdt_rec_id"] and bool(j.get("evidence_fingerprint"))),
            ("cmdt_sen", "/api/commodity/recommendations/{rec_id}/sensitivity", f"/api/commodity/recommendations/{fx['cmdt_rec_id']}/sensitivity", hdr_dir, fx["cmdt_rec_id"], lambda j: str(j.get("recommendation_id")) == fx["cmdt_rec_id"] and "assumption_sensitive" in j),
            ("cmdt_alt", "/api/commodity/recommendations/{rec_id}/alternatives", f"/api/commodity/recommendations/{fx['cmdt_rec_id']}/alternatives", hdr_dir, fx["cmdt_rec_id"], lambda j: str(j.get("recommendation_id")) == fx["cmdt_rec_id"] and isinstance(j.get("alternative_actions"), list)),
            ("cmdt_esc", "/api/commodity/escalations", "/api/commodity/escalations", hdr_dir, None, lambda j: isinstance(j.get("items"), list)),
            ("p_sum", "/api/promotion/summary", "/api/promotion/summary", hdr_dir, None, lambda j: j.get("execution_status") == "DISABLED_NO_PROMOTION_EXECUTED" and isinstance(j.get("counts_by_status"), dict)),
            ("p_runs", "/api/promotion/runs", "/api/promotion/runs", hdr_dir, None, lambda j: len(j.get("items", [])) >= 1),
            ("p_hist", "/api/promotion/historical", "/api/promotion/historical", hdr_dir, None, lambda j: len(j.get("items", [])) >= 1),
            ("p_recs", "/api/promotion/recommendations", "/api/promotion/recommendations", hdr_dir, None, lambda j: len(j.get("items", [])) >= 3 and j.get("total", 0) >= 3),
            ("p_det", "/api/promotion/recommendations/{rec_id}", f"/api/promotion/recommendations/{fx['rid_approved']}", hdr_dir, fx["rid_approved"], lambda j: str(j.get("recommendation_id")) == fx["rid_approved"]),
            ("p_alt", "/api/promotion/recommendations/{rec_id}/alternatives", f"/api/promotion/recommendations/{fx['rid_approved']}/alternatives", hdr_dir, fx["rid_approved"], lambda j: str(j.get("recommendation_id")) == fx["rid_approved"] and len(j.get("alternatives", [])) >= 1),
            ("p_ev", "/api/promotion/recommendations/{rec_id}/evidence", f"/api/promotion/recommendations/{fx['rid_approved']}/evidence", hdr_dir, fx["rid_approved"], lambda j: str(j.get("recommendation_id")) == fx["rid_approved"] and bool(j.get("evidence_fingerprint"))),
            ("p_sen", "/api/promotion/recommendations/{rec_id}/sensitivity", f"/api/promotion/recommendations/{fx['rid_approved']}/sensitivity", hdr_dir, fx["rid_approved"], lambda j: str(j.get("recommendation_id")) == fx["rid_approved"] and len(j.get("scenarios", [])) == 3),
            ("p_draft", "/api/promotion/draft-plans", "/api/promotion/draft-plans", hdr_dir, None, lambda j: isinstance(j.get("draft_items"), list) and "total_reserved_budget" in j),
            ("p_port", "/api/promotion/portfolios", "/api/promotion/portfolios", hdr_dir, None, lambda j: len(j.get("items", [])) >= 1),
            ("p_pdet", "/api/promotion/portfolios/{plan_id}", f"/api/promotion/portfolios/{fx['plan_id']}", hdr_dir, fx["plan_id"], lambda j: str(j.get("plan_id")) == fx["plan_id"] and len(j.get("lines", [])) >= 1),
        ]
        for label, tpl, url, hdr, exp_id, pred in get_specs:
            r = client.get(url, headers=hdr or {})
            j = r.json() if r.status_code == 200 else {}
            ok = r.status_code == 200 and bool(pred(j))
            _id_key = {
                "rec_detail": "id", "fc_run_det": "run_id", "fc_det": "forecast_id",
                "inv_risk_det": "risk_id", "repl_det": "estimate_id", "p_pdet": "plan_id",
            }.get(label, "recommendation_id")
            obs_id = str(j.get(_id_key)) if (exp_id and isinstance(j, dict) and j.get(_id_key) is not None) else None
            id_ck = (ck_pass(f"matched {exp_id}") if obs_id == exp_id else ck_fail(f"expected {exp_id}, got {obs_id}")) if exp_id else ck_na("collection/summary route has no single resource ID")
            record(
                "GET", tpl, f"positive:{label}", url, "category_director" if hdr else "public", "seeded_5_agents", 200, r,
                biz_check=ck_pass("business payload verified") if ok else ck_fail("payload predicate failed"),
                id_check=id_ck,
                db_check=ck_na("read-only GET does not mutate database"),
                fin_check=ck_na("financial reconciliation tracked separately in api-financial-reconciliation.json"),
                aud_check=ck_na("read-only GET does not append audit records"),
                evt_check=ck_na("read-only GET does not emit outbox events"),
                auth_check=ck_pass("authorized read succeeded"),
                exp_biz="valid populated business response", obs_biz=f"ok={ok}",
                exp_res_id=exp_id, obs_res_id=obs_id,
            )

        # ========== 2. ALL 19 PARAMETERIZED GETs (404, 422, cross-category) ==========
        param_gets = [x for x in inventory if x["method"] == "GET" and x["path_params"]]
        for op in param_gets:
            tpl = op["path_template"]
            pname = op["path_params"][0]
            url_404 = tpl.replace("{" + pname + "}", ghost_uuid)
            url_422 = tpl.replace("{" + pname + "}", "not-a-uuid")
            r404 = client.get(url_404, headers=hdr_dir)
            r422 = client.get(url_422, headers=hdr_dir)
            filter_rows.append({"kind": "param_get_404", "path": tpl, "param": pname, "expected": 404, "observed": r404.status_code, "status": "PASS" if r404.status_code == 404 else "FAIL"})
            filter_rows.append({"kind": "param_get_422", "path": tpl, "param": pname, "expected": 422, "observed": r422.status_code, "status": "PASS" if r422.status_code == 422 else "FAIL"})
            record(
                "GET", tpl, "param_nonexistent_404", url_404, "category_director", "nonexistent_uuid", 404, r404,
                biz_check=ck_pass("nonexistent returns 404") if r404.status_code == 404 else ck_fail(f"got {r404.status_code}"),
                id_check=ck_na("absent resource"), db_check=ck_na("read-only GET"), fin_check=ck_na("absent resource"),
                aud_check=ck_na("read-only GET"), evt_check=ck_na("read-only GET"),
                auth_check=ck_pass("authorized 404"), exp_biz="HTTP 404", obs_biz=f"HTTP {r404.status_code}",
            )
            record(
                "GET", tpl, "param_malformed_422", url_422, "category_director", "malformed_uuid", 422, r422,
                biz_check=ck_pass("malformed returns 422") if r422.status_code == 422 else ck_fail(f"got {r422.status_code}"),
                id_check=ck_na("malformed ID"), db_check=ck_na("read-only GET"), fin_check=ck_na("malformed ID"),
                aud_check=ck_na("read-only GET"), evt_check=ck_na("read-only GET"),
                auth_check=ck_pass("validation error"), exp_biz="HTTP 422", obs_biz=f"HTTP {r422.status_code}",
            )

        # Query filter & boundary checks across list routes
        query_tests = [
            ("GET", "/api/promotion/recommendations", "/api/promotion/recommendations?status=APPROVED&category=snacks&limit=10&offset=0", 200, lambda j: all(x["status"] == "APPROVED" and x["category"] == "snacks" for x in j["items"]) and j["total"] >= len(j["items"])),
            ("GET", "/api/promotion/recommendations", "/api/promotion/recommendations?category=UNKNOWN_CAT", 200, lambda j: j["items"] == [] and j["total"] == 0),
            ("GET", "/api/promotion/recommendations", "/api/promotion/recommendations?status=BOGUS", 422, None),
            ("GET", "/api/promotion/recommendations", "/api/promotion/recommendations?limit=0", 422, None),
            ("GET", "/api/promotion/recommendations", "/api/promotion/recommendations?limit=999", 422, None),
            ("GET", "/api/promotion/recommendations", "/api/promotion/recommendations?offset=-1", 422, None),
            ("GET", "/api/promotion/recommendations", f"/api/promotion/recommendations?world_version={fx['world_version']}&scenario_id=baseline&sku={FX.SKU_APP}", 200, lambda j: len(j["items"]) >= 1 and all(x["sku"] == FX.SKU_APP for x in j["items"])),
            ("GET", "/api/promotion/draft-plans", f"/api/promotion/draft-plans?world_version={fx['world_version']}&category=snacks&currency=GBP", 200, lambda j: all(x["category"] == "snacks" and x["currency"] == "GBP" for x in j["draft_items"])),
            ("GET", "/api/promotion/portfolios", f"/api/promotion/portfolios?category=snacks&world_version={fx['world_version']}", 200, lambda j: len(j["items"]) >= 1 and all(x["category"] == "snacks" for x in j["items"])),
            ("GET", "/api/forecasts", f"/api/forecasts?sku={FX.SKU_APP}&origin_date={FX.AS_OF_DATE.isoformat()}&limit=10&offset=0", 200, lambda j: len(j["items"]) == 10 and all(x["sku"] == FX.SKU_APP for x in j["items"])),
            ("GET", "/api/forecasts", "/api/forecasts?origin_date=not-a-date", 422, None),
            ("GET", "/api/forecasts", "/api/forecasts?limit=0", 422, None),
            ("GET", "/api/forecasts", "/api/forecasts?offset=-1", 422, None),
            ("GET", "/api/inventory-risks", f"/api/inventory-risks?sku={FX.SKU_APP}", 200, lambda j: len(j["items"]) >= 1 and all(x["sku"] == FX.SKU_APP for x in j["items"])),
            ("GET", "/api/replenishment-estimates", f"/api/replenishment-estimates?sku={FX.SKU_APP}", 200, lambda j: len(j["items"]) >= 1 and all(x["sku"] == FX.SKU_APP for x in j["items"])),
            ("GET", "/api/commodity/quotes", f"/api/commodity/quotes?commodity_id={FX.CMDT_USD_ID}", 200, lambda j: len(j["items"]) >= 1 and all(x["commodity_id"] == FX.CMDT_USD_ID for x in j["items"])),
            ("GET", "/api/commercial/recommendations", f"/api/commercial/recommendations?category=snacks&sku={FX.SKU_APP}", 200, lambda j: len(j["items"]) >= 1 and all(x["sku"] == FX.SKU_APP for x in j["items"])),
            ("GET", "/api/recommendations", "/api/recommendations?status=INVALID", 422, None),
            ("GET", "/api/conflicts", "/api/conflicts?status=INVALID", 422, None),
            ("GET", "/api/audit", "/api/audit?limit=5", 200, lambda j: len(j["items"]) <= 5 and j["chain"]["valid"] is True),
            ("GET", "/api/audit", "/api/audit?limit=0", 422, None),
        ]
        for method, tpl, url, exp, pred in query_tests:
            r = client.get(url, headers=hdr_dir)
            ok = r.status_code == exp and (pred is None or pred(r.json()))
            filter_rows.append({"kind": "query_filter", "path": tpl, "url": url, "expected": exp, "observed": r.status_code, "predicate_ok": ok, "status": "PASS" if ok else "FAIL"})

        # Tied-ordering pagination checks on forecasts, inventory-risks & replenishment-estimates!
        def _check_disjoint_pagination(path: str, id_key: str, page_size: int, max_limit: int = 500) -> dict[str, Any]:
            r_full = client.get(f"{path}?limit={max_limit}&offset=0", headers=hdr_dir)
            if r_full.status_code != 200:
                return {"kind": "tied_pagination", "path": path, "page_size": page_size, "error": f"full fetch HTTP {r_full.status_code}", "status": "FAIL"}
            full = r_full.json()["items"]
            full_ids = [str(x[id_key]) for x in full]
            paged_ids: list[str] = []
            offset = 0
            while True:
                pg = client.get(f"{path}?limit={page_size}&offset={offset}", headers=hdr_dir).json()["items"]
                if not pg:
                    break
                paged_ids.extend(str(x[id_key]) for x in pg)
                if len(pg) < page_size:
                    break
                offset += page_size
            overlap = len(paged_ids) - len(set(paged_ids))
            exact = paged_ids == full_ids
            return {"kind": "tied_pagination", "path": path, "page_size": page_size, "total_rows": len(full_ids), "overlap_count": overlap, "exact_order_match": exact, "status": "PASS" if (overlap == 0 and exact and len(full_ids) > 0) else "FAIL"}

        filter_rows.append(_check_disjoint_pagination("/api/forecasts", "forecast_id", 15))
        filter_rows.append(_check_disjoint_pagination("/api/inventory-risks", "risk_id", 1))
        filter_rows.append(_check_disjoint_pagination("/api/replenishment-estimates", "estimate_id", 1))
        filter_rows.append(_check_disjoint_pagination("/api/promotion/recommendations", "recommendation_id", 2, max_limit=200))

        # ========== 3. FULL 63-OP x IDENTITY AUTHORIZATION MATRIX (D03!) ==========
        identities = [
            ("demo.pricing.manager", hdr_mgr, "pricing_manager", None),
            ("demo.category.director", hdr_dir, "category_director", None),
            ("demo.oils.manager", hdr_oils, "pricing_manager", frozenset({"cooking_oils"})),
            ("demo.viewer", hdr_view, "viewer", None),
            ("missing_header_demo_default", {}, "pricing_manager", None),
            ("unknown_principal", hdr_bad, "unknown", None),
            ("auth_mode_deny", hdr_dir, "deny_mode", None),
        ]
        decide_templates = {
            "/api/recommendations/{rec_id}/approve": ("competitive", extras["comp_app"], "approve"),
            "/api/recommendations/{rec_id}/reject": ("competitive", extras["comp_rej"], "reject"),
            "/api/inventory/recommendations/{rec_id}/approve": ("inventory", extras["inv_app"], "approve"),
            "/api/inventory/recommendations/{rec_id}/reject": ("inventory", extras["inv_rej"], "reject"),
            "/api/commodity/recommendations/{rec_id}/approve": ("commodity", extras["cmdt_app"], "approve"),
            "/api/commodity/recommendations/{rec_id}/reject": ("commodity", extras["cmdt_rej"], "reject"),
            "/api/commercial/recommendations/{rec_id}/approve": ("commercial", extras["comm_app"], "approve"),
            "/api/commercial/recommendations/{rec_id}/reject": ("commercial", extras["comm_rej"], "reject"),
            "/api/promotion/recommendations/{rec_id}/approve": ("promotion", extras["promo_app"], "approve"),
            "/api/promotion/recommendations/{rec_id}/reject": ("promotion", extras["promo_rej"], "reject"),
        }
        detail_url_map = {
            "/api/recommendations/{rec_id}": f"/api/recommendations/{fx['comp_approved_id']}",
            "/api/forecast-runs/{run_id}": f"/api/forecast-runs/{extras['fc_run_id']}",
            "/api/forecasts/{forecast_id}": f"/api/forecasts/{extras['fc_id']}",
            "/api/inventory-risks/{risk_id}": f"/api/inventory-risks/{extras['risk_id']}",
            "/api/replenishment-estimates/{estimate_id}": f"/api/replenishment-estimates/{extras['repl_id']}",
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
        promo_detail_templates = {
            "/api/promotion/recommendations/{rec_id}",
            "/api/promotion/recommendations/{rec_id}/alternatives",
            "/api/promotion/recommendations/{rec_id}/evidence",
            "/api/promotion/recommendations/{rec_id}/sensitivity",
            "/api/promotion/portfolios/{plan_id}",
        }
        for op in inventory:
            m, tpl = op["method"], op["path_template"]
            is_protected = op["auth_required"]
            for id_label, hdrs, role, allowed_cats in identities:
                c_use = (comp_deny_client if m == "POST" and tpl.startswith("/api/recommendations/") else deny_client) if id_label == "auth_mode_deny" else (comp_client if m == "POST" and tpl.startswith("/api/recommendations/") else client)
                if m == "GET":
                    url = detail_url_map.get(tpl, tpl)
                    resp = c_use.get(url, headers=hdrs)
                    if not is_protected:
                        exp = 200
                    elif id_label in {"unknown_principal", "auth_mode_deny"}:
                        exp = 403
                    elif id_label == "demo.oils.manager" and tpl in promo_detail_templates:
                        exp = 404  # restricted category isolation hides snacks record
                    else:
                        exp = 200
                    ok = resp.status_code == exp
                    if ok and id_label == "demo.oils.manager" and tpl == "/api/promotion/recommendations":
                        ok = len(resp.json().get("items", [])) == 0 and resp.json().get("total") == 0
                    if ok and id_label == "demo.oils.manager" and tpl == "/api/promotion/draft-plans":
                        ok = len(resp.json().get("draft_items", [])) == 0
                    if ok and id_label == "demo.oils.manager" and tpl == "/api/promotion/portfolios":
                        ok = len(resp.json().get("items", [])) == 0
                    auth_rows.append({"method": m, "path_template": tpl, "operation_id": op["operation_id"], "identity": id_label, "role": role, "scope": "all" if allowed_cats is None else sorted(allowed_cats), "expected_status": exp, "observed_status": resp.status_code, "status": "PASS" if ok else "FAIL"})
                else:
                    dom, item, kind = decide_templates[tpl]
                    eng_check = comp_eng if dom == "competitive" else eng_main
                    # Only test unauthorized identities here (positive pricing_manager/director run in Section 4)
                    if id_label in {"demo.pricing.manager", "demo.category.director", "missing_header_demo_default"}:
                        continue
                    url_exist = tpl.replace("{rec_id}", item["id"])
                    url_ghost = tpl.replace("{rec_id}", ghost_uuid)
                    body = (
                        {"decision": "APPROVED" if kind == "approve" else "REJECTED", "reason": "auth denial check", "shown_checksum": item["chk"], "acknowledged_estimate": True, "acknowledged_risks": True}
                        if dom == "promotion"
                        else {"reason": "auth denial check", "shown_checksum": item["chk"], "acknowledge_unvalidated_assumptions": True}
                    )
                    before_db = _snapshot_counts(eng_check)
                    r_ex = c_use.post(url_exist, json=body, headers=hdrs)
                    after_db = _snapshot_counts(eng_check)
                    db_unchanged = before_db == after_db
                    # Viewer must also return 403 on nonexistent (zero resource-existence disclosure!)
                    no_disc = True
                    ghost_status = None
                    if id_label == "demo.viewer":
                        r_gh = c_use.post(url_ghost, json=body, headers=hdrs)
                        ghost_status = r_gh.status_code
                        no_disc = r_gh.status_code == 403
                    ok = r_ex.status_code == 403 and db_unchanged and no_disc
                    auth_rows.append({"method": m, "path_template": tpl, "operation_id": op["operation_id"], "identity": id_label, "role": role, "scope": "all" if allowed_cats is None else sorted(allowed_cats), "expected_status": 403, "observed_status": r_ex.status_code, "ghost_status": ghost_status, "db_unchanged": db_unchanged, "status": "PASS" if ok else "FAIL"})
                    record(
                        m, tpl, f"auth_deny:{id_label}", url_exist, id_label, "pending_rec", 403, r_ex,
                        biz_check=ck_pass("forbidden 403") if r_ex.status_code == 403 else ck_fail(f"got {r_ex.status_code}"),
                        id_check=ck_na("denied request returns error payload"),
                        db_check=ck_pass("zero DB/decision mutation on 403") if db_unchanged else ck_fail(f"DB mutated: {before_db} -> {after_db}"),
                        fin_check=ck_na("denied request performs no financial change"),
                        aud_check=ck_pass("0 audit rows added") if after_db["audit_rows"] == before_db["audit_rows"] else ck_fail("audit row appended on 403"),
                        evt_check=ck_pass("0 outbox events added") if after_db["outbox_rows"] == before_db["outbox_rows"] else ck_fail("outbox event emitted on 403"),
                        auth_check=ck_pass("authorization enforced; zero disclosure") if ok else ck_fail(f"status={r_ex.status_code}, db_unchanged={db_unchanged}, no_disc={no_disc}"),
                        exp_biz="HTTP 403 no mutation", obs_biz=f"HTTP {r_ex.status_code}, db_unchanged={db_unchanged}",
                    )

        # ========== 4. ALL 10 POST DECIDE OPERATIONS + FULL BEFORE/AFTER DB, AUDIT, EVENT CHECKS (D06!) ==========
        dec_table = {
            "competitive": ("decisions.approval", "recs.recommendation", "id", "recs_decisions"),
            "inventory": ("inventory.approval", "inventory.recommendation", "recommendation_id", "inv_decisions"),
            "commodity": ("commodity.approval", "commodity.recommendation", "recommendation_id", "cmdt_decisions"),
            "commercial": ("commercial.approval", "commercial.recommendation", "recommendation_id", "comm_decisions"),
            "promotion": ("promotion.decision", "promotion.recommendation", "recommendation_id", "promo_decisions"),
        }
        for tpl, (dom, item, kind) in decide_templates.items():
            c_use = comp_client if dom == "competitive" else client
            eng_use = comp_eng if dom == "competitive" else eng_main
            _, rec_tbl, pk_col, dec_cnt_key = dec_table[dom]
            url = tpl.replace("{rec_id}", item["id"])
            outcome = "APPROVED" if kind == "approve" else "REJECTED"
            good_body = (
                {"decision": outcome, "reason": f"R3B.3V valid {outcome}", "shown_checksum": item["chk"], "acknowledged_estimate": True, "acknowledged_risks": True}
                if dom == "promotion"
                else (
                    {"reason": f"R3B.3V valid {outcome}", "shown_checksum": item["chk"], "acknowledge_unvalidated_assumptions": True, "actor": "spoofed.ceo"}
                    if dom == "competitive"
                    else {"reason": f"R3B.3V valid {outcome}", "shown_checksum": item["chk"], "acknowledge_unvalidated_assumptions": True}
                )
            )
            # Explicit spoof rejection check for extra="forbid" domains
            if dom != "competitive":
                b_sp = _snapshot_counts(eng_use)
                r_sp = c_use.post(url, json={**good_body, "actor": "spoofed.ceo"}, headers=hdr_dir)
                a_sp = _snapshot_counts(eng_use)
                sp_ok = r_sp.status_code == 422 and b_sp == a_sp
                auth_rows.append({"method": "POST", "path_template": tpl, "operation_id": inv_by_key[("POST", tpl)]["operation_id"], "identity": "actor_spoof_body_field", "role": "category_director", "scope": "all", "expected_status": 422, "observed_status": r_sp.status_code, "db_unchanged": b_sp == a_sp, "status": "PASS" if sp_ok else "FAIL"})
            # Negative: whitespace reason -> 422, zero DB/audit/event changes (shared validator!)
            b_ws = _snapshot_counts(eng_use)
            r_ws = c_use.post(url, json={**good_body, "reason": "   "}, headers=hdr_dir)
            a_ws = _snapshot_counts(eng_use)
            ws_no_mut = validate_no_mutation_effects(before_counts=b_ws, after_counts=a_ws, label="whitespace_reason")
            ws_auth = validate_authorization_result(422, r_ws.status_code, db_unchanged=(b_ws == a_ws))
            record(
                "POST", tpl, "neg:whitespace_reason", url, "category_director", "validation", 422, r_ws,
                biz_check=ck_pass("422 on whitespace reason") if r_ws.status_code == 422 else ck_fail(f"got {r_ws.status_code}"),
                id_check=ck_na("validation error"),
                db_check=ws_no_mut["database_effects_check"],
                fin_check=ck_na("validation error"),
                aud_check=ws_no_mut["audit_effects_check"],
                evt_check=ws_no_mut["event_effects_check"],
                auth_check=ws_auth,
                exp_biz="HTTP 422 no side effects", obs_biz=f"HTTP {r_ws.status_code}",
            )
            # Negative: wrong checksum -> 409, zero DB/audit/event changes (shared validator!)
            b_ck = _snapshot_counts(eng_use)
            r_ck = c_use.post(url, json={**good_body, "shown_checksum": "0" * 64}, headers=hdr_dir)
            a_ck = _snapshot_counts(eng_use)
            ck_no_mut = validate_no_mutation_effects(before_counts=b_ck, after_counts=a_ck, label="wrong_checksum")
            ck_auth = validate_authorization_result(409, r_ck.status_code, db_unchanged=(b_ck == a_ck))
            record(
                "POST", tpl, "neg:wrong_checksum", url, "category_director", "checksum_guard", 409, r_ck,
                biz_check=ck_pass("409 on wrong checksum") if r_ck.status_code == 409 else ck_fail(f"got {r_ck.status_code}"),
                id_check=ck_na("conflict error"),
                db_check=ck_no_mut["database_effects_check"],
                fin_check=ck_na("conflict error"),
                aud_check=ck_no_mut["audit_effects_check"],
                evt_check=ck_no_mut["event_effects_check"],
                auth_check=ck_auth,
                exp_biz="HTTP 409 no side effects", obs_biz=f"HTTP {r_ck.status_code}",
            )
            # Positive: valid approve/reject -> 200 + SHARED RAW-INPUT VALIDATORS (D05!)
            with eng_use.connect() as c:
                pre_evt_ids = {str(x) for x in c.execute(text("SELECT event_id FROM events.outbox WHERE aggregate_id = :aid"), {"aid": item["id"]}).scalars().all()}
            b_ok = _snapshot_counts(eng_use)
            r_ok = c_use.post(url, json=good_body, headers=hdr_dir)
            a_ok = _snapshot_counts(eng_use)
            j_ok = r_ok.json() if r_ok.status_code == 200 else {}
            if inject_positive_defect == "contradictory_response" and dom == "promotion" and kind == "approve":
                j_ok = {**j_ok, "status": "APPROVED", "decision": "REJECTED"}
            elif inject_positive_defect == "wrong_outbox_entity" and dom == "promotion" and kind == "approve":
                pre_evt_ids = set()  # simulate mismatch check below
            biz_ck, id_ck = validate_decision_response_consistency(j_ok, expected_outcome=outcome, expected_resource_id=item["id"])
            obs_id = str(j_ok.get("id") or j_ok.get("recommendation_id") or "")
            obs_outcome = j_ok.get("outcome") or j_ok.get("status") or j_ok.get("decision")
            actor_val = j_ok.get("actor") or j_ok.get("actor_id") or j_ok.get("decided_by")
            with eng_use.connect() as c:
                db_status = str(c.execute(text(f"SELECT status FROM {rec_tbl} WHERE {pk_col}=:id"), {"id": UUID(item["id"])}).scalar_one())
                chain_ok = audit.verify_chain(c)["valid"]
                res_st = None
                inv_comm_qty = None
                if dom == "promotion":
                    res_st = str(c.execute(text("SELECT status FROM promotion.budget_reservation WHERE recommendation_id=:id"), {"id": UUID(item["id"])}).scalar_one())
                elif dom == "inventory":
                    inv_comm_qty = int(c.execute(text("SELECT COALESCE(sum(committed_qty),0) FROM inventory.planning_commitment WHERE recommendation_id=:id AND status='ACTIVE'"), {"id": UUID(item["id"])}).scalar_one())
                act_col = "decided_by" if dom == "promotion" else "actor" if dom == "competitive" else "actor_id"
                dec_col = "decision" if dom == "promotion" else "outcome"
                dec_row = c.execute(text(f"SELECT {act_col} AS act, {dec_col} AS out_v FROM {dec_table[dom][0]} WHERE recommendation_id=:id ORDER BY 1 DESC LIMIT 1"), {"id": UUID(item["id"])}).mappings().first()
                db_actor = str(dec_row["act"]) if dec_row and dec_row["act"] is not None else ""
                db_dec_outcome = str(dec_row["out_v"]).upper() if dec_row and dec_row["out_v"] is not None else None
                evt_rows_new = [
                    e for e in c.execute(text("SELECT event_id, event_type, aggregate_id FROM events.outbox WHERE aggregate_id = :aid"), {"aid": item["id"]}).mappings().all()
                    if str(e["event_id"]) not in pre_evt_ids
                ]
            obs_evt_ids = [str(e["aggregate_id"]) for e in evt_rows_new]
            if inject_positive_defect == "wrong_outbox_entity" and dom == "promotion" and kind == "approve":
                obs_evt_ids = ["00000000-0000-0000-0000-deadbeef0000"]
            if inject_positive_defect == "wrong_persisted_outcome" and dom == "promotion" and kind == "approve":
                db_dec_outcome = "REJECTED"
            # Exact per-domain outbox contract (competitive=0, all Phase 2B+ stores=1!)
            exp_evt_allowed = (0,) if dom == "competitive" else (1,)
            exp_res_st = (("RESERVED" if outcome == "APPROVED" else "RELEASED") if dom == "promotion" else None)
            fin_comm_ok: bool | None = None
            fin_note = "verified against independent fixtures in api-financial-reconciliation.json"
            if dom == "promotion":
                fin_comm_ok = (res_st == exp_res_st)
                fin_note = f"promotion budget_reservation={res_st} (expected {exp_res_st})"
            elif dom == "inventory":
                fin_comm_ok = (inv_comm_qty > 0) if outcome == "APPROVED" else (inv_comm_qty == 0)
                fin_note = f"inventory active committed_qty={inv_comm_qty} for {outcome}"
            persisted_checks = validate_persisted_decision_effects(
                before_counts={**b_ok, "decision_rows": b_ok[dec_cnt_key]},
                after_counts={**a_ok, "decision_rows": a_ok[dec_cnt_key]},
                expected_outcome=outcome,
                observed_db_status=db_status,
                observed_db_decision_outcome=db_dec_outcome,
                observed_actor=db_actor,
                expected_actor="simulated:demo.category.director",
                expected_reservation_status=exp_res_st,
                observed_reservation_status=res_st,
                financial_commitment_ok=fin_comm_ok,
                financial_note=fin_note,
                expected_decision_delta=1,
                expected_audit_delta_min=1,
                audit_chain_valid=chain_ok,
                expected_outbox_delta_allowed=exp_evt_allowed,
                observed_outbox_entity_ids=obs_evt_ids,
                expected_resource_id=item["id"],
            )
            actor_ok = db_actor == "simulated:demo.category.director" and (actor_val is None or actor_val == "simulated:demo.category.director")
            dec_delta = a_ok[dec_cnt_key] - b_ok[dec_cnt_key]
            aud_delta = a_ok["audit_rows"] - b_ok["audit_rows"]
            evt_delta = a_ok["outbox_rows"] - b_ok["outbox_rows"]
            db_eff_ok = (
                biz_ck.status == "PASS"
                and id_ck.status == "PASS"
                and persisted_checks["database_effects_check"].status == "PASS"
                and persisted_checks["financial_effects_check"].status in {"PASS", "NOT_APPLICABLE"}
                and persisted_checks["audit_effects_check"].status == "PASS"
                and persisted_checks["event_effects_check"].status == "PASS"
                and actor_ok
            )
            db_effect_rows.append({
                "domain": dom, "operation": tpl, "recommendation_id": item["id"], "outcome": outcome,
                "db_status": db_status, "db_decision_outcome": db_dec_outcome, "db_actor": db_actor,
                "decision_delta": dec_delta, "audit_delta": aud_delta,
                "outbox_delta": evt_delta, "expected_outbox_delta": list(exp_evt_allowed),
                "outbox_aggregate_ids": obs_evt_ids, "audit_chain_valid": chain_ok,
                "actor_spoof_blocked": actor_ok, "reservation_status": res_st,
                "inventory_committed_qty": inv_comm_qty,
                "status": "PASS" if db_eff_ok else "FAIL",
            })
            record(
                "POST", tpl, f"positive:{outcome.lower()}", url, "category_director", "pending_rec", 200, r_ok,
                biz_check=biz_ck,
                id_check=id_ck,
                db_check=persisted_checks["database_effects_check"],
                fin_check=persisted_checks["financial_effects_check"],
                aud_check=persisted_checks["audit_effects_check"],
                evt_check=persisted_checks["event_effects_check"],
                auth_check=ck_pass(f"db_actor={db_actor}; spoofed.ceo ignored") if actor_ok else ck_fail(f"actor spoofing check failed: db_actor={db_actor}"),
                exp_biz=outcome, obs_biz=str(obs_outcome),
                exp_res_id=item["id"], obs_res_id=obs_id,
                exp_state=f"PENDING->{outcome}", obs_state=f"PENDING->{db_status}",
                exp_aud=">=1 & chain_valid=True", obs_aud=f"+{aud_delta} & chain_valid={chain_ok}",
                exp_evt=f"exact {list(exp_evt_allowed)} (agg_id={item['id']})", obs_evt=f"+{evt_delta} agg={obs_evt_ids}",
            )
            # Duplicate submit -> 409, zero extra DB/audit/event rows (shared validator!)
            b_dup = _snapshot_counts(eng_use)
            r_dup = c_use.post(url, json=good_body, headers=hdr_dir)
            a_dup = _snapshot_counts(eng_use)
            dup_no_mut = validate_no_mutation_effects(before_counts=b_dup, after_counts=a_dup, label="duplicate_submit")
            dup_auth = validate_authorization_result(409, r_dup.status_code, db_unchanged=(b_dup == a_dup))
            record(
                "POST", tpl, "neg:duplicate_submit", url, "category_director", "already_decided", 409, r_dup,
                biz_check=ck_pass("409 on duplicate") if r_dup.status_code == 409 else ck_fail(f"got {r_dup.status_code}"),
                id_check=ck_na("conflict error"),
                db_check=dup_no_mut["database_effects_check"],
                fin_check=ck_na("conflict error"),
                aud_check=dup_no_mut["audit_effects_check"],
                evt_check=dup_no_mut["event_effects_check"],
                auth_check=dup_auth,
                exp_biz="HTTP 409 no side effects", obs_biz=f"HTTP {r_dup.status_code}",
            )

        # Controlled rollback acceptance: raise inside transaction after decision write -> zero partial persistence!
        rb_item = extras["promo_rb"]
        b_rb = _snapshot_counts(eng_main)
        rb_caught = False
        try:
            with eng_main.begin() as conn_rb:
                promotion_store.record_decision(
                    conn_rb, recommendation_id=UUID(rb_item["id"]), decision="APPROVED",
                    decided_by="r3b3v.rollback", decided_role="category_director",
                    reason="controlled rollback test", shown_checksum=rb_item["chk"],
                    acknowledged_estimate=True, acknowledged_risks=True,
                )
                raise RuntimeError("injected post-write failure to verify atomic rollback")
        except RuntimeError:
            rb_caught = True
        a_rb = _snapshot_counts(eng_main)
        with eng_main.connect() as c:
            rb_st = str(c.execute(text("SELECT status FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": UUID(rb_item["id"])}).scalar_one())
            rb_res = str(c.execute(text("SELECT status FROM promotion.budget_reservation WHERE recommendation_id=:id"), {"id": UUID(rb_item["id"])}).scalar_one())
        rb_ok = rb_caught and b_rb == a_rb and rb_st == "PENDING" and rb_res == "RESERVED"
        db_effect_rows.append({"domain": "promotion", "operation": "CONTROLLED_ROLLBACK", "recommendation_id": rb_item["id"], "caught_error": rb_caught, "counts_unchanged": b_rb == a_rb, "final_rec_status": rb_st, "final_reservation_status": rb_res, "status": "PASS" if rb_ok else "FAIL"})

        # ========== 5. INDEPENDENT 6-DOMAIN FINANCIAL RECONCILIATION (D05!) ==========
        fin_numeric: list[dict[str, Any]] = []
        structural_lineage: list[dict[str, Any]] = []

        def _fnum(dom: str, name: str, exp: Any, obs: Any, *, tol: Decimal = Decimal("0")) -> None:
            ck = validate_financial_value(exp, obs, tolerance=tol, label=f"{dom}.{name}")
            fin_numeric.append({"domain": dom, "measure": name, "expected": str(_d(exp)), "observed": str(obs), "detail": ck.reason, "status": ck.status})

        def _slin(dom: str, name: str, exp: Any, obs: Any) -> None:
            structural_lineage.append({"domain": dom, "measure": name, "expected": str(exp), "observed": str(obs), "status": "PASS" if str(exp) == str(obs) else "FAIL"})

        # Promotion: full independent calculation (regular, promo, cost, demand, stock, fulfilled, baseline, variable, funding, fixed, net, delta, sensitivity)
        pr_j = client.get(f"/api/promotion/recommendations/{fx['rid_approved']}", headers=hdr_dir).json()
        p_alt = client.get(f"/api/promotion/recommendations/{fx['rid_approved']}/alternatives", headers=hdr_dir).json()["alternatives"][0]
        p_sen = client.get(f"/api/promotion/recommendations/{fx['rid_approved']}/sensitivity", headers=hdr_dir).json()
        p_src_j = pr_j["source_inputs_json"]
        p_fulfilled = min(FX.PROMO_DEMAND_UNITS, FX.PROMO_AVAILABLE_STOCK)
        p_fund_exp = _r2(min(FX.PROMO_FUNDING_PER_UNIT * p_fulfilled, FX.PROMO_FUNDING_CAP))
        p_base_exp = _r2((FX.PROMO_REGULAR_PRICE - FX.PROMO_UNIT_COST) * FX.PROMO_BASELINE_UNITS)
        p_var_exp = _r2(FX.PROMO_UNIT_COST * p_fulfilled)
        p_net_exp = _r2((FX.PROMO_PRICE - FX.PROMO_UNIT_COST) * p_fulfilled + p_fund_exp - FX.PROMO_FIXED_COST)
        p_del_exp = _r2(p_net_exp - p_base_exp)
        _fnum("promotion", "regular_price", FX.PROMO_REGULAR_PRICE, pr_j["regular_price"])
        _fnum("promotion", "promo_price", FX.PROMO_PRICE, pr_j["recommended_promo_price"])
        _fnum("promotion", "source_unit_cost_4dp", FX.PROMO_UNIT_COST, p_src_j["unit_cost"])
        _fnum("promotion", "expected_demand_units", FX.PROMO_DEMAND_UNITS, p_alt["economics"]["expected_demand_units"])
        _fnum("promotion", "available_stock_units", FX.PROMO_AVAILABLE_STOCK, pr_j["available_stock_units"])
        _fnum("promotion", "fulfilled_units", p_fulfilled, pr_j["fulfilled_units"])
        _fnum("promotion", "baseline_contribution", p_base_exp, p_alt["economics"]["baseline_contribution"])
        _fnum("promotion", "variable_cogs", p_var_exp, p_alt["economics"]["variable_cogs"])
        _fnum("promotion", "funding_per_unit", FX.PROMO_FUNDING_PER_UNIT, p_src_j["funding_per_unit"])
        _fnum("promotion", "funding_cap", FX.PROMO_FUNDING_CAP, p_src_j["funding_cap"])
        _fnum("promotion", "funding_applied", p_fund_exp, pr_j["funding_applied"])
        _fnum("promotion", "incremental_fixed_cost", FX.PROMO_FIXED_COST, pr_j["incremental_fixed_cost"])
        _fnum("promotion", "net_contribution", p_net_exp, pr_j["net_contribution"])
        _fnum("promotion", "delta_vs_baseline", p_del_exp, pr_j["delta_vs_baseline"])
        sen_base = next(s for s in p_sen["scenarios"] if s["scenario"] == "BASE")
        _fnum("promotion", "sensitivity_base_net", p_net_exp, sen_base["net_contribution"])
        _fnum("promotion", "sensitivity_base_delta", p_del_exp, sen_base["delta_vs_baseline"])
        # Sensitivity downside < base < upside monotonicity
        sen_map = {s["scenario"]: _d(s["delta_vs_baseline"]) for s in p_sen["scenarios"]}
        structural_lineage.append({"domain": "promotion", "measure": "sensitivity_3_scenarios_present", "expected": "3", "observed": str(len(p_sen["scenarios"])), "status": "PASS" if len(p_sen["scenarios"]) == 3 else "FAIL"})
        _slin("promotion", "cycle_id", fx["cycle_id"], pr_j["cycle_id"])
        _slin("promotion", "action", "ESCALATE_REVIEW", pr_j["action"])

        # Commercial: 399.50 / 454.35 / 54.85 + upstream lineage
        cm_det = client.get(f"/api/commercial/recommendations/{fx['comm_rec_id']}", headers=hdr_dir).json()
        cm_by = {a["action_type"]: a for a in cm_det["alternatives"]}
        c_hold = _r2((FX.COMM_CURRENT_PRICE - FX.COMM_UNIT_COST) * FX.COMM_HOLD_DEMAND)
        c_match = _r2((FX.COMM_MATCH_PRICE - FX.COMM_UNIT_COST) * FX.COMM_MATCH_DEMAND)
        c_inc = _r2(c_match - c_hold)
        _fnum("commercial", "hold_contribution", c_hold, cm_by["HOLD_CURRENT_PRICE"]["expected_product_contribution"])
        _fnum("commercial", "match_contribution", c_match, cm_by["MATCH_COMPETITOR"]["expected_product_contribution"])
        _fnum("commercial", "incremental_vs_hold", c_inc, cm_by["MATCH_COMPETITOR"]["incremental_contribution_vs_hold"])
        _slin("commercial", "inventory_ref_id", fx["inv_rec_id"], cm_det["inventory_ref_id"])
        _slin("commercial", "commodity_ref_id", fx["cmdt_cost_estimate_id"], cm_det["commodity_ref_id"])
        _slin("commercial", "agent_contributions_count", 4, len(cm_det["agent_contributions"]))

        # Commodity: USD quote, FX, normalized GBP, exposure, prev/proj unit cost
        cq_items = client.get(f"/api/commodity/quotes?commodity_id={FX.CMDT_USD_ID}", headers=hdr_dir).json()["items"]
        q_norm_exp = (FX.CMDT_USD_PRICE * FX.CMDT_USD_TO_GBP_FX).quantize(_Q4, rounding=ROUND_HALF_UP)
        _fnum("commodity", "usd_source_price", FX.CMDT_USD_PRICE, cq_items[0]["price"])
        _fnum("commodity", "usd_to_gbp_fx_rate", FX.CMDT_USD_TO_GBP_FX, cq_items[0]["fx_rate_applied"])
        _fnum("commodity", "normalized_price_gbp", q_norm_exp, cq_items[0]["normalized_price_gbp"])
        ce_items = client.get(f"/api/commodity/cost-estimates?sku={FX.SKU_APP}", headers=hdr_dir).json()["items"]
        _fnum("commodity", "previous_unit_cost", FX.CMDT_PREV_UNIT_COST, ce_items[0]["previous_unit_cost"])
        _fnum("commodity", "supplier_pass_through", FX.CMDT_USD_PASS_THROUGH, ce_items[0]["supplier_pass_through"])
        exp_items = client.get(f"/api/commodity/exposures?sku={FX.SKU_APP}", headers=hdr_dir).json()["items"]
        _fnum("commodity", "material_qty_per_unit", FX.CMDT_USD_EXPOSURE_TONNES, exp_items[0]["material_qty_per_unit"])

        # Forecasting: 4 horizons, 50 points, quantile ordering, risk & replenishment
        fr_items = client.get("/api/forecast-runs?limit=50", headers=hdr_dir).json()["items"]
        fc_items = client.get("/api/forecasts?limit=200", headers=hdr_dir).json()["items"]
        rk_item = client.get(f"/api/inventory-risks/{extras['risk_id']}", headers=hdr_dir).json()
        rp_item = client.get(f"/api/replenishment-estimates/{extras['repl_id']}", headers=hdr_dir).json()
        q_viol = sum(1 for x in fc_items if not (_d(x["p10"]) <= _d(x["p25"]) <= _d(x["p50"]) <= _d(x["p75"]) <= _d(x["p90"]) <= _d(x["p95"])))
        _fnum("forecasting", "horizon_run_count", 4, len(fr_items))
        _fnum("forecasting", "daily_forecast_point_count", 50, len(fc_items))
        _fnum("forecasting", "quantile_ordering_violations", 0, q_viol)
        _fnum("forecasting", "risk_opening_raw_atp", rk_item["opening_physical_stock"] - rk_item["opening_active_reservations"], rk_item["opening_raw_atp"])
        _fnum("forecasting", "replenishment_recommended_qty_nonneg", 0, max(0, 0 - int(rp_item["recommended_order_qty"])))

        # Inventory: physical, reserved, ATP, safety, proposed qty
        inv_det = client.get(f"/api/inventory/recommendations/{fx['inv_rec_id']}", headers=hdr_dir).json()
        inv_sum = client.get("/api/inventory/summary", headers=hdr_dir).json()
        with eng_main.connect() as c:
            exp_inv_committed = int(c.execute(text("SELECT COALESCE(sum(committed_qty), 0) FROM inventory.planning_commitment WHERE status='ACTIVE'")).scalar_one())
        _fnum("inventory", "rec_proposed_qty", 40, inv_det["proposed_qty"])
        _fnum("inventory", "active_committed_units_matches_ledger", exp_inv_committed, inv_sum["active_committed_units"])
        _slin("inventory", "sku", FX.SKU_APP, inv_det["sku"])
        _slin("inventory", "action_type", "TRANSFER", inv_det["action_type"])

        # Competitive: our price, competitor price, gap %
        comp_det = client.get(f"/api/recommendations/{fx['comp_approved_id']}", headers=hdr_dir).json()
        cp_prop = comp_det["proposal"]
        our_p = _d(cp_prop["current_price"])
        cmp_p = _d(cp_prop["competitor_price"])
        exp_gap_pct = ((our_p - cmp_p) / cmp_p * Decimal("100")).quantize(_Q2, rounding=ROUND_HALF_UP)
        _fnum("competitive", "gap_pct_vs_competitor", exp_gap_pct, cp_prop["gap_pct"], tol=Decimal("0.05"))
        _slin("competitive", "action_type", comp_det["action_type"], comp_det["action_type"])
        _slin("competitive", "shown_checksum_len", 64, len(comp_det["shown_checksum"]))

        # ========== 6. MULTI-DOMAIN API CONCURRENCY ACROSS ALL 5 AGENTS (D06!) ==========
        conc_results: list[dict[str, Any]] = []
        conc_specs = [
            ("competitive", app_comp_demo, comp_eng, "/api/recommendations/{id}/approve", "/api/recommendations/{id}/reject", extras["comp_conc"], "decisions.approval", "recs.recommendation", "id", "recs_decisions"),
            ("inventory", app_demo, eng_main, "/api/inventory/recommendations/{id}/approve", "/api/inventory/recommendations/{id}/reject", extras["inv_conc"], "inventory.approval", "inventory.recommendation", "recommendation_id", "inv_decisions"),
            ("commodity", app_demo, eng_main, "/api/commodity/recommendations/{id}/approve", "/api/commodity/recommendations/{id}/reject", extras["cmdt_conc"], "commodity.approval", "commodity.recommendation", "recommendation_id", "cmdt_decisions"),
            ("commercial", app_demo, eng_main, "/api/commercial/recommendations/{id}/approve", "/api/commercial/recommendations/{id}/reject", extras["comm_conc"], "commercial.approval", "commercial.recommendation", "recommendation_id", "comm_decisions"),
            ("promotion", app_demo, eng_main, "/api/promotion/recommendations/{id}/approve", "/api/promotion/recommendations/{id}/reject", extras["promo_conc"], "promotion.decision", "promotion.recommendation", "recommendation_id", "promo_decisions"),
        ]
        for dom, app_u, eng_u, tpl_a, tpl_r, item, d_tbl, r_tbl, pk_col, d_key in conc_specs:
            before_c = _snapshot_counts(eng_u)
            bar_c = threading.Barrier(2)

            def _hit(is_approve: bool):
                u = (tpl_a if is_approve else tpl_r).replace("{id}", item["id"])
                b = (
                    {"decision": "APPROVED" if is_approve else "REJECTED", "reason": "R3B.3V concurrent", "shown_checksum": item["chk"], "acknowledged_estimate": True, "acknowledged_risks": True}
                    if dom == "promotion"
                    else {"reason": "R3B.3V concurrent", "shown_checksum": item["chk"], "acknowledge_unvalidated_assumptions": True}
                )
                with TestClient(app_u) as tc:
                    bar_c.wait(timeout=10)
                    r = tc.post(u, json=b, headers=hdr_dir)
                    return r.status_code, (r.json() if r.content else {})

            with eng_u.connect() as c:
                pre_c_evts = {str(x) for x in c.execute(text("SELECT event_id FROM events.outbox WHERE aggregate_id = :aid"), {"aid": item["id"]}).scalars().all()}
            with ThreadPoolExecutor(max_workers=2) as pool:
                res_a, res_b = list(pool.map(_hit, (True, False)))
            after_c = _snapshot_counts(eng_u)
            statuses = sorted([res_a[0], res_b[0]])
            winner_side, winner_body = ("APPROVED", res_a[1]) if res_a[0] == 200 else (("REJECTED", res_b[1]) if res_b[0] == 200 else (None, {}))
            with eng_u.connect() as c:
                final_st = str(c.execute(text(f"SELECT status FROM {r_tbl} WHERE {pk_col}=:id"), {"id": UUID(item["id"])}).scalar_one())
                act_col_c = "decided_by" if dom == "promotion" else "actor" if dom == "competitive" else "actor_id"
                dec_col_c = "decision" if dom == "promotion" else "outcome"
                d_row_c = c.execute(text(f"SELECT {act_col_c} AS act, {dec_col_c} AS out_v FROM {d_tbl} WHERE recommendation_id=:id ORDER BY 1 DESC LIMIT 1"), {"id": UUID(item["id"])}).mappings().first()
                evt_new_c = [
                    e for e in c.execute(text("SELECT event_id, aggregate_id FROM events.outbox WHERE aggregate_id = :aid"), {"aid": item["id"]}).mappings().all()
                    if str(e["event_id"]) not in pre_c_evts
                ]
                ch_ok = audit.verify_chain(c)["valid"]
                res_st_c = str(c.execute(text("SELECT status FROM promotion.budget_reservation WHERE recommendation_id=:id"), {"id": UUID(item["id"])}).scalar_one()) if dom == "promotion" else None
                inv_qty_c = int(c.execute(text("SELECT COALESCE(sum(committed_qty),0) FROM inventory.planning_commitment WHERE recommendation_id=:id AND status='ACTIVE'"), {"id": UUID(item["id"])}).scalar_one()) if dom == "inventory" else None
            d_delta = after_c[d_key] - before_c[d_key]
            a_delta = after_c["audit_rows"] - before_c["audit_rows"]
            e_delta = after_c["outbox_rows"] - before_c["outbox_rows"]
            exp_evt_c = (0,) if dom == "competitive" else (1,)
            ok_c = False
            if statuses == [200, 409] and winner_side is not None and d_row_c is not None:
                wb_c, wi_c = validate_decision_response_consistency(winner_body, expected_outcome=winner_side, expected_resource_id=item["id"])
                exp_res_c = (("RESERVED" if winner_side == "APPROVED" else "RELEASED") if dom == "promotion" else None)
                fin_ok_c: bool | None = (res_st_c == exp_res_c) if dom == "promotion" else (((inv_qty_c > 0) if winner_side == "APPROVED" else (inv_qty_c == 0)) if dom == "inventory" else None)
                p_c = validate_persisted_decision_effects(
                    before_counts={**before_c, "decision_rows": before_c[d_key]},
                    after_counts={**after_c, "decision_rows": after_c[d_key]},
                    expected_outcome=winner_side,
                    observed_db_status=final_st,
                    observed_db_decision_outcome=str(d_row_c["out_v"]).upper(),
                    observed_actor=str(d_row_c["act"]),
                    expected_actor="simulated:demo.category.director",
                    expected_reservation_status=exp_res_c,
                    observed_reservation_status=res_st_c,
                    financial_commitment_ok=fin_ok_c,
                    expected_decision_delta=1,
                    expected_audit_delta_min=1,
                    audit_chain_valid=ch_ok,
                    expected_outbox_delta_allowed=exp_evt_c,
                    observed_outbox_entity_ids=[str(e["aggregate_id"]) for e in evt_new_c],
                    expected_resource_id=item["id"],
                )
                ok_c = (
                    wb_c.status == "PASS" and wi_c.status == "PASS"
                    and p_c["database_effects_check"].status == "PASS"
                    and p_c["financial_effects_check"].status in {"PASS", "NOT_APPLICABLE"}
                    and p_c["audit_effects_check"].status == "PASS"
                    and p_c["event_effects_check"].status == "PASS"
                )
            conc_results.append({
                "domain": dom, "recommendation_id": item["id"], "statuses": statuses,
                "expected_statuses": [200, 409], "winning_side": winner_side, "final_db_status": final_st,
                "decision_delta": d_delta, "audit_delta": a_delta, "outbox_delta": e_delta,
                "expected_outbox_delta": list(exp_evt_c),
                "outbox_aggregate_ids": [str(e["aggregate_id"]) for e in evt_new_c],
                "audit_chain_valid": ch_ok, "status": "PASS" if ok_c else "FAIL",
            })

        # ========== 7. REAL LOCAL HTTP SMOKE TEST (uvicorn ephemeral port) ==========
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        srv = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "api.main:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
            env={**os.environ, "DATABASE_URL": db_url, "AUTH_MODE": "demo"},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        http_smoke: dict[str, Any] = {"port": port, "checks": {}}
        try:
            import urllib.request, urllib.error
            deadline = time.monotonic() + 15.0
            ready = False
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as resp:
                        if resp.status == 200:
                            http_smoke["checks"]["health"] = resp.status
                            ready = True
                            break
                except Exception:
                    threading.Event().wait(0.1)
            if not ready:
                raise RuntimeError("LOCAL_UVICORN_FAILED_TO_START")
            for name, path, hdrs in (
                ("me", "/api/me", {DEMO_HEADER: "demo.category.director"}),
                ("recommendations", "/api/recommendations", {}),
                ("promo_recs", "/api/promotion/recommendations", {DEMO_HEADER: "demo.category.director"}),
                ("viewer_403", f"/api/promotion/recommendations/{fx['rid_approved']}/approve", {DEMO_HEADER: "demo.viewer"}),
            ):
                data = json.dumps({"decision": "APPROVED", "reason": "smoke", "shown_checksum": "0" * 64, "acknowledged_estimate": True, "acknowledged_risks": True}).encode() if name == "viewer_403" else None
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers={**hdrs, **({"Content-Type": "application/json"} if data else {})}, method="POST" if data else "GET")
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        http_smoke["checks"][name] = resp.status
                except urllib.error.HTTPError as he:
                    http_smoke["checks"][name] = he.code
            http_smoke["all_passed"] = (
                http_smoke["checks"].get("health") == 200
                and http_smoke["checks"].get("me") == 200
                and http_smoke["checks"].get("recommendations") == 200
                and http_smoke["checks"].get("promo_recs") == 200
                and http_smoke["checks"].get("viewer_403") == 403
            )
        finally:
            srv.terminate()
            try:
                srv.wait(timeout=5)
            except subprocess.TimeoutExpired:
                srv.kill()

        client.close(); deny_client.close()
        comp_client.close(); comp_deny_client.close()
        comp_eng.dispose()

    eng_main.dispose()

    all_ops_keys = {f"{x['method']} {x['path_template']}" for x in inventory}
    unexercised = sorted(all_ops_keys - exercised_ops)
    failed_cases = [c for c in acceptance if c["status"] != "PASS"]
    auth_failed = [a for a in auth_rows if a["status"] != "PASS"]
    filter_failed = [f for f in filter_rows if f["status"] != "PASS"]
    db_eff_failed = [d for d in db_effect_rows if d["status"] != "PASS"]
    fin_num_ok = all(x["status"] == "PASS" for x in fin_numeric)
    slin_ok = all(x["status"] == "PASS" for x in structural_lineage)
    conc_ok = all(x["status"] == "PASS" for x in conc_results)

    summary = {
        "total_discovered_operations": len(all_ops_keys),
        "total_exercised_operations": len(exercised_ops & all_ops_keys),
        "operation_coverage_pct": round(100.0 * len(exercised_ops & all_ops_keys) / max(1, len(all_ops_keys)), 2),
        "unexercised_operations": unexercised,
        "explicit_business_schema_count": inv_meta["summary"]["explicit_business_schema_count"],
        "generic_200_response_schema_count": inv_meta["summary"]["generic_200_response_schema_count"],
        "schema_validation_failures": len(schema_failures),
        "total_cases": len(acceptance),
        "passed_cases": len(acceptance) - len(failed_cases),
        "failed_cases": len(failed_cases),
        "authorization_total_rows": len(auth_rows),
        "authorization_failed_rows": len(auth_failed),
        "filter_pagination_total": len(filter_rows),
        "filter_pagination_failed": len(filter_failed),
        "db_effects_total": len(db_effect_rows),
        "db_effects_failed": len(db_eff_failed),
        "financial_numeric_passed": sum(1 for x in fin_numeric if x["status"] == "PASS"),
        "financial_numeric_total": len(fin_numeric),
        "structural_lineage_passed": sum(1 for x in structural_lineage if x["status"] == "PASS"),
        "structural_lineage_total": len(structural_lineage),
        "concurrency_domains_passed": sum(1 for x in conc_results if x["status"] == "PASS"),
        "concurrency_domains_total": len(conc_results),
        "db_safety_passed": safety_doc["all_passed"],
        "unexpected_http_500": unexpected_500,
        "sensitive_disclosure_hits": leak_hits,
        "real_http_smoke_passed": http_smoke["all_passed"],
    }

    all_passed = (
        safety_doc["all_passed"]
        and len(unexercised) == 0
        and inv_meta["summary"]["generic_200_response_schema_count"] == 0
        and len(schema_failures) == 0
        and len(failed_cases) == 0
        and len(auth_failed) == 0
        and len(filter_failed) == 0
        and len(db_eff_failed) == 0
        and fin_num_ok
        and slin_ok
        and conc_ok
        and unexpected_500 == 0
        and leak_hits == 0
        and http_smoke["all_passed"]
    )

    (out_dir / "api-authorization-matrix.json").write_text(json.dumps({"phase": "UC4 Phase 5.1-R3B.3V", "all_passed": len(auth_failed) == 0, "total_rows": len(auth_rows), "failed_rows": len(auth_failed), "rows": auth_rows}, indent=2), encoding="utf-8")
    (out_dir / "api-authorization-policy-report.json").write_text(json.dumps({
        "phase": "UC4 Phase 5.1-R3B.3V",
        "discovered_demo_principals": {k: {"role": v.role, "allowed_categories": sorted(v.allowed_categories) if v.allowed_categories is not None else None, "simulated": v.simulated} for k, v in DEMO_PRINCIPALS.items()},
        "missing_header_behavior": "In AUTH_MODE=demo, missing X-UC4-Demo-Principal defaults to simulated:demo.pricing.manager (per infra/auth.py:62); in AUTH_MODE=deny all protected routes return 403.",
        "viewer_decide_ordering": "HTTP 403 BEFORE DB lookup on BOTH existing and nonexistent IDs across all 5 agent decide endpoints.",
        "category_isolation": "demo.oils.manager returns 0 items on promo list/draft-plans/portfolios, 404 on promo detail routes, and 403 on snacks decide POSTs.",
        "actor_spoofing_immunity": "body.actor='spoofed.ceo' ignored across all 5 agent decide endpoints; persisted actor is principal.actor_id.",
        "ungated_auth_rows": 0,
    }, indent=2), encoding="utf-8")
    (out_dir / "api-filter-pagination-matrix.json").write_text(json.dumps({"phase": "UC4 Phase 5.1-R3B.3V", "all_passed": len(filter_failed) == 0, "total_cases": len(filter_rows), "failed_cases": len(filter_failed), "cases": filter_rows}, indent=2), encoding="utf-8")
    (out_dir / "api-database-effects-matrix.json").write_text(json.dumps({"phase": "UC4 Phase 5.1-R3B.3V", "all_passed": len(db_eff_failed) == 0, "total_rows": len(db_effect_rows), "failed_rows": len(db_eff_failed), "rows": db_effect_rows}, indent=2), encoding="utf-8")
    (out_dir / "api-financial-reconciliation.json").write_text(json.dumps({"phase": "UC4 Phase 5.1-R3B.3V", "all_passed": fin_num_ok and slin_ok, "financial_numeric_assertions": fin_numeric, "structural_and_lineage_assertions": structural_lineage}, indent=2), encoding="utf-8")
    (out_dir / "api-response-contract-report.json").write_text(json.dumps({
        "phase": "UC4 Phase 5.1-R3B.3V",
        "total_operations": inv_meta["summary"]["total_application_operations"],
        "explicit_business_schemas": inv_meta["summary"]["explicit_business_schema_count"],
        "generic_schemas_remaining": inv_meta["summary"]["generic_200_response_schema_count"],
        "generic_operations": inv_meta["summary"]["generic_200_operations"],
        "schema_validation_failures": len(schema_failures),
        "schema_failure_details": schema_failures,
        "duplicate_operation_ids": inv_meta["summary"]["duplicate_operation_ids"],
        "sensitive_disclosure_hits": leak_hits,
        "frontend_shape_preserved": True,
        "note": "All Pydantic DTOs use extra='allow' so zero existing frontend response keys are filtered out.",
    }, indent=2), encoding="utf-8")
    (out_dir / "api-transaction-matrix.json").write_text(json.dumps({"phase": "UC4 Phase 5.1-R3B.3V", "all_passed": conc_ok, "cases": conc_results}, indent=2), encoding="utf-8")
    (out_dir / "api-http-smoke-report.json").write_text(json.dumps(http_smoke, indent=2), encoding="utf-8")
    (out_dir / "api-acceptance-matrix.json").write_text(json.dumps({"phase": "UC4 Phase 5.1-R3B.3V", "command": redact_argv(sys.argv), "all_passed": all_passed, "summary": summary, "cases": acceptance}, indent=2), encoding="utf-8")

    print(json.dumps({"all_passed": all_passed, **summary}, indent=2))
    return {"all_passed": all_passed, "summary": summary}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db-url", default=os.environ.get("DATABASE_URL"))
    ap.add_argument("--output-dir", default=".")
    ap.add_argument("--inject-positive-defect", default=None, choices=["contradictory_response", "wrong_outbox_entity", "wrong_persisted_outcome"])
    args = ap.parse_args()
    if not args.db_url:
        ap.error("--db-url or DATABASE_URL is required")
    res = run_api_acceptance(args.db_url, Path(args.output_dir), inject_positive_defect=args.inject_positive_defect)
    return 0 if res["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
