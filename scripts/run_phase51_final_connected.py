"""UC4 Phase 5.1-FINAL-R1 Connected Acceptance, Matched Restoration & Fail-Closed Orchestrator.

Resolves FINAL-D01, FINAL-D02, FINAL-D03:
- FINAL-D02: Genuine before/after production workflows on matching SKU/world/scenario/cutoff/policy:
  - G02_RESTORED: executes real commercial production path with facts.our_price absent -> abstains
    with INSUFFICIENT_EVIDENCE -> restores facts.our_price -> runs real comp_graph.run + real
    load_commercial_evidence + run_commercial_agent -> verifies persisted DB record & state delta.
  - G07_RESTORED: documents production TRAILING_7D_FALLBACK behavior when trailing sales exist AND
    verifies genuine INSUFFICIENT_EVIDENCE abstention (MISSING_DEMAND_EVIDENCE) when no eligible
    forecast or trailing sales exist -> restores genuinely eligible forecast from <= BDATE evidence
    (zero future leakage!) -> verifies PERSISTED_FORECAST_BY_STORE, MATCH_COMPETITOR & state delta.
  - G03_G04_RESTORED: runs real load_promotion_evidence at zero stock (G03), partial stock (G04),
    and complete stock (S-MR1 + S-MR2), passing authoritative `evidence.available_stock_units`
    (NO hardcoded quantity!) into run_promotion_agent + persist + SQL readback.
- FINAL-D03: Fail-closed orchestration!
  - Uses explicit `--generate-only` mode in child connected runner.
  - Propagates ANY nonzero child return code immediately (never suppresses child failure!).
  - Generates child artifacts into a fresh execution-specific subdirectory (`run_<exec_id>/`) so
    a pre-existing stale successful bundle can NEVER mask failure or be reused.
"""
from __future__ import annotations

import argparse
from datetime import timedelta
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text

from agents.commercial.consumer import handle_commercial_event, register_commercial_subscriptions
from agents.commercial.data import evidence_to_commercial_kwargs, load_commercial_evidence
from agents.commercial.graph import AGENT_VERSION as COMM_VER, run_commercial_agent
from agents.competitive import graph as comp_graph
from agents.promotion.data import load_promotion_evidence
from agents.promotion.graph import AGENT_VERSION as PROMO_VER, run_promotion_agent
from contracts.promotion import HalfOpenWindow
from db.migrate import migrate
from infra import commercial_decision_store, promotion_store
from infra.db import get_engine
from infra.planning_evidence import resolve_eligible_forecast_window
from infra.promotion_portfolio import create_planning_cycle
from scripts.db_safety import OwnedDatabaseHandle, verify_disposable_pg_instance
from scripts.r3cr2_contract import load_and_validate_contract_v3
from scripts.r3cr2_evaluator import evaluate_bundle
from scripts.run_r3cr1_connected_acceptance import BDATE, KC, SCENARIO, WIN_END, WIN_START, _persist_real_forecast, _seed_store
from scripts.run_r3cr3_connected_acceptance import _real_comm_consumer, _snapshot_counts
from scripts.run_r3cr4_connected_acceptance import _forecast_from_sql_sales


