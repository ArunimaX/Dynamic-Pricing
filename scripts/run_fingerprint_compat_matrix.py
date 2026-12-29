"""Permanent K01-K10 request fingerprint compatibility matrix runner (UC4 Phase 5.1-R3B.2V3-B1).

Validates backward compatibility of `derived_candidates_v0`, strict preservation of raw scenario
intent in `caller_intent_v1` and explicit scenario maps, transitional R3B.2V3-B null-map replay
compatibility (K09), legacy_v0 fail-closed protection (K06/K10), and zero duplicate side effects.
"""
from __future__ import annotations

import argparse
from datetime import UTC, date, datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

from sqlalchemy import text

from contracts.promotion import compute_evidence_fingerprint
from engines.promotion import CALCULATION_VERSION, load_promotion_policy
from infra.db import get_engine
from infra.promotion_portfolio import (
    compute_caller_intent_fingerprint,
    create_planning_cycle,
    lookup_portfolio_replay,
    plan_and_persist_portfolio,
)
from infra.promotion_store import PromotionConflictError
from scripts.plan_promotions import _build_candidates_from_db
from scripts.redaction import redact_argv


def _seed(conn, *, wv: str, sku: str, sid: str, cyc: str, on_hand: int = 500) -> None:
    conn.execute(text("INSERT INTO core.store (store_id,name,region,format,source,world_version) VALUES (:s,:s,'SOUTH','SUPERMARKET','kmat',:w) ON CONFLICT DO NOTHING"), {"s": sid, "w": wv})
    conn.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES (:sku,:sku,'snacks','NATIONAL',1,'kg',6.0000,'GBP',false,'kmat',:w) ON CONFLICT DO NOTHING"), {"sku": sku, "w": wv})
    conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',10.00,'kmat',:w) ON CONFLICT DO NOTHING"), {"sku": sku, "w": wv})
    conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',:oh,'kmat',:w) ON CONFLICT DO NOTHING"), {"sku": sku, "s": sid, "oh": on_hand, "w": wv})
    create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id="baseline", category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))


def _insert_historical_plan_clone(conn, *, source_ik: str, new_ik: str, fp: str, fp_ver: str) -> str:
    pid = uuid4()
    conn.execute(text("""
        INSERT INTO promotion.portfolio_plan (
            plan_id, run_id, cycle_id, world_version, scenario_id, category, currency,
            business_date, knowledge_cutoff, solver_used, is_optimal_proven, states_evaluated,
            budget_limit, budget_used, total_delta_vs_baseline, total_conservative_delta,
            selected_count, evaluated_count, policy_version, policy_digest, calculation_version,
            request_fingerprint, request_fingerprint_version, evidence_fingerprint, content_checksum, status, idempotency_key
        ) SELECT
            :pid, run_id, cycle_id, world_version, scenario_id, category, currency,
            business_date, knowledge_cutoff, solver_used, is_optimal_proven, states_evaluated,
            budget_limit, budget_used, total_delta_vs_baseline, total_conservative_delta,
            selected_count, evaluated_count, policy_version, policy_digest, calculation_version,
            :fp, :fp_ver, evidence_fingerprint, :chk, 'PENDING', :new_ik
        FROM promotion.portfolio_plan WHERE idempotency_key = :src_ik
    """), {"pid": pid, "fp": fp, "fp_ver": fp_ver, "chk": uuid4().hex + uuid4().hex, "new_ik": new_ik, "src_ik": source_ik})
    return str(pid)


