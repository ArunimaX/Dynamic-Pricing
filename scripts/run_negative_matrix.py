"""Permanent N01-N14 negative reconciliation regression matrix runner (UC4 Phase 5.1-R3B.2V3-B).

Starts from a clean populated baseline database (cloned per case via CREATE DATABASE TEMPLATE),
introduces ONE isolated inconsistency per case without disabling production triggers/constraints,
verifies BOTH `run_reconciliation` and CLI nonzero exit code, checks that all unrelated mandatory
checks remain valid, and saves `negative-reconciliation-matrix.json`.
"""
from __future__ import annotations

import argparse
from datetime import UTC, date, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from db.migrate import migrate
from scripts.redaction import redact_argv
from scripts.verify_business_reconciliation import run_reconciliation
from scripts.verify_db_recovery import _populate_all_five_agents


def _fp(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _db_url(admin_url: str, name: str) -> str:
    return make_url(admin_url).set(database=name).render_as_string(hide_password=False)


def _clone(admin_url: str, template: str, target: str) -> str:
    eng = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with eng.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{target}" WITH (FORCE)'))
            c.execute(text(f'CREATE DATABASE "{target}" TEMPLATE "{template}"'))
    finally:
        eng.dispose()
    return _db_url(admin_url, target)


def _drop(admin_url: str, target: str) -> None:
    eng = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with eng.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{target}" WITH (FORCE)'))
    finally:
        eng.dispose()


def _insert_promo_clone_row(
    c,
    *,
    ik: str,
    campaign_ref: str,
    sku: str | None = None,
    fulfilled_units: int = 150,
    unmet_demand_units: int = 0,
    available_stock_units: int = 500,
    funding_applied: str = "30.00",
    net_contribution: str = "459.25",
    delta_vs_baseline: str = "139.65",
    source_inputs_override: dict | None = None,
    alt_econ_override: dict | None = None,
    created_offset_minutes: int = 0,
    ensure_product: bool = False,
) -> None:
    src = c.execute(text("SELECT * FROM promotion.recommendation WHERE sku='R3B2V-SKU-APP' ORDER BY created_at ASC LIMIT 1")).mappings().one()
    target_sku = sku or str(src["sku"])
    if ensure_product and target_sku != str(src["sku"]):
        c.execute(text("""
            INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version)
            VALUES (:sku,:sku,'snacks','NATIONAL',1,'kg',6.0050,'GBP',false,'nm_neg','r3b2v-recov')
            ON CONFLICT DO NOTHING
        """), {"sku": target_sku})
    si = json.loads(json.dumps(src["source_inputs_json"], default=str)) if not isinstance(src["source_inputs_json"], str) else json.loads(src["source_inputs_json"])
    if source_inputs_override is not None:
        si = source_inputs_override
    alts = json.loads(json.dumps(src["alternatives_json"], default=str)) if not isinstance(src["alternatives_json"], str) else json.loads(src["alternatives_json"])
    if alt_econ_override is not None:
        for a in alts:
            if a.get("is_selected") and isinstance(a.get("economics"), dict):
                a["economics"].update(alt_econ_override)
    c.execute(text("""
        INSERT INTO promotion.recommendation (
            recommendation_id, run_id, world_version, scenario_id, campaign_ref, campaign_revision,
            category, sku, store_scope, business_date, knowledge_cutoff, window_start, window_end,
            action, recommended_discount_pct, recommended_promo_price, regular_price, currency,
            net_contribution, delta_vs_baseline, conservative_delta, upside_delta,
            break_even_units, first_strictly_profitable_units, available_stock_units,
            fulfilled_units, unmet_demand_units, funding_applied, incremental_fixed_cost,
            requires_escalation, reason_codes, alternatives_json, explanation,
            policy_version, policy_digest, calculation_version, evidence_ids,
            evidence_fingerprint, content_checksum, impact_classification, execution_status,
            status, idempotency_key, cycle_id, is_fixture, source_inputs_json, created_at
        ) VALUES (
            :id, :run_id, :wv, :sc, :cref, 1,
            :cat, :sku, :scope, :bd, :kc, :ws, :we,
            :act, 10.0000, 9.00, 10.00, :cur,
            :net, :delta, :delta, :delta,
            100, 101, :avail,
            :ful, :unmet, :fund, :fixed,
            false, '[]'::jsonb, CAST(:alts AS jsonb), :expl,
            :pv, :pd, :cv, '[]'::jsonb,
            :efp, :chk, 'ESTIMATE', 'DISABLED_NO_PROMOTION_EXECUTED',
            'PENDING', :ik, :cyc, false, CAST(:si AS jsonb), :created
        )
    """), {
        "id": uuid4(), "run_id": src["run_id"], "wv": src["world_version"], "sc": src["scenario_id"],
        "cref": campaign_ref, "cat": src["category"], "sku": target_sku, "scope": src["store_scope"],
        "bd": src["business_date"], "kc": src["knowledge_cutoff"], "ws": src["window_start"], "we": src["window_end"],
        "act": src["action"], "cur": src["currency"], "net": net_contribution, "delta": delta_vs_baseline,
        "avail": available_stock_units, "ful": fulfilled_units, "unmet": unmet_demand_units,
        "fund": funding_applied, "fixed": src["incremental_fixed_cost"], "alts": json.dumps(alts),
        "expl": f"neg test {ik}", "pv": src["policy_version"], "pd": src["policy_digest"],
        "cv": src["calculation_version"], "efp": _fp(f"{ik}-e"), "chk": _fp(f"{ik}-c"),
        "ik": ik, "cyc": src["cycle_id"], "si": json.dumps(si),
        "created": src["created_at"] + timedelta(minutes=created_offset_minutes),
    })


def run_negative_matrix(admin_url: str, out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    py = sys.executable
    tag = uuid4().hex[:5]
    base_db = f"r3b2v_b_nm_base_{tag}"
    eng = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with eng.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{base_db}" WITH (FORCE)'))
        c.execute(text(f'CREATE DATABASE "{base_db}"'))
    eng.dispose()

    base_url = _db_url(admin_url, base_db)
    migrate(base_url, reset=False)
    _populate_all_five_agents(base_url)

    base_res = run_reconciliation(base_url, label="negmat_clean_base")
    assert base_res["all_passed"] is True, f"clean base must pass, got {[a for a in base_res['assertions'] if a['status'] == 'FAIL']}"

    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    as_of = date(2026, 11, 29)
    results: list[dict] = []

    def run_neg(cid: str, expected_fail_ids: set[str], allowed_collateral_ids: set[str], desc: str, mutate_fn) -> None:
        tdb = f"r3b2v_b_nm_{cid.lower()}_{tag}"
        turl = _clone(admin_url, base_db, tdb)
        try:
            te = create_engine(turl)
            try:
                with te.begin() as conn:
                    mutate_fn(conn)
            finally:
                te.dispose()
            res = run_reconciliation(turl, label=f"neg_{cid}")
            out_json = out_dir / f"neg-{cid.lower()}.tmp.json"
            proc = subprocess.run(
                [py, "-m", "scripts.verify_business_reconciliation", "--db-url", turl, "--label", f"cli_{cid}", "--output", str(out_json)],
                capture_output=True, text=True,
            )
            if out_json.exists():
                out_json.unlink()
            failed_rows = [a for a in res["assertions"] if a["status"] == "FAIL"]
            failed_ids = {a["case_id"] for a in failed_rows}
            unexpected_fails = sorted(failed_ids - expected_fail_ids - allowed_collateral_ids)
            ok = (
                res["all_passed"] is False
                and expected_fail_ids.issubset(failed_ids)
                and len(unexpected_fails) == 0
                and proc.returncode != 0
            )
            results.append({
                "case_id": cid,
                "description": desc,
                "expected_fail_assertions": sorted(expected_fail_ids),
                "allowed_collateral_assertions": sorted(allowed_collateral_ids),
                "unexpected_fail_assertions": unexpected_fails,
                "all_passed": res["all_passed"],
                "cli_returncode": proc.returncode,
                "passed_count": res["passed"],
                "failed_count": res["failed"],
                "failed_assertion_ids": sorted(failed_ids),
                "diagnostics": [
                    {
                        "case_id": a["case_id"],
                        "expected_value": a["expected_value"],
                        "observed_value": a["observed_value"],
                    }
                    for a in failed_rows
                ],
                "target_caught": expected_fail_ids.issubset(failed_ids),
                "status": "PASS" if ok else "FAIL",
            })
            print(f"{cid}: status={'PASS' if ok else 'FAIL'} failed_ids={sorted(failed_ids)} cli_rc={proc.returncode}")
        finally:
            _drop(admin_url, tdb)

    # N01: Recorded usable_atp (99) inconsistent with independent ATP (180)
    run_neg("N01", {"INV-03"}, set(), "Snapshot usable_atp=99 inconsistent with independent ATP=180",
            lambda c: c.execute(text("""
                INSERT INTO inventory.snapshot (
                    snapshot_id, sku, location_id, business_cutoff, knowledge_cutoff,
                    physical_stock, reserved_stock, unavailable_stock, safety_stock, raw_atp, usable_atp,
                    commercially_available, data_quality_status, evidence_fingerprint,
                    calculation_version, source_system, world_version, scenario_id
                ) VALUES (
                    :id, 'R3B2V-SKU-APP', 'WH-R3B2V-01', :bd, :kc,
                    200, 101, 0, 20, 99, 99,
                    79, 'OK', :fp, 'inv-snap@neg-n01', 'neg_test', 'r3b2v-recov', 'baseline'
                )
            """), {"id": uuid4(), "bd": now + timedelta(minutes=1), "kc": now + timedelta(minutes=1), "fp": _fp("nm-n01")}))

    # N02: Forecast run exists with zero daily_forecast rows
    run_neg("N02", {"FC-02"}, set(), "Forecast run exists with zero daily_forecast rows",
            lambda c: c.execute(text("""
                INSERT INTO forecasting.forecast_run (
                    run_id, world_version, origin_date, knowledge_cutoff, model_id,
                    algorithm_version, target_type, horizon_days, feature_fingerprint,
                    evidence_fingerprint, policy_version, calculation_version, status,
                    idempotency_key, row_count
                ) VALUES (
                    :rid, 'r3b2v-recov', :bd, :kc, 'seasonal_naive', '1.0.0',
                    'OBSERVED_SALES', 28, :ffp, :efp, '1.0.0', '1.0.0', 'ESTIMATE',
                    'nm-n02-empty', 0
                )
            """), {"rid": uuid4(), "bd": as_of + timedelta(days=2), "kc": now, "ffp": _fp("nm-n02-f"), "efp": _fp("nm-n02-e")}))

    # N03: Incomplete 28-day forecast trajectory (delete step 28)
    def n03(c):
        c.execute(text("DELETE FROM forecasting.daily_forecast WHERE world_version='r3b2v-recov' AND horizon_step=28"))
    run_neg("N03", {"FC-03"}, {"FC-02"}, "Incomplete 28-day forecast trajectory (missing step 28)", n03)

    # N04: Incorrect USD->GBP FX rate (0.500000 vs 0.785000)
    run_neg("N04", {"CMDT-01"}, set(), "Incorrect USD->GBP FX rate (0.500000 vs 0.785000)",
            lambda c: c.execute(text("""
                INSERT INTO commodity.fx_quote (fx_quote_id, base_currency, quote_currency, rate, effective_date, available_at, source_id)
                VALUES (:id, 'USD', 'GBP', 0.500000, :bd, :ts, 'nm_bad_fx')
            """), {"id": uuid4(), "bd": as_of - timedelta(days=1), "ts": now}))

    # N05: Excessive supplier funding (100.00 vs entitled 0.00 with no funding_id)
    run_neg("N05", {"PROMO-03"}, {"PROMO-09"}, "Excessive supplier funding (100.00 without valid authoritative funding_id)",
            lambda c: _insert_promo_clone_row(
                c, ik="nm-n05-ik", campaign_ref="CAMP-NM05", sku="R3B2V-SKU-NM05", ensure_product=True,
                funding_applied="100.00", net_contribution="529.25", delta_vs_baseline="209.65",
                source_inputs_override={
                    "source_inputs_version": "source_inputs_v1", "regular_price": "10.0000", "promo_price": "9.0000",
                    "unit_cost": "6.0050", "currency": "GBP", "funding_id": None, "funding_per_unit": "0.2000",
                    "funding_cap": "50.0000", "funding_verified": True,
                },
            ))

    # N06 (ISOLATED): Incorrect commercial contribution / selected action — retains VALID upstream refs!
    def n06(c):
        src = c.execute(text("SELECT * FROM commercial.recommendation LIMIT 1")).mappings().one()
        c.execute(text("""
            INSERT INTO commercial.recommendation (
                recommendation_id, run_id, agent_id, agent_version, world_version, scenario_id,
                sku, category, location_scope, origin_date, selected_action, alternatives,
                revenue_impact_vs_hold, gross_margin_impact_vs_hold, stock_feasible,
                financial_status, risk_classification, assumption_sensitive, escalation_required,
                status, execution_status, explanation, explanation_source,
                policy_version, calculation_version, evidence_fingerprint, content_checksum,
                requires_human_approval, estimation_flag, reason_codes, assumptions,
                idempotency_key, expires_at, inventory_ref_id, commodity_ref_id, evidence_snapshot
            ) VALUES (
                :id, :run_id, :aid, :aver, :wv, :sc,
                :sku, :cat, :loc, :od, :act, CAST(:alts AS jsonb),
                9999.99, -9999.99, true,
                :fstat, :rcls, false, false,
                'PENDING', :exstat, 'nm n06 isolated bad contribution', :esrc,
                :pv, :cv, :efp, :chk,
                true, 'ESTIMATE', ARRAY[]::text[], ARRAY[]::text[],
                'nm-n06-ik', :exp, :inv_ref, :cmdt_ref, CAST(:snap AS jsonb)
            )
        """), {
            "id": uuid4(), "run_id": src["run_id"], "aid": src["agent_id"], "aver": src["agent_version"],
            "wv": src["world_version"], "sc": src["scenario_id"], "sku": src["sku"], "cat": src["category"],
            "loc": src["location_scope"], "od": src["origin_date"], "act": src["selected_action"],
            "alts": json.dumps(src["alternatives"], default=str), "fstat": src["financial_status"],
            "rcls": src["risk_classification"], "exstat": src["execution_status"], "esrc": src["explanation_source"],
            "pv": src["policy_version"], "cv": src["calculation_version"], "efp": _fp("nm-n06-e"), "chk": _fp("nm-n06-c"),
            "exp": src["expires_at"], "inv_ref": src["inventory_ref_id"], "cmdt_ref": src["commodity_ref_id"],
            "snap": json.dumps(src["evidence_snapshot"], default=str),
        })
    run_neg("N06", {"COMM-02"}, set(), "Isolated incorrect commercial contribution with valid upstream references", n06)

    # N07 (ISOLATED): Missing/invalid upstream promotion_ref_id — retains internally consistent selected economics!
    def n07(c):
        src = c.execute(text("SELECT * FROM commercial.recommendation LIMIT 1")).mappings().one()
        bad_snap = dict(src["evidence_snapshot"]) if isinstance(src["evidence_snapshot"], dict) else json.loads(src["evidence_snapshot"])
        bad_snap["promotion_ref_id"] = str(uuid4())
        c.execute(text("""
            INSERT INTO commercial.recommendation (
                recommendation_id, run_id, agent_id, agent_version, world_version, scenario_id,
                sku, category, location_scope, origin_date, selected_action, alternatives,
                revenue_impact_vs_hold, gross_margin_impact_vs_hold, stock_feasible,
                financial_status, risk_classification, assumption_sensitive, escalation_required,
                status, execution_status, explanation, explanation_source,
                policy_version, calculation_version, evidence_fingerprint, content_checksum,
                requires_human_approval, estimation_flag, reason_codes, assumptions,
                idempotency_key, expires_at, inventory_ref_id, commodity_ref_id, evidence_snapshot
            ) VALUES (
                :id, :run_id, :aid, :aver, :wv, :sc,
                :sku, :cat, :loc, :od, :act, CAST(:alts AS jsonb),
                :rev, :gm, true,
                :fstat, :rcls, false, false,
                'PENDING', :exstat, 'nm n07 isolated bad promo ref', :esrc,
                :pv, :cv, :efp, :chk,
                true, 'ESTIMATE', ARRAY[]::text[], ARRAY[]::text[],
                'nm-n07-ik', :exp, :inv_ref, :cmdt_ref, CAST(:snap AS jsonb)
            )
        """), {
            "id": uuid4(), "run_id": src["run_id"], "aid": src["agent_id"], "aver": src["agent_version"],
            "wv": src["world_version"], "sc": src["scenario_id"], "sku": src["sku"], "cat": src["category"],
            "loc": src["location_scope"], "od": src["origin_date"], "act": src["selected_action"],
            "alts": json.dumps(src["alternatives"], default=str),
            "rev": src["revenue_impact_vs_hold"], "gm": src["gross_margin_impact_vs_hold"],
            "fstat": src["financial_status"], "rcls": src["risk_classification"], "exstat": src["execution_status"],
            "esrc": src["explanation_source"], "pv": src["policy_version"], "cv": src["calculation_version"],
            "efp": _fp("nm-n07-e"), "chk": _fp("nm-n07-c"), "exp": src["expires_at"],
            "inv_ref": src["inventory_ref_id"], "cmdt_ref": src["commodity_ref_id"],
            "snap": json.dumps(bad_snap, default=str),
        })
    run_neg("N07", {"COMM-04"}, set(), "Isolated invalid promotion_ref_id with consistent commercial economics", n07)

    # N08: Projection referencing unrelated event or consumer
    def n08(c):
        promo_ev = c.execute(text("SELECT event_id FROM events.outbox WHERE event_type = 'promotion.campaign_plan.requested.v1' LIMIT 1")).scalar_one()
        c.execute(text("""
            INSERT INTO events.inventory_evidence_projection (
                projection_id, event_id, consumer_id, event_type, source_entity_id,
                sku, location_id, world_version, scenario_id, occurred_at, available_at
            ) VALUES (
                :pid, :eid, 'wrong.consumer.v1', 'inventory.snapshot.created.v1', 'bogus',
                'R3B2V-SKU-APP', 'WH-R3B2V-01', 'r3b2v-recov', 'baseline', :ts, :ts
            )
        """), {"pid": uuid4(), "eid": promo_ev, "ts": now})
    run_neg("N08", {"EVT-01"}, set(), "Inventory projection references unrelated promotion event and wrong consumer", n08)

    # N09: Requeue history without corresponding dead-letter lifecycle
    def n09(c):
        row = c.execute(text("""
            SELECT d.delivery_id, d.event_id, d.consumer_id
            FROM events.delivery d
            WHERE NOT EXISTS (SELECT 1 FROM events.delivery_attempt da WHERE da.delivery_id=d.delivery_id AND da.outcome='DEAD_LETTERED')
            LIMIT 1
        """)).mappings().one()
        c.execute(text("""
            INSERT INTO events.admin_requeue_log (
                requeue_id, delivery_id, event_id, consumer_id, operator_id,
                previous_status, reason
            ) VALUES (:id, :did, :eid, :cid, 'fake.op', 'DEAD_LETTER', 'Fabricated requeue without DLQ')
        """), {"id": uuid4(), "did": row["delivery_id"], "eid": row["event_id"], "cid": row["consumer_id"]})
    run_neg("N09", {"EVT-03"}, set(), "admin_requeue_log row without prior DEAD_LETTERED attempt", n09)

    # N10: Incorrect replenishment business quantity
    run_neg("N10", {"FC-07"}, set(), "Replenishment ROP=1 inconsistent with expected_lt_demand(30)+safety_stock(999)",
            lambda c: c.execute(text("""
                INSERT INTO forecasting.replenishment_estimate (
                    estimate_id, world_version, sku, location_id, origin_date, lead_time_days,
                    review_period_days, target_cycle_service_level, expected_lead_time_demand,
                    safety_stock_units, safety_stock_method, reorder_point_units, order_up_to_level,
                    inventory_position, preliminary_required_qty, recommended_order_qty,
                    remaining_shortage_qty, case_pack_qty, moq_qty, feasible,
                    financial_status, status, policy_version, calculation_version, evidence_fingerprint
                ) VALUES (
                    :id, 'r3b2v-recov', 'R3B2V-SKU-APP', 'S-R3B2V-01', :bd, 2,
                    7, 0.95, 30.0,
                    999, 'Z_SCORE', 1, 1,
                    500, 0, 9999,
                    0, 10, 10, true,
                    'ESTIMATE', 'OK', '1.0.0', '1.0.0', :fp
                )
            """), {"id": uuid4(), "bd": as_of + timedelta(days=2), "fp": _fp("nm-n10")}))

    # N11: Incorrect fulfilled units (140 vs 150) with internally consistent money (28.00 / 427.30 / 107.70)
    run_neg("N11", {"PROMO-07", "PROMO-01", "PROMO-02"}, {"PROMO-10"},
            "Incorrect fulfilled_units=140 (vs independent 150) with internally consistent money (28.00/427.30/107.70)",
            lambda c: _insert_promo_clone_row(
                c, ik="nm-n11-ik", campaign_ref="CAMP-NM11", created_offset_minutes=-10,
                fulfilled_units=140, unmet_demand_units=10, available_stock_units=500,
                funding_applied="28.00", net_contribution="427.30", delta_vs_baseline="107.70",
                alt_econ_override={
                    "fulfilled_units": 140, "unmet_demand_units": 10,
                    "promo_revenue": "1260.00", "variable_cogs": "840.70",
                    "gross_contribution_before_adjustments": "419.30",
                    "verified_funding_applied": "28.00", "net_contribution": "427.30", "delta_vs_baseline": "107.70",
                },
            ))

    # N12: Incorrect selected funding identity (non-existent funding_id)
    def n12(c):
        src_si = c.execute(text("SELECT source_inputs_json FROM promotion.recommendation WHERE sku='R3B2V-SKU-APP' LIMIT 1")).scalar_one()
        bad_si = dict(src_si) if isinstance(src_si, dict) else json.loads(src_si)
        bad_si["funding_id"] = str(uuid4())
        _insert_promo_clone_row(c, ik="nm-n12-ik", campaign_ref="CAMP-NM12", created_offset_minutes=-10, source_inputs_override=bad_si)
    run_neg("N12", {"PROMO-08"}, {"PROMO-01", "PROMO-02", "PROMO-03"},
            "Incorrect selected funding_id referencing non-existent funding term", n12)

    # N13: Inconsistent funding rate/cap provenance in source_inputs_json vs authoritative funding_term (isolated!)
    def n13(c):
        src_si = c.execute(text("SELECT source_inputs_json FROM promotion.recommendation WHERE sku='R3B2V-SKU-APP' LIMIT 1")).scalar_one()
        bad_si = dict(src_si) if isinstance(src_si, dict) else json.loads(src_si)
        bad_si["funding_per_unit"] = "0.5000"
        bad_si["funding_cap"] = "100.0000"
        _insert_promo_clone_row(c, ik="nm-n13-ik", campaign_ref="CAMP-NM13", created_offset_minutes=-10, source_inputs_override=bad_si)
    run_neg("N13", {"PROMO-09"}, set(),
            "Malformed source_inputs_json funding_per_unit/cap contradicting authoritative funding_term", n13)

    # N14: Incorrect baseline or underlying demand evidence
    def n14(c):
        _insert_promo_clone_row(
            c, ik="nm-n14-ik", campaign_ref="CAMP-NM14", created_offset_minutes=-10,
            net_contribution="459.25", delta_vs_baseline="200.00",
            alt_econ_override={"baseline_fulfilled_units": 70, "baseline_contribution": "279.65"},
        )
    run_neg("N14", {"PROMO-10"}, {"PROMO-02"},
            "Incorrect baseline contribution (259.25 implied / 279.65 alt vs 319.60) and baseline units (70 vs 80)", n14)

    _drop(admin_url, base_db)
    all_ok = all(r["status"] == "PASS" for r in results)
    doc = {
        "runner": "scripts/run_negative_matrix.py",
        "phase": "UC4 Phase 5.1-R3B.2V3-B",
        "command": redact_argv(sys.argv),
        "baseline_clean_passed": base_res["passed"],
        "baseline_clean_total": base_res["total_assertions"],
        "all_negative_controls_caught": all_ok,
        "caught_count": sum(1 for r in results if r["status"] == "PASS"),
        "total_cases": len(results),
        "cases": results,
    }
    p = out_dir / "negative-reconciliation-matrix.json"
    p.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    print(f"SAVED {p}: {doc['caught_count']}/{doc['total_cases']} negative controls caught (all_ok={all_ok})")
    return doc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--admin-url", default=os.environ.get("UC4_ADMIN_URL"))
    ap.add_argument("--output-dir", default=os.environ.get("UC4_OUT_DIR", "."))
    args = ap.parse_args()
    if not args.admin_url:
        ap.error("--admin-url or UC4_ADMIN_URL is required")
    doc = run_negative_matrix(args.admin_url, Path(args.output_dir))
    return 0 if doc["all_negative_controls_caught"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
