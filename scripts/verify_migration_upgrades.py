"""Permanent executable populated migration upgrade acceptance runner (V4, B01-B07).

Creates a separate disposable PostgreSQL 16 database per upgrade path:
  B01: Fresh install (001 -> latest)
  B02: Populated 023 -> latest
  B03: Populated 024 -> latest
  B04: Populated 025 -> latest
  B05: Populated 026 -> latest
  B06: Populated 027 -> latest
  B07: Populated 028 -> latest

Outputs:
  <output-dir>/migration-upgrade-matrix.json
  <output-dir>/migration-upgrade-run.log
"""
from __future__ import annotations

import argparse
from datetime import UTC, date, datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sys
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from db.migrate import MIGRATIONS_DIR, migrate
from infra import audit
from infra.db import get_engine
from infra.promotion_portfolio import create_planning_cycle, plan_and_persist_portfolio
from infra.promotion_store import record_decision
from mockworld.load import load as load_mockworld
from scripts.plan_promotions import _build_candidates_from_db
from scripts.redaction import redact_argv


def _db_url(admin_url: str, dbname: str) -> str:
    return make_url(admin_url).set(database=dbname).render_as_string(hide_password=False)


def _recreate_db(admin_url: str, dbname: str) -> str:
    admin_eng = create_engine(admin_url, isolation_level="AUTOCOMMIT", future=True)
    try:
        with admin_eng.connect() as conn:
            conn.execute(
                text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :d AND pid <> pg_backend_pid()"),
                {"d": dbname},
            )
            conn.execute(text(f'DROP DATABASE IF EXISTS "{dbname}"'))
            conn.execute(text(f'CREATE DATABASE "{dbname}"'))
    finally:
        admin_eng.dispose()
    return _db_url(admin_url, dbname)


def _apply_up_to(db_url: str, max_ver: int) -> list[str]:
    eng = get_engine(db_url)
    applied: list[str] = []
    with eng.begin() as conn:
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS public.schema_migrations "
            "(filename text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        ))
        raw = conn.connection.driver_connection
        for p in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if int(p.name.split("_", 1)[0]) > max_ver:
                continue
            raw.execute(p.read_text(encoding="utf-8"))
            conn.execute(text("INSERT INTO public.schema_migrations (filename) VALUES (:f)"), {"f": p.name})
            applied.append(p.name)
    return applied


def _row_hash(row: dict) -> str:
    canon = json.dumps(row, sort_keys=True, default=str)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _capture_snapshot(eng, hist: dict | None) -> dict:
    with eng.connect() as conn:
        tables = [
            f"{r[0]}.{r[1]}"
            for r in conn.execute(text(
                "SELECT table_schema, table_name FROM information_schema.tables "
                "WHERE table_type='BASE TABLE' AND table_schema IN ('promotion','audit','events','core','facts') "
                "ORDER BY 1, 2"
            )).all()
        ]
        counts = {t: int(conn.execute(text(f"SELECT count(*) FROM {t}")).scalar_one()) for t in tables}
        hashes: dict[str, str] = {}
        if hist is not None:
            pr = conn.execute(text(
                "SELECT plan_id, cycle_id, world_version, scenario_id, category, budget_limit, budget_used, "
                "total_delta_vs_baseline, selected_count, evaluated_count, content_checksum "
                "FROM promotion.portfolio_plan WHERE plan_id = :id"
            ), {"id": hist["plan_id"]}).mappings().first()
            rr = conn.execute(text(
                "SELECT recommendation_id, world_version, scenario_id, sku, action, regular_price, "
                "recommended_promo_price, net_contribution, delta_vs_baseline, content_checksum, status "
                "FROM promotion.recommendation WHERE recommendation_id = :id"
            ), {"id": hist["rec_id"]}).mappings().first()
            hashes["portfolio_plan_core"] = _row_hash(dict(pr)) if pr else ""
            hashes["recommendation_core"] = _row_hash(dict(rr)) if rr else ""
    return {"table_counts": counts, "historical_hashes": hashes}