def run_compatibility_matrix(db_url: str, out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    eng = get_engine(db_url)
    _, pol_digest = load_promotion_policy()
    bdate = date(2026, 11, 29)
    kc = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    cases: list[dict] = []

    def rec(kid: str, title: str, ok: bool, detail: dict) -> None:
        cases.append({"case_id": kid, "title": title, "status": "PASS" if ok else "FAIL", **detail})
        print(f"[{kid}] {title}: {'PASS' if ok else 'FAIL'}")

    # Shared setup
    tag = uuid4().hex[:5]
    wv, sku, sid, cyc = f"kmat-{tag}", f"SKU-K-{tag}", f"S-K-{tag}", f"CYC-K-{tag}"
    with eng.begin() as conn:
        _seed(conn, wv=wv, sku=sku, sid=sid, cyc=cyc, on_hand=160)
        src_map = {}
        cands = _build_candidates_from_db(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=bdate, knowledge_cutoff=kc, specs=[{"candidate_id": "K-C1", "sku": sku, "store_scope": sid, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "20.00"}], source_inputs_out=src_map)
        base_fp_v0 = compute_evidence_fingerprint({
            "fingerprint_version": "derived_candidates_v0",
            "world_version": wv, "scenario_id": "baseline", "category": "snacks",
            "cycle_id": cyc, "campaign_ref_prefix": "PORT", "business_date": bdate.isoformat(),
            "explicit_knowledge_cutoff": None, "budget_limit_arg": None,
            "policy_digest": pol_digest, "calculation_version": CALCULATION_VERSION,
            "candidates": [c.model_dump(mode="python") for c in sorted(cands, key=lambda x: x.candidate_id)],
        })
        transitional_fp_v0 = compute_evidence_fingerprint({
            "fingerprint_version": "derived_candidates_v0",
            "world_version": wv, "scenario_id": "baseline", "category": "snacks",
            "cycle_id": cyc, "campaign_ref_prefix": "PORT", "business_date": bdate.isoformat(),
            "explicit_knowledge_cutoff": None, "budget_limit_arg": None,
            "policy_digest": pol_digest, "calculation_version": CALCULATION_VERSION,
            "conservative_demand_by_candidate_id": None,
            "upside_demand_by_candidate_id": None,
            "candidates": [c.model_dump(mode="python") for c in sorted(cands, key=lambda x: x.candidate_id)],
        })
        ik_k01 = f"k01-{tag}"
        p_k01 = plan_and_persist_portfolio(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=bdate, knowledge_cutoff=kc, candidates=cands, cycle_id=cyc, idempotency_key=ik_k01, source_inputs_by_candidate_id=src_map)

        # K01: Previous-format derived_candidates_v0 (no scenario maps) matches canonical historical hash & replays!
        r_k01 = plan_and_persist_portfolio(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=bdate, knowledge_cutoff=kc, candidates=cands, cycle_id=cyc, idempotency_key=ik_k01, source_inputs_by_candidate_id=src_map)
        rec("K01", "Previous derived_candidates_v0 without scenario maps preserves exact hash & replays", p_k01["request_fingerprint"] == base_fp_v0 and r_k01["replayed"] is True and r_k01["plan_id"] == p_k01["plan_id"], {"expected_fp": base_fp_v0, "actual_fp": p_k01["request_fingerprint"], "replayed": r_k01["replayed"]})

        # K09: Transitional R3B.2V3-B null-map plan remains replayable when no scenario maps supplied
        ik_k09 = f"k09-{tag}"
        pid_k09 = _insert_historical_plan_clone(conn, source_ik=ik_k01, new_ik=ik_k09, fp=transitional_fp_v0, fp_ver="derived_candidates_v0")
        r_k09 = plan_and_persist_portfolio(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=bdate, knowledge_cutoff=kc, candidates=cands, cycle_id=cyc, idempotency_key=ik_k09, source_inputs_by_candidate_id=src_map)
        rec("K09", "Transitional R3B.2V3-B null-map derived_candidates_v0 plan replays cleanly", r_k09["replayed"] is True and r_k09["plan_id"] == pid_k09, {"transitional_fp": transitional_fp_v0, "replayed": r_k09["replayed"]})

        # K06: legacy_v0 fails closed with LEGACY_FINGERPRINT_UNVERIFIABLE
        ik_k06 = f"k06-{tag}"
        _insert_historical_plan_clone(conn, source_ik=ik_k01, new_ik=ik_k06, fp="0" * 64, fp_ver="legacy_v0")
        try:
            lookup_portfolio_replay(conn, world_version=wv, scenario_id="baseline", category="snacks", idempotency_key=ik_k06, request_fingerprint=base_fp_v0)
            rec("K06", "legacy_v0 fails closed", False, {"error": "NO_ERROR"})
        except PromotionConflictError as exc:
            rec("K06", "legacy_v0 fails closed with LEGACY_FINGERPRINT_UNVERIFIABLE", exc.code == "LEGACY_FINGERPRINT_UNVERIFIABLE", {"code": exc.code})

        # K10: Different caller intent cannot pass through legacy/transitional compatibility fallback
        try:
            plan_and_persist_portfolio(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=bdate, knowledge_cutoff=kc, candidates=cands, cycle_id=cyc, idempotency_key=ik_k09, source_inputs_by_candidate_id=src_map, conservative_demand_by_candidate_id={"K-C1": 140}, upside_demand_by_candidate_id={"K-C1": 160})
            rec("K10", "Different intent rejected against transitional row", False, {"error": "NO_ERROR"})
        except PromotionConflictError as exc:
            rec("K10", "Different caller intent cannot bypass via compatibility fallback", exc.code == "IDEMPOTENCY_CONTENT_CONFLICT", {"code": exc.code})

    # K02, K03, K04, K05, K08: caller_intent_v1 with stock-collapsed raw scenario inputs & DB mutation replay
    tag2 = uuid4().hex[:5]
    wv2, sku2, sid2, cyc2 = f"kmat2-{tag2}", f"SKU-K2-{tag2}", f"S-K2-{tag2}", f"CYC-K2-{tag2}"
    spec_a = [{"candidate_id": "K2-C1", "sku": sku2, "store_scope": sid2, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "conservative_demand_units": 140, "upside_demand_units": 160, "available_stock_units": 160, "incremental_fixed_cost": "20.00"}]
    spec_a_canon = [{"incremental_fixed_cost": "20", "available_stock_units": 160, "upside_demand_units": 160, "conservative_demand_units": 140, "expected_demand_units": 150, "baseline_fulfilled_units": 80, "promo_price": "9", "window_end": "2026-12-08", "window_start": "2026-12-01", "store_scope": sid2, "sku": sku2, "candidate_id": "K2-C1"}]
    spec_b = [{**spec_a[0], "upside_demand_units": 180}]

    fp_a = compute_caller_intent_fingerprint(mode="candidates_json", world_version=wv2, scenario_id="baseline", category="snacks", cycle_id=cyc2, business_date=bdate, explicit_knowledge_cutoff=None, budget_limit=None, raw_specs=spec_a, policy_digest=pol_digest)
    fp_a_canon = compute_caller_intent_fingerprint(mode="candidates_json", world_version=wv2, scenario_id="baseline", category="snacks", cycle_id=cyc2, business_date=bdate, explicit_knowledge_cutoff=None, budget_limit=None, raw_specs=spec_a_canon, policy_digest=pol_digest)
    fp_b = compute_caller_intent_fingerprint(mode="candidates_json", world_version=wv2, scenario_id="baseline", category="snacks", cycle_id=cyc2, business_date=bdate, explicit_knowledge_cutoff=None, budget_limit=None, raw_specs=spec_b, policy_digest=pol_digest)
    rec("K05", "Reordered keys and equivalent numeric representations canonicalize identically", fp_a == fp_a_canon, {"fp_a": fp_a, "fp_a_canon": fp_a_canon})

    ik_k2 = f"k2-{tag2}"
    with eng.begin() as conn:
        _seed(conn, wv=wv2, sku=sku2, sid=sid2, cyc=cyc2, on_hand=160)
        s2, c2d, u2d = {}, {}, {}
        ca2 = _build_candidates_from_db(conn, world_version=wv2, scenario_id="baseline", category="snacks", business_date=bdate, knowledge_cutoff=kc, specs=spec_a, source_inputs_out=s2, conservative_demand_out=c2d, upside_demand_out=u2d)
        p_a = plan_and_persist_portfolio(conn, world_version=wv2, scenario_id="baseline", category="snacks", business_date=bdate, knowledge_cutoff=kc, caller_intent_fingerprint=fp_a, candidates=ca2, cycle_id=cyc2, idempotency_key=ik_k2, source_inputs_by_candidate_id=s2, conservative_demand_by_candidate_id=c2d, upside_demand_by_candidate_id=u2d)
        # Count side effects before replays
        counts_before = {
            "plans": int(conn.execute(text("SELECT count(*) FROM promotion.portfolio_plan WHERE world_version=:w"), {"w": wv2}).scalar_one()),
            "recs": int(conn.execute(text("SELECT count(*) FROM promotion.recommendation WHERE world_version=:w"), {"w": wv2}).scalar_one()),
            "res": int(conn.execute(text("SELECT count(*) FROM promotion.budget_reservation WHERE world_version=:w"), {"w": wv2}).scalar_one()),
            "outbox": int(conn.execute(text("SELECT count(*) FROM events.outbox WHERE world_version=:w"), {"w": wv2}).scalar_one()),
            "audit": int(conn.execute(text("SELECT count(*) FROM audit.log WHERE subject=:s"), {"s": f"promotion_portfolio_plan:{p_a['plan_id']}"}).scalar_one()),
        }
        # K04: Replay identical explicit scenario map
        rep_k04 = plan_and_persist_portfolio(conn, world_version=wv2, scenario_id="baseline", category="snacks", business_date=bdate, knowledge_cutoff=kc, caller_intent_fingerprint=fp_a, candidates=ca2, cycle_id=cyc2, idempotency_key=ik_k2, source_inputs_by_candidate_id=s2, conservative_demand_by_candidate_id=c2d, upside_demand_by_candidate_id=u2d)
        rec("K04", "Unchanged explicit scenario maps replay cleanly", rep_k04["replayed"] is True and rep_k04["plan_id"] == p_a["plan_id"], {"replayed": rep_k04["replayed"]})

        # Mutate DB inventory & cost, then replay via caller_intent_v1 -> K02!
        conn.execute(text("UPDATE facts.stock_snapshot SET on_hand=50 WHERE sku=:s AND world_version=:w"), {"s": sku2, "w": wv2})
        conn.execute(text("UPDATE core.product SET cost=8.5000 WHERE sku=:s AND world_version=:w"), {"s": sku2, "w": wv2})
        rep_k02 = lookup_portfolio_replay(conn, world_version=wv2, scenario_id="baseline", category="snacks", idempotency_key=ik_k2, request_fingerprint=fp_a)
        rec("K02", "Identical caller_intent_v1 replays after DB inventory & cost mutation", rep_k02 is not None and rep_k02["replayed"] is True and rep_k02["plan_id"] == p_a["plan_id"], {"replayed": rep_k02["replayed"] if rep_k02 else None})

        # K03: Changed raw upside (160 -> 180) with stock=160 collapses economically but MUST conflict!
        try:
            lookup_portfolio_replay(conn, world_version=wv2, scenario_id="baseline", category="snacks", idempotency_key=ik_k2, request_fingerprint=fp_b)
            rec("K03", "Changed raw scenario input conflicts despite collapsed economics", False, {"error": "NO_ERROR"})
        except PromotionConflictError as exc:
            rec("K03", "Changed raw scenario input conflicts despite collapsed economics", fp_a != fp_b and exc.code == "IDEMPOTENCY_CONTENT_CONFLICT", {"code": exc.code, "fp_a": fp_a, "fp_b": fp_b})

        counts_after = {
            "plans": int(conn.execute(text("SELECT count(*) FROM promotion.portfolio_plan WHERE world_version=:w"), {"w": wv2}).scalar_one()),
            "recs": int(conn.execute(text("SELECT count(*) FROM promotion.recommendation WHERE world_version=:w"), {"w": wv2}).scalar_one()),
            "res": int(conn.execute(text("SELECT count(*) FROM promotion.budget_reservation WHERE world_version=:w"), {"w": wv2}).scalar_one()),
            "outbox": int(conn.execute(text("SELECT count(*) FROM events.outbox WHERE world_version=:w"), {"w": wv2}).scalar_one()),
            "audit": int(conn.execute(text("SELECT count(*) FROM audit.log WHERE subject=:s"), {"s": f"promotion_portfolio_plan:{p_a['plan_id']}"}).scalar_one()),
        }
        rec("K08", "Zero duplicate plans, recommendations, reservations, audit, or outbox rows on replay", counts_before == counts_after, {"before": counts_before, "after": counts_after})

    # K07: Boolean, negative, malformed scenario quantities rejected
    bad_results = []
    for fld, val in (("conservative_demand_units", True), ("upside_demand_units", False), ("conservative_demand_units", -5), ("upside_demand_units", "180"), ("upside_demand_units", 180.5)):
        try:
            compute_caller_intent_fingerprint(mode="candidates_json", world_version="w", scenario_id="baseline", category="snacks", cycle_id="c", business_date=bdate, explicit_knowledge_cutoff=None, budget_limit=None, raw_specs=[{**spec_a[0], fld: val}], policy_digest=pol_digest)
            bad_results.append((fld, repr(val), False))
        except ValueError:
            bad_results.append((fld, repr(val), True))
    rec("K07", "Boolean, negative, and malformed scenario quantities rejected", all(x[2] for x in bad_results), {"checks": bad_results})

    eng.dispose()
    all_ok = all(c["status"] == "PASS" for c in cases)
    doc = {
        "runner": "scripts/run_fingerprint_compat_matrix.py",
        "phase": "UC4 Phase 5.1-R3B.2V3-B1",
        "command": redact_argv(sys.argv),
        "all_passed": all_ok,
        "passed_count": sum(1 for c in cases if c["status"] == "PASS"),
        "total_cases": len(cases),
        "cases": cases,
    }
    p = out_dir / "fingerprint-compatibility-matrix.json"
    p.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    print(f"SAVED {p}: {doc['passed_count']}/{doc['total_cases']} PASS (all_passed={all_ok})")
    return doc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db-url", default=os.environ.get("DATABASE_URL"))
    ap.add_argument("--output-dir", default=".")
    args = ap.parse_args()
    if not args.db_url:
        ap.error("--db-url or DATABASE_URL is required")
    doc = run_compatibility_matrix(args.db_url, Path(args.output_dir))
    return 0 if doc["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