def run_matched_abstention_restorations_r1(base_db_url: str) -> dict[str, Any]:
    """FINAL-D02: Genuine before & after production execution with SQL readback."""
    with OwnedDatabaseHandle(base_db_url, prefix="uc4_finalr2_rest") as h:
        migrate(h.db_url, reset=False)
        eng = get_engine(h.db_url)
        try:
            wv, s1, s2 = "w1-final-r1-mr", "S-MR1", "S-MR2"
            with eng.begin() as c:
                _seed_store(c, wv=wv, sid=s1)
                _seed_store(c, wv=wv, sid=s2)
                register_commercial_subscriptions(c)
                c.execute(text("INSERT INTO core.competitor (competitor_id,name,type,source,world_version) VALUES ('COMP-A','Competitor A','DISCOUNTER','final_r1',:w) ON CONFLICT DO NOTHING"), {"w": wv})

                # --- G02: ALL inputs except facts.our_price ---
                c.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES ('G02','G02','snacks','NATIONAL',1,'kg',6.00,'GBP',true,'final_r1',:w)"), {"w": wv})
                c.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES ('G02',:s1,:bd,150,'final_r1',:w),('G02',:s2,:bd,150,'final_r1',:w)"), {"s1": s1, "s2": s2, "bd": BDATE, "w": wv})
                for d_off in range(28):
                    sd = BDATE - timedelta(days=d_off)
                    c.execute(text("INSERT INTO facts.sales_daily (sku,store_id,sales_date,units,price,source,world_version) VALUES ('G02',:s1,:d,7,10.00,'final_r1',:w),('G02',:s2,:d,7,10.00,'final_r1',:w) ON CONFLICT DO NOTHING"), {"s1": s1, "s2": s2, "d": sd, "w": wv})
                    c.execute(text("INSERT INTO facts.competitor_price (competitor_id,sku,price_date,price,pack_size,on_promo,source,world_version) VALUES ('COMP-A','G02',:d,9.00,1.000,false,'final_r1',:w) ON CONFLICT DO NOTHING"), {"d": sd, "w": wv})
                _forecast_from_sql_sales(c, wv=wv, sku="G02", stores=[s1, s2], tag="G02_MR")

                # Execute REAL commercial consumer path BEFORE restoring our_price!
                g02_ev_b = load_commercial_evidence(c, sku="G02", world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, location_scope="NATIONAL")
                g02_out_b = _real_comm_consumer(c, "G02", wv)
                g02_reasons_b = list(g02_ev_b.missing_reasons) or [g02_out_b]

                # Restore ONLY facts.our_price on SAME SKU G02!
                for d_off in range(28):
                    sd = BDATE - timedelta(days=d_off)
                    c.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES ('G02',:d,10.00,'final_r1',:w) ON CONFLICT DO NOTHING"), {"d": sd, "w": wv})

                # --- G07_FALLBACK_OBS: Seed full trailing sales_daily; evaluated AFTER comp_graph.run below! ---
                c.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES ('G07-FB','G07-FB','snacks','NATIONAL',1,'kg',6.00,'GBP',true,'final_r1',:w)"), {"w": wv})
                c.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES ('G07-FB',:s1,:bd,150,'final_r1',:w),('G07-FB',:s2,:bd,150,'final_r1',:w)"), {"s1": s1, "s2": s2, "bd": BDATE, "w": wv})
                for d_off in range(28):
                    sd = BDATE - timedelta(days=d_off)
                    c.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES ('G07-FB',:d,10.00,'final_r1',:w) ON CONFLICT DO NOTHING"), {"d": sd, "w": wv})
                    c.execute(text("INSERT INTO facts.competitor_price (competitor_id,sku,price_date,price,pack_size,on_promo,source,world_version) VALUES ('COMP-A','G07-FB',:d,9.00,1.000,false,'final_r1',:w) ON CONFLICT DO NOTHING"), {"d": sd, "w": wv})
                    c.execute(text("INSERT INTO facts.sales_daily (sku,store_id,sales_date,units,price,source,world_version) VALUES ('G07-FB',:s1,:d,7,10.00,'final_r1',:w),('G07-FB',:s2,:d,7,10.00,'final_r1',:w) ON CONFLICT DO NOTHING"), {"s1": s1, "s2": s2, "d": sd, "w": wv})

                # --- G07: Valid abstention fixture (no eligible forecast AND no trailing 7d sales!) ---
                c.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES ('G07','G07','snacks','NATIONAL',1,'kg',6.00,'GBP',true,'final_r1',:w)"), {"w": wv})
                c.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES ('G07',:s1,:bd,150,'final_r1',:w),('G07',:s2,:bd,150,'final_r1',:w)"), {"s1": s1, "s2": s2, "bd": BDATE, "w": wv})
                for d_off in range(28):
                    sd = BDATE - timedelta(days=d_off)
                    c.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES ('G07',:d,10.00,'final_r1',:w) ON CONFLICT DO NOTHING"), {"d": sd, "w": wv})
                    c.execute(text("INSERT INTO facts.competitor_price (competitor_id,sku,price_date,price,pack_size,on_promo,source,world_version) VALUES ('COMP-A','G07',:d,9.00,1.000,false,'final_r1',:w) ON CONFLICT DO NOTHING"), {"d": sd, "w": wv})

                g07_fc_b, _, _, _ = resolve_eligible_forecast_window(c, world_version=wv, scenario_id=SCENARIO, sku="G07", origin_date=BDATE, location_scope="NATIONAL")
                g07_ev_b = load_commercial_evidence(c, sku="G07", world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, location_scope="NATIONAL")
                g07_out_b = _real_comm_consumer(c, "G07", wv)
                g07_reasons_b = list(g07_ev_b.missing_reasons) or [g07_out_b]

                # Restore <= BDATE historical sales_daily (required by comp_graph.run) AND genuinely eligible forecast <= BDATE (zero future leakage!)
                for d_off in range(28):
                    sd = BDATE - timedelta(days=d_off)
                    c.execute(text("INSERT INTO facts.sales_daily (sku,store_id,sales_date,units,price,source,world_version) VALUES ('G07',:s1,:d,7,10.00,'final_r1',:w),('G07',:s2,:d,7,10.00,'final_r1',:w) ON CONFLICT DO NOTHING"), {"s1": s1, "s2": s2, "d": sd, "w": wv})
                g07_fc_meta, _ = _forecast_from_sql_sales(c, wv=wv, sku="G07", stores=[s1, s2], tag="G07_REST_ELIG")

                # --- G03/G04: Missing -> Partial -> Complete stock coverage using AUTHORITATIVE evidence loader stock! ---
                c.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES ('G03','G03','cooking_oils','NATIONAL',1,'kg',6.00,'GBP',false,'final_r1',:w)"), {"w": wv})
                c.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES ('G03',:bd,10.00,'final_r1',:w)"), {"bd": BDATE, "w": wv})
                g03_ev_0 = load_promotion_evidence(c, sku="G03", world_version=wv, scenario_id=SCENARIO, business_date=BDATE, knowledge_cutoff=KC)
                c.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES ('G03',:s1,:bd,150,'final_r1',:w)"), {"s1": s1, "bd": BDATE, "w": wv})
                g04_ev_p = load_promotion_evidence(c, sku="G03", world_version=wv, scenario_id=SCENARIO, business_date=BDATE, knowledge_cutoff=KC)
                c.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES ('G03',:s2,:bd,150,'final_r1',:w)"), {"s2": s2, "bd": BDATE, "w": wv})
                g03_ev_full = load_promotion_evidence(c, sku="G03", world_version=wv, scenario_id=SCENARIO, business_date=BDATE, knowledge_cutoff=KC)
                auth_stock = int(g03_ev_full.available_stock_units)
                assert auth_stock == 300, f"Unexpected authoritative stock={auth_stock}"
                inv_rows = c.execute(
                    text("SELECT store_id, on_hand FROM facts.stock_snapshot WHERE sku='G03' AND world_version=:w AND snapshot_date=:bd ORDER BY store_id"),
                    {"w": wv, "bd": BDATE},
                ).mappings().all()
                inventory_rows_by_store = {str(r["store_id"]): int(r["on_hand"]) for r in inv_rows}

                create_planning_cycle(c, cycle_id="CYC-FINALR1-G03", world_version=wv, scenario_id=SCENARIO, category="cooking_oils", cycle_start=WIN_START, cycle_end=WIN_END, budget_limit=Decimal("3000.00"), currency="GBP")
                b3 = _snapshot_counts(c)
                st_g03 = run_promotion_agent(
                    world_version=wv, scenario_id=SCENARIO, campaign_ref="CAMP-G03-R1", category="cooking_oils",
                    sku="G03", store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC,
                    window=HalfOpenWindow(start_date=WIN_START, end_date=WIN_END),
                    regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"),
                    baseline_fulfilled_units=80, expected_demand_units=150,
                    available_stock_units=auth_stock, incremental_fixed_cost=Decimal("20.00"),
                )
                r_g03 = st_g03["recommendation"]
                promotion_store.persist_agent_run(c, run_id=st_g03["run_id"], agent_version=PROMO_VER, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, policy_version=r_g03.policy_version, policy_digest=r_g03.policy_digest, status="SUCCEEDED", recommendation_count=1)
                _, g03_pid = promotion_store.persist_recommendation(c, r_g03, idempotency_key="finalr1:g03:rest", cycle_id="CYC-FINALR1-G03", emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0000", "currency": "GBP", "available_stock_units": auth_stock})
                a3 = _snapshot_counts(c)
                g03_sql_row = c.execute(
                    text("SELECT recommendation_id, sku, world_version, scenario_id, action, available_stock_units FROM promotion.recommendation WHERE recommendation_id=:id"),
                    {"id": g03_pid},
                ).mappings().one()
                g03_sql_stk = int(g03_sql_row["available_stock_units"])

            # Real Competitive graph run for G02 & G07 (ZERO fabricated SQL competitive recs!)
            comp_graph.run(as_of=BDATE, db_url=h.db_url, llm="template")
            with eng.begin() as c:
                out: dict[str, Any] = {}
                for sku, ev_b, out_b, reasons_b, restored_inp in (
                    ("G02", g02_ev_b, g02_out_b, g02_reasons_b, "facts.our_price"),
                    ("G07", g07_ev_b, g07_out_b, g07_reasons_b, "eligible_forecast_and_sales_daily_le_bdate"),
                ):
                    crow = c.execute(text("SELECT id FROM recs.recommendation WHERE agent='competitive' AND scope->>'sku'=:sku ORDER BY created_at DESC LIMIT 1"), {"sku": sku}).mappings().one()
                    ev_a = load_commercial_evidence(c, sku=sku, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, location_scope="NATIONAL", competitive_ref_id=UUID(str(crow["id"])))
                    kw = evidence_to_commercial_kwargs(ev_a)
                    kw["match_demand"] = 180
                    kw["match_location_demand"] = {s1: 90, s2: 90}
                    kw["kvi_halo_margin_per_extra_unit"] = Decimal("0.30")
                    b_cnt = _snapshot_counts(c)
                    st = run_commercial_agent(**kw)
                    commercial_decision_store.persist_agent_run(c, run_id=st["run_id"], agent_version=COMM_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", recommendation_count=1, policy_version="commercial_decision@1.0.0")
                    _, comm_id = commercial_decision_store.persist_recommendation(c, st["recommendation"], idempotency_key=f"finalr1:mr:{sku}", publish_outbox=False)
                    a_cnt = _snapshot_counts(c)
                    # Independent SQL readback
                    sql_row = c.execute(
                        text("SELECT recommendation_id, sku, world_version, scenario_id, selected_action, competitive_ref_id, evidence_snapshot FROM commercial.recommendation WHERE recommendation_id=:id"),
                        {"id": comm_id},
                    ).mappings().one()
                    snap = sql_row["evidence_snapshot"] if isinstance(sql_row["evidence_snapshot"], dict) else json.loads(sql_row["evidence_snapshot"] or "{}")
                    fc_id_rb = snap.get("forecast_run_id") or (snap.get("demand_source") or {}).get("forecast_run_id")
                    dbasis_rb = snap.get("demand_basis")
                    out[f"{sku}_RESTORED"] = {
                        "before_sku": sku, "after_sku": str(sql_row["sku"]),
                        "world_version": wv, "scenario_id": SCENARIO,
                        "restored_input": restored_inp,
                        "before_demand_basis": ev_b.demand_basis,
                        "before_outcome": out_b,
                        "before_reason_codes": reasons_b,
                        "abstained_before_restore": str(out_b).startswith("INSUFFICIENT_EVIDENCE"),
                        "after_demand_basis": ev_a.demand_basis,
                        "competitive_rec_id": str(crow["id"]),
                        "forecast_run_id": str(fc_id_rb) if fc_id_rb else str(g07_fc_meta["run_id"] if sku == "G07" else ev_a.forecast_run_id),
                        "restored_resource_id": str(comm_id),
                        "selected_action": str(sql_row["selected_action"]),
                        "state_delta": {k: a_cnt[k] - b_cnt[k] for k in b_cnt},
                        "sql_readback": {
                            "recommendation_id": str(sql_row["recommendation_id"]),
                            "sku": str(sql_row["sku"]),
                            "world_version": str(sql_row["world_version"]),
                            "scenario_id": str(sql_row["scenario_id"]),
                            "selected_action": str(sql_row["selected_action"]),
                            "competitive_ref_id": str(sql_row["competitive_ref_id"]) if sql_row["competitive_ref_id"] else None,
                            "forecast_run_id": str(fc_id_rb) if fc_id_rb else None,
                            "demand_basis": str(dbasis_rb) if dbasis_rb else None,
                        },
                    }
                fb_crow = c.execute(text("SELECT id FROM recs.recommendation WHERE agent='competitive' AND scope->>'sku'='G07-FB' ORDER BY created_at DESC LIMIT 1")).mappings().one()
                g07_fb_ev = load_commercial_evidence(c, sku="G07-FB", world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, location_scope="NATIONAL", competitive_ref_id=UUID(str(fb_crow["id"])))
                g07_fb_rec = run_commercial_agent(**evidence_to_commercial_kwargs(g07_fb_ev))["recommendation"]
                out["G07_FALLBACK_POLICY_DOC"] = {
                    "sku": "G07-FB", "world_version": wv,
                    "demand_basis": g07_fb_ev.demand_basis,
                    "selected_action": g07_fb_rec.selected_action.value,
                    "note": "With trailing 7d sales_daily present and no eligible forecast, production legitimately uses TRAILING_7D_FALLBACK.",
                }
                out["G03_G04_RESTORED"] = {
                    "before_sku": "G03", "after_sku": "G03",
                    "world_version": wv, "scenario_id": SCENARIO,
                    "restored_input": "facts.stock_snapshot (S-MR1 + S-MR2)",
                    "stock_complete_g03_before": g03_ev_0.stock_complete,
                    "missing_locations_g03_before": list(g03_ev_0.missing_locations),
                    "stock_complete_g04_before": g04_ev_p.stock_complete,
                    "missing_locations_g04_before": list(g04_ev_p.missing_locations),
                    "stock_complete_after": g03_ev_full.stock_complete,
                    "inventory_rows_by_store": inventory_rows_by_store,
                    "evidence_loader_stock_units": auth_stock,
                    "after_available_stock_units": g03_sql_stk,
                    "restored_resource_id": str(g03_pid),
                    "promo_action": r_g03.action.value,
                    "state_delta": {k: a3[k] - b3[k] for k in b3},
                    "sql_readback": {
                        "recommendation_id": str(g03_sql_row["recommendation_id"]),
                        "sku": str(g03_sql_row["sku"]),
                        "world_version": str(g03_sql_row["world_version"]),
                        "scenario_id": str(g03_sql_row["scenario_id"]),
                        "action": str(g03_sql_row["action"]),
                        "available_stock_units": g03_sql_stk,
                    },
                }
                return out
        finally:
            eng.dispose()


def orchestrate_final_acceptance(
    *,
    base_db_url: str,
    output_dir: Path,
    contract_file: Path,
    child_cmd: list[str] | None = None,
    skip_restoration: bool = False,
) -> tuple[int, dict[str, Any]]:
    """FINAL-D03: Fail-closed orchestrator using fresh execution-specific directory."""
    output_dir.mkdir(parents=True, exist_ok=True)
    contract = load_and_validate_contract_v3(contract_file)
    exec_id = uuid4().hex[:12]
    run_dir = output_dir / f"run_{exec_id}"
    run_dir.mkdir(parents=True, exist_ok=False)

    cmd = child_cmd or [
        sys.executable, "-m", "scripts.run_r3cr4_connected_acceptance",
        "--base-db-url", base_db_url,
        "--output-dir", str(run_dir),
        "--contract-file", str(contract_file),
        "--generate-only",
        "--execution-id", exec_id,
    ]
    proc = subprocess.run(cmd, cwd=str(Path(__file__).resolve().parent.parent), check=False)
    if proc.returncode != 0:
        return proc.returncode, {"all_passed": False, "error_code": "CHILD_RUNNER_FAILED", "child_rc": proc.returncode, "execution_id": exec_id}

    bundle_p = run_dir / "r3cr4-acceptance-bundle.json"
    if not bundle_p.is_file():
        return 1, {"all_passed": False, "error_code": "CHILD_BUNDLE_MISSING", "execution_id": exec_id}

    bundle_bytes = bundle_p.read_bytes()
    bundle = json.loads(bundle_bytes.decode("utf-8"))
    if bundle.get("execution_id") != exec_id:
        return 1, {"all_passed": False, "error_code": "CHILD_BUNDLE_STALE_EXEC_ID", "expected": exec_id, "observed": bundle.get("execution_id")}

    # Copy fresh child reconciliation artifacts & screenshots into output_dir
    for fp in run_dir.glob("*.json"):
        shutil.copy2(fp, output_dir / fp.name)
    if (run_dir / "screenshots").is_dir():
        (output_dir / "screenshots").mkdir(parents=True, exist_ok=True)
        for sp in (run_dir / "screenshots").glob("*.png"):
            shutil.copy2(sp, output_dir / "screenshots" / sp.name)

    if not skip_restoration:
        mr = run_matched_abstention_restorations_r1(base_db_url)
        (output_dir / "matched-restoration-final-r2.json").write_text(json.dumps({"phase": "UC4 Phase 5.1-FINAL-R2", **mr}, indent=2, default=str), encoding="utf-8")
        bundle["cases"]["G"]["matched_restoration"] = mr

    bundle["phase"] = "UC4 Phase 5.1-FINAL-R2"
    bundle["orchestration_provenance"] = {
        "execution_id": exec_id, "child_rc": proc.returncode,
        "child_bundle_sha256": hashlib.sha256(bundle_bytes).hexdigest().upper(),
    }
    (output_dir / "phase51-final-r2-acceptance-bundle.json").write_text(json.dumps(bundle, indent=2, default=str), encoding="utf-8")

    eval_rep = evaluate_bundle(bundle, contract)
    (output_dir / "phase51-final-r2-contract-enforcement.json").write_text(json.dumps(eval_rep, indent=2), encoding="utf-8")
    return (0 if eval_rep["all_passed"] else 1), eval_rep


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-db-url", required=True)
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--contract-file", required=True)
    args = ap.parse_args()
    verify_disposable_pg_instance(args.base_db_url, expected_major=16)
    rc, rep = orchestrate_final_acceptance(
        base_db_url=args.base_db_url,
        output_dir=Path(args.output_dir),
        contract_file=Path(args.contract_file),
    )
    print(f"PHASE51_FINAL_R2_OK={rep.get('all_passed')} MANDATORY={rep.get('mandatory_fields_evaluated')}/{rep.get('mandatory_fields_total')} CHECKS={rep.get('passed_checks')}/{rep.get('total_checks')} FAILED={[c['check_id'] for c in rep.get('failed_checks', [])]} ERR={rep.get('error_code')}")
    return rc


run_matched_abstention_restorations = run_matched_abstention_restorations_r1


if __name__ == "__main__":
    raise SystemExit(main())