def _seed_historical(db_url: str, up_to_ver: int, tag: str) -> dict:
    load_mockworld(db_url)
    eng = get_engine(db_url)
    wv = f"mig-{up_to_ver}-{tag}"
    sku = f"MIG-{up_to_ver}-{tag}"
    sid = f"SMIG-{up_to_ver}-{tag}"
    cyc = f"CMIG-{up_to_ver}-{tag}"
    plan_id, rec_id, run_id, ev_id, fid = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    chk, fp = "a" * 64, "b" * 64

    with eng.begin() as conn:
        conn.execute(text("INSERT INTO core.store (store_id,name,region,format,source,world_version) VALUES (:s,:s,'SOUTH','SUPERMARKET','mig_seed',:w)"), {"s": sid, "w": wv})
        conn.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES (:sku,:sku,'snacks','NATIONAL',1,'kg',6.0000,'GBP',false,'mig_seed',:w)"), {"sku": sku, "w": wv})
        conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',10.00,'mig_seed',:w)"), {"sku": sku, "w": wv})
        conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',500,'mig_seed',:w)"), {"sku": sku, "s": sid, "w": wv})
        conn.execute(text("INSERT INTO promotion.planning_cycle (cycle_id, world_version, scenario_id, category, cycle_start, cycle_end, budget_limit, currency) VALUES (:c, :w, 'baseline', 'snacks', '2026-12-01', '2026-12-31', 500.00, 'GBP')"), {"c": cyc, "w": wv})
        conn.execute(text("INSERT INTO promotion.agent_run (run_id, agent_version, world_version, scenario_id, business_date, policy_version, policy_digest, status) VALUES (:r, 'promo-hist-1.0', :w, 'baseline', '2026-11-29', '1.0.0', :pd, 'COMPLETED')"), {"r": run_id, "w": wv, "pd": "p" * 64})
        conn.execute(text("INSERT INTO promotion.funding_term (funding_id, world_version, scenario_id, sku, supplier_name, per_unit_funding, cap_amount, currency, valid_from, valid_to, verified, evidence_origin, created_at) VALUES (:id, :w, 'baseline', :sku, 'HistSup', 0.25, 100.00, 'GBP', '2026-11-01', '2026-12-31', true, 'ASSUMPTION', '2026-11-29T08:00:00Z')"), {"id": fid, "w": wv, "sku": sku})
        if conn.execute(text("SELECT to_regclass('promotion.response_evidence') IS NOT NULL")).scalar_one():
            conn.execute(text("INSERT INTO promotion.response_evidence (evidence_id, world_version, scenario_id, sku, store_scope, window_start, window_end, duration_days, discount_pct, baseline_units, expected_demand, incremental_fixed_cost, model_version, evidence_origin, knowledge_cutoff) VALUES (:id, :w, 'baseline', :sku, :s, '2026-12-01', '2026-12-08', 7, 10.0000, 80, 150, 20.0000, 'm-hist', 'SYNTHETIC_DEMO', '2026-11-29T08:00:00Z')"), {"id": ev_id, "w": wv, "sku": sku, "s": sid})

        plan_cols = {r[0] for r in conn.execute(text("SELECT column_name FROM information_schema.columns WHERE table_schema='promotion' AND table_name='portfolio_plan'")).all()}
        cols = ["plan_id", "run_id", "cycle_id", "world_version", "scenario_id", "category", "currency", "business_date", "knowledge_cutoff", "solver_used", "is_optimal_proven", "states_evaluated", "budget_limit", "budget_used", "total_delta_vs_baseline", "total_conservative_delta", "selected_count", "evaluated_count", "policy_version", "policy_digest", "calculation_version", "evidence_fingerprint", "content_checksum", "idempotency_key"]
        vals = {"plan_id": plan_id, "run_id": run_id, "cycle_id": cyc, "world_version": wv, "scenario_id": "baseline", "category": "snacks", "currency": "GBP", "business_date": date(2026, 11, 29), "knowledge_cutoff": datetime(2026, 11, 29, 12, 0, tzinfo=UTC), "solver_used": "EXACT_ENUMERATION", "is_optimal_proven": True, "states_evaluated": 2, "budget_limit": Decimal("500.00"), "budget_used": Decimal("170.00"), "total_delta_vs_baseline": Decimal("110.00"), "total_conservative_delta": Decimal("90.00"), "selected_count": 1, "evaluated_count": 1, "policy_version": "1.0.0", "policy_digest": "p" * 64, "calculation_version": "1.0.0", "evidence_fingerprint": "e" * 64, "content_checksum": chk, "idempotency_key": f"hist-ik-{up_to_ver}-{tag}"}
        if "request_fingerprint" in plan_cols:
            cols.append("request_fingerprint"); vals["request_fingerprint"] = fp
        if "request_fingerprint_version" in plan_cols:
            cols.append("request_fingerprint_version"); vals["request_fingerprint_version"] = "caller_intent_v1" if up_to_ver >= 26 else "legacy_backfill_v0"
        if "is_legacy_backfill" in plan_cols:
            cols.append("is_legacy_backfill"); vals["is_legacy_backfill"] = up_to_ver < 26
        conn.execute(text(f"INSERT INTO promotion.portfolio_plan ({', '.join(cols)}) VALUES ({', '.join(f':{c}' for c in cols)})"), vals)

        rec_cols = {r[0] for r in conn.execute(text("SELECT column_name FROM information_schema.columns WHERE table_schema='promotion' AND table_name='recommendation'")).all()}
        rcols = ["recommendation_id", "run_id", "world_version", "scenario_id", "campaign_ref", "campaign_revision", "category", "sku", "store_scope", "business_date", "knowledge_cutoff", "window_start", "window_end", "action", "recommended_discount_pct", "recommended_promo_price", "regular_price", "net_contribution", "delta_vs_baseline", "conservative_delta", "upside_delta", "available_stock_units", "fulfilled_units", "unmet_demand_units", "explanation", "policy_version", "policy_digest", "calculation_version", "evidence_fingerprint", "content_checksum", "status", "impact_classification"]
        rvals = {"recommendation_id": rec_id, "run_id": run_id, "world_version": wv, "scenario_id": "baseline", "campaign_ref": f"HIST-CAMP-{up_to_ver}-{tag}", "campaign_revision": 1, "category": "snacks", "sku": sku, "store_scope": sid, "business_date": date(2026, 11, 29), "knowledge_cutoff": datetime(2026, 11, 29, 12, 0, tzinfo=UTC), "window_start": date(2026, 12, 1), "window_end": date(2026, 12, 8), "action": "PROPOSE_PROMOTION", "recommended_discount_pct": Decimal("10.00"), "recommended_promo_price": Decimal("9.00"), "regular_price": Decimal("10.00"), "net_contribution": Decimal("430.00"), "delta_vs_baseline": Decimal("110.00"), "conservative_delta": Decimal("90.00"), "upside_delta": Decimal("130.00"), "available_stock_units": 500, "fulfilled_units": 150, "unmet_demand_units": 0, "explanation": "Historical seed.", "policy_version": "1.0.0", "policy_digest": "p" * 64, "calculation_version": "1.0.0", "evidence_fingerprint": "e" * 64, "content_checksum": chk, "status": "PENDING", "impact_classification": "ESTIMATE"}
        if "cycle_id" in rec_cols:
            rcols.append("cycle_id"); rvals["cycle_id"] = cyc
        if "is_fixture" in rec_cols:
            rcols.append("is_fixture"); rvals["is_fixture"] = False
        if "source_inputs_json" in rec_cols:
            rcols.append("source_inputs_json")
            rvals["source_inputs_json"] = json.dumps({"source_inputs_version": "source_inputs_v1", "regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0000", "currency": "GBP", "funding_verified": False, "funding_id": None, "funding_per_unit": "0.0000", "funding_cap": None})
        rph = ", ".join(f"CAST(:{c} AS jsonb)" if c == "source_inputs_json" else f":{c}" for c in rcols)
        conn.execute(text(f"INSERT INTO promotion.recommendation ({', '.join(rcols)}) VALUES ({rph})"), rvals)
        conn.execute(text("INSERT INTO promotion.portfolio_line (line_id, plan_id, recommendation_id, candidate_id, sku, store_scope, window_start, window_end, budget_exposure, delta_vs_baseline, conservative_delta, eligible, is_selected) VALUES (:lid, :pid, :rid, 'HIST-C1', :sku, :s, '2026-12-01', '2026-12-08', 170.00, 110.00, 90.00, true, true)"), {"lid": uuid4(), "pid": plan_id, "rid": rec_id, "sku": sku, "s": sid})
        audit.append(conn, actor="mig:seed", action="HISTORICAL_SEED", subject=f"plan:{plan_id}", payload={"from_ver": up_to_ver})
    return {"plan_id": str(plan_id), "rec_id": str(rec_id), "run_id": str(run_id), "wv": wv, "sku": sku, "sid": sid, "cyc": cyc}


def _verify_upgraded(db_url: str, hist: dict | None, pre_snap: dict | None, tag: str) -> tuple[list[dict], dict]:
    eng = get_engine(db_url)
    assertions: list[dict] = []

    def check(name: str, passed: bool, detail: str = "") -> None:
        assertions.append({"assertion": name, "passed": bool(passed), "detail": detail})

    repeat = migrate(db_url, reset=False)
    check("idempotent_repeat_migrate", repeat == [], f"repeat_applied={repeat}")

    post_snap_before_new = _capture_snapshot(eng, hist)
    if hist is not None and pre_snap is not None:
        check("historical_portfolio_hash_preserved", pre_snap["historical_hashes"]["portfolio_plan_core"] == post_snap_before_new["historical_hashes"]["portfolio_plan_core"])
        check("historical_recommendation_hash_preserved", pre_snap["historical_hashes"]["recommendation_core"] == post_snap_before_new["historical_hashes"]["recommendation_core"])
        with eng.connect() as conn:
            hp = conn.execute(text("SELECT request_fingerprint_version, discovery_summary_json FROM promotion.portfolio_plan WHERE plan_id = :id"), {"id": hist["plan_id"]}).mappings().first()
            check("historical_plan_readable", hp is not None, f"fp_version={hp['request_fingerprint_version'] if hp else None}")
            check("historical_discovery_summary_null", hp is not None and hp["discovery_summary_json"] is None)

    wv_new, sku_new, sid_new, cyc_new = f"new-{tag}", f"NEW-{tag}", f"SNEW-{tag}", f"CNEW-{tag}"
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO core.store (store_id,name,region,format,source,world_version) VALUES (:s,:s,'SOUTH','SUPERMARKET','mig_new',:w)"), {"s": sid_new, "w": wv_new})
        conn.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES (:sku,:sku,'snacks','NATIONAL',1,'kg',6.0050,'GBP',false,'mig_new',:w)"), {"sku": sku_new, "w": wv_new})
        conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',10.00,'mig_new',:w)"), {"sku": sku_new, "w": wv_new})
        conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',500,'mig_new',:w)"), {"sku": sku_new, "s": sid_new, "w": wv_new})
        create_planning_cycle(conn, cycle_id=cyc_new, world_version=wv_new, scenario_id="baseline", category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
        src = {}
        cands = _build_candidates_from_db(conn, world_version=wv_new, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), specs=[{"candidate_id": "NEW-C1", "sku": sku_new, "store_scope": sid_new, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "20.00"}], source_inputs_out=src)
        p = plan_and_persist_portfolio(conn, world_version=wv_new, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), candidates=cands, cycle_id=cyc_new, idempotency_key=f"post029-{tag}", source_inputs_by_candidate_id=src, discovery_summary={"sku_count": 1, "candidates_built": 1, "insufficient_evidence_count": 0, "discovered_skus": [sku_new]})
        new_pid, new_rid = p["plan_id"], p["recommendation_ids"]["NEW-C1"]
        chk = conn.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": new_rid}).scalar_one()
        dec = record_decision(conn, recommendation_id=new_rid, decision="APPROVED", decided_by="mig_verifier", decided_role="category_director", reason="post-upgrade approval", shown_checksum=chk, acknowledged_estimate=True, acknowledged_risks=True)
        check("new_recommendation_approved", dec["status"] == "APPROVED", f"status={dec['status']}")

    sqlstate_dist: dict[str, int] = {}

    def _expect_rejected(
        name: str,
        sql: str,
        params: dict | None = None,
        *,
        expected_sqlstate: str,
        expected_exc_cls: type,
        expected_substring: str,
        verify_unchanged_sql: str | None = None,
    ) -> None:
        # D02: Exact SQLSTATE + exact psycopg exception class + trigger message + unchanged data!
        from sqlalchemy.exc import DBAPIError

        before_val = None
        if verify_unchanged_sql is not None:
            with eng.connect() as conn:
                before_val = conn.execute(text(verify_unchanged_sql), params or {}).scalar()
        try:
            with eng.begin() as conn:
                conn.execute(text(sql), params or {})
            check(name, False, "SQL unexpectedly succeeded")
            return
        except DBAPIError as exc:
            orig = exc.orig
            sqlstate = getattr(orig, "sqlstate", None) or "UNKNOWN"
            sqlstate_dist[sqlstate] = sqlstate_dist.get(sqlstate, 0) + 1
            msg = str(orig)
            matched = (
                isinstance(orig, expected_exc_cls)
                and sqlstate == expected_sqlstate
                and expected_substring.lower() in msg.lower()
            )
            after_ok = True
            if verify_unchanged_sql is not None:
                with eng.connect() as conn:
                    after_val = conn.execute(text(verify_unchanged_sql), params or {}).scalar()
                after_ok = after_val == before_val
            assertions.append({
                "assertion": name,
                "kind": "trigger_rejection",
                "expected_sqlstate": expected_sqlstate,
                "actual_sqlstate": sqlstate,
                "expected_exc_class": expected_exc_cls.__name__,
                "actual_exc_class": type(orig).__name__,
                "unchanged": after_ok,
                "passed": bool(matched and after_ok),
                "detail": msg.splitlines()[0][:120],
            })
        except Exception as exc:
            check(name, False, f"Unexpected non-DBAPI exception: {type(exc).__name__}: {exc}")

    from psycopg import errors as pg_errors

    _expect_rejected(
        "reject_update_discovery_summary_029",
        "UPDATE promotion.portfolio_plan SET discovery_summary_json = '{}'::jsonb WHERE plan_id = :id",
        {"id": new_pid},
        expected_sqlstate="23000",
        expected_exc_cls=pg_errors.IntegrityConstraintViolation,
        expected_substring="immutable",
        verify_unchanged_sql="SELECT discovery_summary_json::text FROM promotion.portfolio_plan WHERE plan_id = :id",
    )
    _expect_rejected(
        "reject_update_is_fixture_028",
        "UPDATE promotion.recommendation SET is_fixture = true WHERE recommendation_id = :id",
        {"id": new_rid},
        expected_sqlstate="P0001",
        expected_exc_cls=pg_errors.RaiseException,
        expected_substring="immutable",
        verify_unchanged_sql="SELECT is_fixture FROM promotion.recommendation WHERE recommendation_id = :id",
    )
    _expect_rejected(
        "reject_update_source_inputs_028",
        "UPDATE promotion.recommendation SET source_inputs_json = NULL WHERE recommendation_id = :id",
        {"id": new_rid},
        expected_sqlstate="P0001",
        expected_exc_cls=pg_errors.RaiseException,
        expected_substring="immutable",
        verify_unchanged_sql="SELECT source_inputs_json::text FROM promotion.recommendation WHERE recommendation_id = :id",
    )
    _expect_rejected(
        "reject_truncate_audit_log_020",
        "TRUNCATE audit.log",
        expected_sqlstate="P0001",
        expected_exc_cls=pg_errors.RaiseException,
        expected_substring="append-only",
        verify_unchanged_sql="SELECT count(*) FROM audit.log",
    )
    _expect_rejected(
        "reject_truncate_portfolio_line_023",
        "TRUNCATE promotion.portfolio_line",
        expected_sqlstate="P0001",
        expected_exc_cls=pg_errors.RaiseException,
        expected_substring="append-only",
        verify_unchanged_sql="SELECT count(*) FROM promotion.portfolio_line",
    )

    expected_lock_triggers = [
        ("core.product", "trg_lock_evidence_sku_core_product"),
        ("facts.our_price", "trg_lock_evidence_sku_our_price"),
        ("facts.stock_snapshot", "trg_lock_evidence_sku_stock_snapshot"),
        ("inventory.stock_movement", "trg_lock_evidence_sku_stock_movement"),
        ("inventory.reservation", "trg_lock_evidence_sku_reservation"),
        ("inventory.planning_commitment", "trg_lock_evidence_sku_planning_commitment"),
        ("inventory.snapshot", "trg_lock_evidence_sku_snapshot"),
        ("promotion.funding_term", "trg_lock_evidence_sku_funding_term"),
        ("promotion.budget_reservation", "trg_lock_evidence_sku_budget_reservation"),
        ("core.store", "trg_lock_store_world_scope"),
    ]
    with eng.connect() as conn:
        for fq_tbl, tg_name in expected_lock_triggers:
            sch, tbl = fq_tbl.split(".", 1)
            found = conn.execute(text("""
                SELECT t.tgenabled::text
                FROM pg_trigger t
                JOIN pg_class c ON c.oid = t.tgrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE NOT t.tgisinternal AND n.nspname = :s AND c.relname = :t AND t.tgname = :g
            """), {"s": sch, "t": tbl, "g": tg_name}).scalar()
            check(f"lock_trigger_enabled_030_{tg_name}", found == "O", f"tgenabled={found}")

    with eng.connect() as conn:
        chain = audit.verify_chain(conn)
        check("audit_chain_valid", bool(chain["valid"]), f"rows={chain['rows']}")
    eng.dispose()
    return assertions, post_snap_before_new


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--admin-url", required=True)
    ap.add_argument("--output-dir", required=True)
    args = ap.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    log_lines: list[str] = []

    def log(msg: str) -> None:
        print(msg)
        log_lines.append(msg)

    admin_eng = create_engine(args.admin_url, future=True)
    with admin_eng.connect() as conn:
        pg_version = str(conn.execute(text("SHOW server_version")).scalar_one())
    admin_eng.dispose()

    cases = [
        ("B01", "r3b1v_fresh", None),
        ("B02", "r3b1v_from_023", 23),
        ("B03", "r3b1v_from_024", 24),
        ("B04", "r3b1v_from_025", 25),
        ("B05", "r3b1v_from_026", 26),
        ("B06", "r3b1v_from_027", 27),
        ("B07", "r3b1v_from_028", 28),
        ("B08", "r3b1v_from_029", 29),
        ("B09", "r3b1v_from_030", 30),
    ]
    results = []
    all_ok = True
    for cid, dbname, start_ver in cases:
        tag = f"{cid.lower()}-{uuid4().hex[:5]}"
        db_url = _recreate_db(args.admin_url, dbname)
        if start_ver is None:
            pre_applied, hist, pre_snap = [], None, None
            applied = migrate(db_url, reset=False)
            load_mockworld(db_url)
        else:
            pre_applied = _apply_up_to(db_url, start_ver)
            hist = _seed_historical(db_url, start_ver, tag)
            pre_snap = _capture_snapshot(get_engine(db_url), hist)
            applied = migrate(db_url, reset=False)
        assertions, post_snap = _verify_upgraded(db_url, hist, pre_snap, tag)
        passed = all(a["passed"] for a in assertions)
        if not passed:
            all_ok = False
        results.append({
            "case_id": cid,
            "database": dbname,
            "start_version": "fresh" if start_ver is None else f"{start_ver:03d}",
            "pre_applied_count": len(pre_applied),
            "upgrade_applied": applied,
            "fixture_ids": hist,
            "pre_upgrade_counts": pre_snap["table_counts"] if pre_snap else None,
            "post_upgrade_counts": post_snap["table_counts"],
            "assertions": assertions,
            "status": "PASS" if passed else "FAIL",
        })
        log(f"[{cid}] {dbname}: {'PASS' if passed else 'FAIL'} ({sum(a['passed'] for a in assertions)}/{len(assertions)} assertions, applied={len(applied)})")

    payload = {
        "runner": "scripts/verify_migration_upgrades.py",
        "command": redact_argv(sys.argv),
        "postgresql_version": pg_version,
        "all_passed": all_ok,
        "case_count": len(results),
        "cases": results,
    }
    (out_dir / "migration-upgrade-matrix.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    (out_dir / "migration-upgrade-run.log").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
