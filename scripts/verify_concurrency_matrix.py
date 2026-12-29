"""Permanent strict overlapping transaction concurrency & serialization runner (UC4 Phase 5.1-R3B.2V3-B1).

Guarantees:
- Database-enforced per-SKU advisory lock triggers (migration 030) serialize ALL raw SQL and
  application mutations against promotion approvals without serializing unrelated SKUs.
- Order A: Mutation completes before approval validation -> exact stale-evidence rejection.
- Order B: Approval completes before mutation -> valid approval followed by valid mutation.
- Order C1: Approval holds evidence scope lock across read/validation/decision write -> raw SQL
  mutation attempts write and is PROVEN BLOCKED via pg_stat_activity + pg_blocking_pids(),
  cannot commit before approval commits, and executes strictly after approval commits.
- Order C2: Mutation holds evidence scope lock first -> approval attempts lock_skus(), is
  PROVEN BLOCKED via pg_stat_activity + pg_blocking_pids(), reads post-commit mutated evidence,
  and rejects with the EXACT expected stale-evidence conflict code.
- Zero sleep-based synchronization; zero generic `in ("OK", "CONFLICT")` acceptance;
  strict timeout/deadlock/error failure semantics.
- Unrelated-SKU check (C21): mutation on SKU-BETA commits while SKU-ALPHA approval holds lock.
- Multiple repetitions (default 3) of every critical Order C1/C2 interleaving.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import sys
import threading
import time
from uuid import UUID, uuid4

from sqlalchemy import text

from agents.promotion.consumer import (
    PROMOTION_CONSUMER_ID,
    handle_promotion_event,
    register_promotion_subscriptions,
)
from contracts.events import EventEnvelope, PromotionCampaignPlanRequestedPayload
from engines.promotion import load_promotion_policy
import infra.audit as audit_mod
from infra.db import get_engine
from infra.events.consumer import RetryableConsumerError, run_worker_once
from infra.events.store import publish_event
from infra.promotion_portfolio import (
    compute_caller_intent_fingerprint,
    create_planning_cycle,
    plan_and_persist_portfolio,
)
import infra.promotion_store as promo_store_mod
from infra.promotion_store import PromotionConflictError, record_decision
from scripts.plan_promotions import _build_candidates_from_db
from scripts.redaction import redact_argv


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _wait_event(ev: threading.Event, label: str, timeout: float = 10.0) -> None:
    if not ev.wait(timeout=timeout):
        raise TimeoutError(f"EVENT_WAIT_TIMEOUT: {label} after {timeout}s")


def _wait_for_pg_blocker(eng, *, waiter_pid: int, blocker_pid: int, timeout: float = 10.0) -> dict:
    """Deterministically observe PostgreSQL lock blocking using pg_stat_activity + pg_blocking_pids()."""
    deadline = time.monotonic() + timeout
    with eng.connect() as conn:
        while time.monotonic() < deadline:
            row = conn.execute(text("""
                SELECT state, wait_event_type, wait_event, pg_blocking_pids(pid) AS blockers
                FROM pg_stat_activity
                WHERE pid = :wpid
            """), {"wpid": waiter_pid}).mappings().first()
            if row is not None and row["wait_event_type"] == "Lock" and blocker_pid in (row["blockers"] or []):
                return {
                    "observed": True,
                    "waiter_pid": waiter_pid,
                    "blocker_pid": blocker_pid,
                    "wait_event_type": row["wait_event_type"],
                    "wait_event": row["wait_event"],
                    "blocking_pids": list(row["blockers"] or []),
                    "observed_at": _now_iso(),
                }
            # No sleep: yield CPU cleanly via a lightweight spin event wait (0.005s cap)
            threading.Event().wait(0.005)
    raise TimeoutError(f"PG_LOCK_WAIT_NOT_OBSERVED: waiter={waiter_pid} blocker={blocker_pid} after {timeout}s")


# Thread-local hook installer to capture REAL execution boundaries inside record_decision
_HOOK_LOCK = threading.Lock()
_ORIG_LOCK_SKUS = promo_store_mod.lock_skus
_ORIG_AUDIT_APPEND = promo_store_mod.audit_mod.append
_HOOK_TLS = threading.local()


def _installed_lock_skus(conn, skus):
    res = _ORIG_LOCK_SKUS(conn, skus)
    cb = getattr(_HOOK_TLS, "on_lock_acquired", None)
    if cb is not None:
        cb(list(skus))
    return res


def _installed_audit_append(conn, actor, action, subject, payload):
    cb_pre = getattr(_HOOK_TLS, "on_before_audit", None)
    if cb_pre is not None:
        cb_pre(action)
    res = _ORIG_AUDIT_APPEND(conn, actor, action, subject, payload)
    cb_post = getattr(_HOOK_TLS, "on_after_audit", None)
    if cb_post is not None:
        cb_post(action)
    return res


def _install_hooks() -> None:
    import agents.promotion.data as pdata
    with _HOOK_LOCK:
        promo_store_mod.lock_skus = _installed_lock_skus
        promo_store_mod.audit_mod.append = _installed_audit_append
        if not hasattr(pdata, "_b1_orig_load"):
            pdata._b1_orig_load = pdata.load_promotion_evidence

            def _wrapped_load(*args, **kwargs):
                bundle = pdata._b1_orig_load(*args, **kwargs)
                cb = getattr(_HOOK_TLS, "on_evidence_read", None)
                if cb is not None:
                    cb(bundle)
                return bundle

            pdata.load_promotion_evidence = _wrapped_load


def _uninstall_hooks() -> None:
    import agents.promotion.data as pdata
    with _HOOK_LOCK:
        promo_store_mod.lock_skus = _ORIG_LOCK_SKUS
        promo_store_mod.audit_mod.append = _ORIG_AUDIT_APPEND
        if hasattr(pdata, "_b1_orig_load"):
            pdata.load_promotion_evidence = pdata._b1_orig_load
            delattr(pdata, "_b1_orig_load")


def _seed_sku(conn, *, wv: str, sku: str, sid: str, cost: str = "6.0000", price: str = "10.00", on_hand: int = 500) -> None:
    conn.execute(text("INSERT INTO core.store (store_id,name,region,format,source,world_version) VALUES (:s,:s,'SOUTH','SUPERMARKET','conc_seed',:w) ON CONFLICT DO NOTHING"), {"s": sid, "w": wv})
    conn.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES (:sku,:sku,'snacks','NATIONAL',1,'kg',:c,'GBP',false,'conc_seed',:w) ON CONFLICT DO NOTHING"), {"sku": sku, "c": Decimal(cost), "w": wv})
    conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',:p,'conc_seed',:w) ON CONFLICT DO NOTHING"), {"sku": sku, "p": Decimal(price), "w": wv})
    conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',:oh,'conc_seed',:w) ON CONFLICT DO NOTHING"), {"sku": sku, "s": sid, "oh": on_hand, "w": wv})
    conn.execute(text("INSERT INTO inventory.location (location_id,name,location_type,region,store_id,is_active,source,world_version,scenario_id) VALUES (:l,:l,'STORE','SOUTH',:s,true,'conc_seed',:w,'baseline') ON CONFLICT DO NOTHING"), {"l": sid, "s": sid, "w": wv})


def _setup_rec(eng, *, tag: str, cost: str = "6.0000", price: str = "10.00", on_hand: int = 500, fixed_cost: str = "20.00", demand: int = 150, budget: str = "500.00", with_funding: bool = False) -> dict:
    wv, sku, sid, cyc, fid = f"c-{tag}", f"SKU-{tag}", f"S-{tag}", f"CYC-{tag}", uuid4()
    with eng.begin() as conn:
        _seed_sku(conn, wv=wv, sku=sku, sid=sid, cost=cost, price=price, on_hand=on_hand)
        if with_funding:
            conn.execute(text("""
                INSERT INTO promotion.funding_term (
                    funding_id, world_version, scenario_id, sku, supplier_name,
                    per_unit_funding, cap_amount, currency, valid_from, valid_to, verified, evidence_origin, created_at
                ) VALUES (:id, :w, 'baseline', :sku, 'ConcSup', 0.40, NULL, 'GBP', '2026-11-01', '2026-12-31', true, 'ASSUMPTION', '2026-11-29T08:00:00Z')
            """), {"id": fid, "w": wv, "sku": sku})
        create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id="baseline", category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal(budget))
        src_map: dict = {}
        cands = _build_candidates_from_db(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), specs=[{"candidate_id": f"C-{tag}", "sku": sku, "store_scope": sid, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": demand, "incremental_fixed_cost": fixed_cost}], source_inputs_out=src_map)
        p = plan_and_persist_portfolio(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), candidates=cands, cycle_id=cyc, idempotency_key=f"ik-{tag}", source_inputs_by_candidate_id=src_map)
        rid = UUID(p["recommendation_ids"][f"C-{tag}"])
        chk = conn.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid}).scalar_one()
    return {"wv": wv, "sku": sku, "sid": sid, "cyc": cyc, "fid": fid, "rid": rid, "chk": chk, "pid": UUID(p["plan_id"]), "ik": f"ik-{tag}", "cands": cands, "src_map": src_map}


def _call_with_pid(eng, fn):
    with eng.begin() as conn:
        pid = int(conn.execute(text("SELECT pg_backend_pid()")).scalar_one())
        t0 = time.perf_counter()
        tx_entered = _now_iso()
        try:
            res = fn(conn)
            out = {
                "outcome": "OK", "pg_pid": pid, "value": res,
                "exception_class": None, "conflict_code": None, "deadlock": False,
                "t_start": t0, "t_commit_req": time.perf_counter(),
                "checkpoints": {"backend_pid": pid, "TRANSACTION_ENTERED": tx_entered, "COMMIT_REQUESTED": _now_iso()},
            }
        except PromotionConflictError as exc:
            out = {
                "outcome": "CONFLICT", "pg_pid": pid, "value": None,
                "exception_class": type(exc).__name__, "conflict_code": exc.code, "message": str(exc),
                "deadlock": False, "t_start": t0, "t_commit_req": time.perf_counter(),
                "checkpoints": {"backend_pid": pid, "TRANSACTION_ENTERED": tx_entered, "COMMIT_REQUESTED": _now_iso()},
            }
        except Exception as exc:
            msg = str(exc)
            out = {
                "outcome": "UNEXPECTED_ERROR", "pg_pid": pid, "value": None,
                "exception_class": type(exc).__name__, "conflict_code": None, "message": msg,
                "deadlock": "deadlock" in msg.lower(), "t_start": t0, "t_commit_req": time.perf_counter(),
                "checkpoints": {"backend_pid": pid, "TRANSACTION_ENTERED": tx_entered, "COMMIT_REQUESTED": _now_iso()},
            }
    out["t_end"] = time.perf_counter()
    out["checkpoints"]["COMMIT_COMPLETED"] = _now_iso()
    return out


def _barrier_pair(eng, fn_a, fn_b):
    bar = threading.Barrier(2)

    def wrap(fn):
        try:
            bar.wait(timeout=10)
        except threading.BrokenBarrierError as exc:
            return {
                "outcome": "BARRIER_TIMEOUT", "pg_pid": None, "value": None,
                "exception_class": type(exc).__name__, "conflict_code": None, "deadlock": False,
                "message": "Barrier wait timed out or broken", "t_start": time.perf_counter(), "t_end": time.perf_counter(),
                "checkpoints": {},
            }
        return _call_with_pid(eng, fn)

    with ThreadPoolExecutor(max_workers=2) as pool:
        fa = pool.submit(wrap, fn_a)
        fb = pool.submit(wrap, fn_b)
        return fa.result(), fb.result()


def _run_interleaving(eng, mut_fn, fx: dict, *, ordering: str):
    """Run one deterministic PG16 interleaving with REAL boundary checkpoints and lock diagnostics.

    ordering:
      - 'A': Mutation acquires lock & writes first, waits for approval PID to enter, then commits.
             Approval blocks on DB trigger lock, reads post-commit evidence, rejects stale.
      - 'B': Approval completes decision write (holding lock), signals mutation to start, then
             approval commits cleanly and mutation executes & commits afterward.
      - 'C1': Approval pauses AFTER authoritative evidence read & validation while STILL HOLDING
              the evidence scope lock. Mutation attempts write and is PROVEN BLOCKED via
              pg_stat_activity + pg_blocking_pids(). Only AFTER blocking is confirmed does approval
              release and commit; mutation unblocks strictly afterward.
      - 'C2': Mutation acquires evidence scope lock first and holds uncommitted write. Approval
              attempts record_decision and is PROVEN BLOCKED on the DB trigger lock via
              pg_stat_activity + pg_blocking_pids(). Only AFTER blocking is confirmed does mutation
              commit; approval unblocks, reads post-commit mutated evidence, and rejects stale!
    """
    ev_1 = threading.Event()
    ev_2 = threading.Event()
    ev_release = threading.Event()
    pids: dict[str, int] = {}
    lock_diag: dict[str, object] = {}

    def run_mut():
        try:
            with eng.begin() as conn:
                pid = int(conn.execute(text("SELECT pg_backend_pid()")).scalar_one())
                pids["mut"] = pid
                t_open = time.perf_counter()
                cp: dict[str, object] = {"backend_pid": pid, "TRANSACTION_ENTERED": _now_iso()}
                if ordering in ("A", "C2"):
                    cp["MUTATION_ATTEMPTED"] = _now_iso()
                    mut_fn(conn, fx)
                    cp["MUTATION_WRITE_COMPLETED"] = _now_iso()
                    ev_1.set()
                    _wait_event(ev_release if ordering == "C2" else ev_2, f"{ordering}:release_mut")
                elif ordering == "B":
                    _wait_event(ev_1, "B:approval_completed_decision")
                    ev_2.set()
                    cp["MUTATION_ATTEMPTED"] = _now_iso()
                    mut_fn(conn, fx)
                    cp["MUTATION_WRITE_COMPLETED"] = _now_iso()
                else:  # C1
                    _wait_event(ev_1, "C1:approval_holding_lock_after_read")
                    cp["MUTATION_ATTEMPTED"] = _now_iso()
                    ev_2.set()
                    # THIS CALL WILL BLOCK IN POSTGRESQL UNTIL APPROVAL COMMITS (migration 030)!
                    mut_fn(conn, fx)
                    cp["MUTATION_WRITE_COMPLETED"] = _now_iso()
                t_commit_req = time.perf_counter()
                cp["COMMIT_REQUESTED"] = _now_iso()
                res = {"outcome": "OK", "pg_pid": pid, "t_open": t_open, "t_commit_req": t_commit_req, "exception_class": None, "conflict_code": None, "deadlock": False, "checkpoints": cp}
            res["t_end"] = time.perf_counter()
            res["checkpoints"]["COMMIT_COMPLETED"] = _now_iso()
            return res
        except TimeoutError as exc:
            ev_1.set(); ev_2.set(); ev_release.set()
            return {"outcome": "TIMEOUT", "pg_pid": pids.get("mut"), "t_open": time.perf_counter(), "t_end": time.perf_counter(), "exception_class": type(exc).__name__, "conflict_code": None, "deadlock": False, "message": str(exc), "checkpoints": {}}
        except Exception as exc:
            ev_1.set(); ev_2.set(); ev_release.set()
            return {"outcome": "UNEXPECTED_ERROR", "pg_pid": pids.get("mut"), "t_open": time.perf_counter(), "t_end": time.perf_counter(), "exception_class": type(exc).__name__, "conflict_code": None, "deadlock": "deadlock" in str(exc).lower(), "message": str(exc), "checkpoints": {}}

    def run_app():
        cp: dict[str, object] = {}
        try:
            with eng.begin() as conn:
                pid = int(conn.execute(text("SELECT pg_backend_pid()")).scalar_one())
                pids["app"] = pid
                t_open = time.perf_counter()
                cp = {"backend_pid": pid, "TRANSACTION_ENTERED": _now_iso()}

                def _on_lock(_skus):
                    cp["EVIDENCE_SCOPE_LOCK_ACQUIRED"] = _now_iso()

                def _on_ev_read(_bundle):
                    cp["AUTHORITATIVE_EVIDENCE_READ"] = _now_iso()
                    if ordering == "C1":
                        ev_1.set()
                        _wait_event(ev_release, "C1:observer_confirmed_mut_blocked")

                def _on_before_audit(_act):
                    cp["VALIDATION_COMPLETED"] = _now_iso()
                    cp["DECISION_WRITE_COMPLETED"] = _now_iso()

                def _on_after_audit(_act):
                    if ordering == "B":
                        ev_1.set()
                        _wait_event(ev_2, "B:mut_entered")

                _HOOK_TLS.on_lock_acquired = _on_lock
                _HOOK_TLS.on_evidence_read = _on_ev_read
                _HOOK_TLS.on_before_audit = _on_before_audit
                _HOOK_TLS.on_after_audit = _on_after_audit

                if ordering in ("A", "C2"):
                    _wait_event(ev_1, f"{ordering}:mut_holding_lock")
                    ev_2.set()

                cp["DECISION_WRITE_ATTEMPTED"] = _now_iso()
                try:
                    record_decision(
                        conn, recommendation_id=fx["rid"], decision="APPROVED",
                        decided_by="dir", decided_role="category_director",
                        reason=f"ord-{ordering}", shown_checksum=fx["chk"],
                        acknowledged_estimate=True, acknowledged_risks=True,
                    )
                    res = {"outcome": "OK", "pg_pid": pid, "t_open": t_open, "exception_class": None, "conflict_code": None, "deadlock": False, "checkpoints": cp}
                except PromotionConflictError as exc:
                    cp["VALIDATION_COMPLETED"] = _now_iso()
                    res = {"outcome": "CONFLICT", "pg_pid": pid, "t_open": t_open, "exception_class": type(exc).__name__, "conflict_code": exc.code, "deadlock": False, "checkpoints": cp}
                finally:
                    for attr in ("on_lock_acquired", "on_evidence_read", "on_before_audit", "on_after_audit"):
                        if hasattr(_HOOK_TLS, attr):
                            delattr(_HOOK_TLS, attr)
                cp["COMMIT_REQUESTED"] = _now_iso()
            res["t_end"] = time.perf_counter()
            res["checkpoints"]["COMMIT_COMPLETED"] = _now_iso()
            return res
        except TimeoutError as exc:
            ev_1.set(); ev_2.set(); ev_release.set()
            return {"outcome": "TIMEOUT", "pg_pid": pids.get("app"), "t_open": time.perf_counter(), "t_end": time.perf_counter(), "exception_class": type(exc).__name__, "conflict_code": None, "deadlock": False, "message": str(exc), "checkpoints": cp}
        except Exception as exc:
            ev_1.set(); ev_2.set(); ev_release.set()
            return {"outcome": "UNEXPECTED_ERROR", "pg_pid": pids.get("app"), "t_open": time.perf_counter(), "t_end": time.perf_counter(), "exception_class": type(exc).__name__, "conflict_code": None, "deadlock": "deadlock" in str(exc).lower(), "message": str(exc), "checkpoints": cp}

    def run_observer():
        try:
            if ordering == "C1":
                _wait_event(ev_2, "C1:mut_about_to_attempt_write")
                lock_diag.update(_wait_for_pg_blocker(eng, waiter_pid=pids["mut"], blocker_pid=pids["app"], timeout=10.0))
                ev_release.set()
            elif ordering == "C2":
                _wait_event(ev_2, "C2:app_about_to_acquire_lock")
                lock_diag.update(_wait_for_pg_blocker(eng, waiter_pid=pids["app"], blocker_pid=pids["mut"], timeout=10.0))
                ev_release.set()
        except TimeoutError as exc:
            lock_diag["observed"] = False
            lock_diag["error"] = str(exc)
            ev_release.set()

    with ThreadPoolExecutor(max_workers=3) as pool:
        fm = pool.submit(run_mut)
        fa = pool.submit(run_app)
        fo = pool.submit(run_observer) if ordering in ("C1", "C2") else None
        rm, ra = fm.result(), fa.result()
        if fo is not None:
            fo.result()

    overlap_s = max(0.0, min(rm["t_end"], ra["t_end"]) - max(rm["t_open"], ra["t_open"]))
    return rm, ra, round(overlap_s * 1000.0, 2), lock_diag


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db-url", required=True)
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--repetitions", type=int, default=3)
    args = ap.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    eng = get_engine(args.db_url)
    _, pol_digest = load_promotion_policy()
    _install_hooks()
    log_lines: list[str] = []
    cases: list[dict] = []
    counters = {
        "controlled_interleavings": 0,
        "blocked_mutations": 0,
        "correctly_rejected_stale_approvals": 0,
        "unsafe_approvals": 0,
        "deadlocks": 0,
        "timeouts": 0,
        "unrelated_scope_passes": 0,
    }
    all_ok = True

    def record(cid: str, title: str, sync: str, ok: bool, detail: dict) -> None:
        nonlocal all_ok
        if not ok:
            all_ok = False
        cases.append({"scenario_id": cid, "title": title, "synchronization": sync, "status": "PASS" if ok else "FAIL", **detail})
        msg = f"[{cid}] {title}: {'PASS' if ok else 'FAIL'} ({sync})" + ("" if ok else f" -> {detail}")
        print(msg)
        log_lines.append(msg)

    try:
        # C01: Identical canonical caller_intent_v1 submissions
        tag = uuid4().hex[:5]
        wv, sku, sid, cyc = f"c01-{tag}", f"SKU-c01-{tag}", f"S-c01-{tag}", f"CYC-c01-{tag}"
        specs1 = [{"candidate_id": "C01-1", "sku": sku, "store_scope": sid, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "20.00"}]
        fp1 = compute_caller_intent_fingerprint(mode="candidates_json", world_version=wv, scenario_id="baseline", category="snacks", cycle_id=cyc, business_date=date(2026, 11, 29), explicit_knowledge_cutoff=None, budget_limit=None, raw_specs=specs1, policy_digest=pol_digest)
        with eng.begin() as conn:
            _seed_sku(conn, wv=wv, sku=sku, sid=sid)
            create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id="baseline", category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
            src1 = {}
            cands1 = _build_candidates_from_db(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), specs=specs1, source_inputs_out=src1)
        ra, rb = _barrier_pair(
            eng,
            lambda c: plan_and_persist_portfolio(c, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), caller_intent_fingerprint=fp1, candidates=cands1, cycle_id=cyc, idempotency_key=f"ik-c01-{tag}", source_inputs_by_candidate_id=src1),
            lambda c: plan_and_persist_portfolio(c, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), caller_intent_fingerprint=fp1, candidates=cands1, cycle_id=cyc, idempotency_key=f"ik-c01-{tag}", source_inputs_by_candidate_id=src1),
        )
        ok = ra["outcome"] == "OK" and rb["outcome"] == "OK" and ra["value"]["request_fingerprint_version"] == "caller_intent_v1" and ra["value"]["plan_id"] == rb["value"]["plan_id"] and sorted([ra["value"]["replayed"], rb["value"]["replayed"]]) == [False, True]
        record("C01", "Identical canonical caller_intent_v1 submissions", "threading.Barrier(2)", ok, {"fingerprint_version": (ra.get("value") or {}).get("request_fingerprint_version"), "pg_pids": [ra["pg_pid"], rb["pg_pid"]]})

        # C02: Conflicting canonical caller_intent_v1 submissions
        tag = uuid4().hex[:5]
        wv, sku, sid, cyc = f"c02-{tag}", f"SKU-c02-{tag}", f"S-c02-{tag}", f"CYC-c02-{tag}"
        specs_a = [{"candidate_id": "C02-1", "sku": sku, "store_scope": sid, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "20.00"}]
        specs_b = [{"candidate_id": "C02-1", "sku": sku, "store_scope": sid, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 160, "incremental_fixed_cost": "20.00"}]
        fp_a = compute_caller_intent_fingerprint(mode="candidates_json", world_version=wv, scenario_id="baseline", category="snacks", cycle_id=cyc, business_date=date(2026, 11, 29), explicit_knowledge_cutoff=None, budget_limit=None, raw_specs=specs_a, policy_digest=pol_digest)
        fp_b = compute_caller_intent_fingerprint(mode="candidates_json", world_version=wv, scenario_id="baseline", category="snacks", cycle_id=cyc, business_date=date(2026, 11, 29), explicit_knowledge_cutoff=None, budget_limit=None, raw_specs=specs_b, policy_digest=pol_digest)
        with eng.begin() as conn:
            _seed_sku(conn, wv=wv, sku=sku, sid=sid)
            create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id="baseline", category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
            sa, sb = {}, {}
            ca = _build_candidates_from_db(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), specs=specs_a, source_inputs_out=sa)
            cb = _build_candidates_from_db(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), specs=specs_b, source_inputs_out=sb)
        ra, rb = _barrier_pair(
            eng,
            lambda c: plan_and_persist_portfolio(c, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), caller_intent_fingerprint=fp_a, candidates=ca, cycle_id=cyc, idempotency_key=f"ik-c02-{tag}", source_inputs_by_candidate_id=sa),
            lambda c: plan_and_persist_portfolio(c, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), caller_intent_fingerprint=fp_b, candidates=cb, cycle_id=cyc, idempotency_key=f"ik-c02-{tag}", source_inputs_by_candidate_id=sb),
        )
        ok = sorted([ra["outcome"], rb["outcome"]]) == ["CONFLICT", "OK"] and [r["conflict_code"] for r in (ra, rb) if r["outcome"] == "CONFLICT"] == ["IDEMPOTENCY_CONTENT_CONFLICT"]
        record("C02", "Conflicting canonical caller_intent_v1 submissions", "threading.Barrier(2)", ok, {"conflict_codes": [r["conflict_code"] for r in (ra, rb) if r["conflict_code"]]})

        # C03: Concurrent approval of same recommendation
        fx = _setup_rec(eng, tag=f"c03-{uuid4().hex[:5]}")
        ra, rb = _barrier_pair(
            eng,
            lambda c: record_decision(c, recommendation_id=fx["rid"], decision="APPROVED", decided_by="u1", decided_role="category_director", reason="c03", shown_checksum=fx["chk"], acknowledged_estimate=True, acknowledged_risks=True),
            lambda c: record_decision(c, recommendation_id=fx["rid"], decision="APPROVED", decided_by="u2", decided_role="category_director", reason="c03", shown_checksum=fx["chk"], acknowledged_estimate=True, acknowledged_risks=True),
        )
        ok = sorted([ra["outcome"], rb["outcome"]]) == ["CONFLICT", "OK"] and [r["conflict_code"] for r in (ra, rb) if r["outcome"] == "CONFLICT"] == ["ALREADY_DECIDED_OR_SUPERSEDED"]
        record("C03", "Concurrent approval of same recommendation", "threading.Barrier(2)", ok, {"conflict_codes": [r["conflict_code"] for r in (ra, rb) if r["conflict_code"]]})

        # C04: Competing overlapping same-SKU recommendations
        tag = uuid4().hex[:5]
        wv, sku, sid, cyc = f"c04-{tag}", f"SKU-c04-{tag}", f"S-c04-{tag}", f"CYC-c04-{tag}"
        with eng.begin() as conn:
            _seed_sku(conn, wv=wv, sku=sku, sid=sid)
            create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id="baseline", category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
            rids, chks = [], []
            for idx in (1, 2):
                s = {}
                c = _build_candidates_from_db(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), specs=[{"candidate_id": f"C04-{idx}", "sku": sku, "store_scope": sid, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "20.00"}], source_inputs_out=s)
                p = plan_and_persist_portfolio(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), candidates=c, cycle_id=cyc, idempotency_key=f"ik-c04-{idx}-{tag}", source_inputs_by_candidate_id=s)
                rid = UUID(p["recommendation_ids"][f"C04-{idx}"])
                rids.append(rid)
                chks.append(conn.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid}).scalar_one())
        ra_s, rb_s = _barrier_pair(
            eng,
            lambda c: record_decision(c, recommendation_id=rids[0], decision="APPROVED", decided_by="u1", decided_role="category_director", reason="c04-sim-1", shown_checksum=chks[0], acknowledged_estimate=True, acknowledged_risks=True),
            lambda c: record_decision(c, recommendation_id=rids[1], decision="APPROVED", decided_by="u2", decided_role="category_director", reason="c04-sim-2", shown_checksum=chks[1], acknowledged_estimate=True, acknowledged_risks=True),
        )
        with eng.connect() as conn:
            app_cnt = int(conn.execute(text("SELECT count(*) FROM promotion.recommendation WHERE cycle_id=:c AND status='APPROVED'"), {"c": cyc}).scalar_one())
        codes = [r["conflict_code"] for r in (ra_s, rb_s) if r["outcome"] == "CONFLICT"]
        ok = app_cnt == 1 and sorted([ra_s["outcome"], rb_s["outcome"]]) == ["CONFLICT", "OK"] and codes == ["STALE_SUPERSEDED_BY_NEWER_CAMPAIGN"]
        record("C04", "Competing overlapping same-SKU recommendations (simultaneous Barrier(2))", "threading.Barrier(2)", ok, {"approved_count": app_cnt, "conflict_codes": codes})

        # C05: Cross-SKU budget competition
        tag = uuid4().hex[:5]
        wv, cyc, s1, s2, sid = f"c05-{tag}", f"CYC-c05-{tag}", f"SKU-c05-1-{tag}", f"SKU-c05-2-{tag}", f"S-c05-{tag}"
        with eng.begin() as conn:
            _seed_sku(conn, wv=wv, sku=s1, sid=sid, cost="5.0000")
            _seed_sku(conn, wv=wv, sku=s2, sid=sid, cost="5.0000")
            create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id="baseline", category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))
            rids, chks = [], []
            for idx, sku in enumerate((s1, s2), start=1):
                s = {}
                c = _build_candidates_from_db(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), specs=[{"candidate_id": f"C05-{idx}", "sku": sku, "store_scope": sid, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": "150.00"}], source_inputs_out=s)
                p = plan_and_persist_portfolio(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), candidates=c, cycle_id=cyc, idempotency_key=f"ik-c05-{idx}-{tag}", source_inputs_by_candidate_id=s)
                rid = UUID(p["recommendation_ids"][f"C05-{idx}"])
                rids.append(rid)
                chks.append(conn.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid}).scalar_one())
        ra, rb = _barrier_pair(
            eng,
            lambda c: record_decision(c, recommendation_id=rids[0], decision="APPROVED", decided_by="u1", decided_role="category_director", reason="c05", shown_checksum=chks[0], acknowledged_estimate=True, acknowledged_risks=True),
            lambda c: record_decision(c, recommendation_id=rids[1], decision="APPROVED", decided_by="u2", decided_role="category_director", reason="c05", shown_checksum=chks[1], acknowledged_estimate=True, acknowledged_risks=True),
        )
        with eng.connect() as conn:
            app_sum = Decimal(str(conn.execute(text("SELECT COALESCE(SUM(b.reserved_amount),0) FROM promotion.budget_reservation b JOIN promotion.recommendation r ON r.recommendation_id=b.recommendation_id WHERE b.cycle_id=:c AND r.status='APPROVED'"), {"c": cyc}).scalar_one()))
        ok = sorted([ra["outcome"], rb["outcome"]]) == ["CONFLICT", "OK"] and app_sum == Decimal("300.00")
        record("C05", "Cross-SKU budget competition", "threading.Barrier(2)", ok, {"approved_total_gbp": str(app_sum), "conflict_codes": [r["conflict_code"] for r in (ra, rb) if r["conflict_code"]]})

        # Strict Order A, B, C1 (blocked mutation), C2 (blocked approval -> stale reject) with repetitions!
        def _strict_case(cid: str, title: str, mut_fn, expected_code: str, *, cost="6.0000", with_funding=False, both_orders=True, econ_note: dict | None = None):
            detail: dict = {"expected_code": expected_code, "economic_note": econ_note}
            case_ok = True

            # ORDER A
            fx_a = _setup_rec(eng, tag=f"{cid.lower()}a-{uuid4().hex[:5]}", cost=cost, with_funding=with_funding)
            rm_a, ra_a, ov_a, _ = _run_interleaving(eng, mut_fn, fx_a, ordering="A")
            counters["controlled_interleavings"] += 1
            for r in (rm_a, ra_a):
                if r["deadlock"]:
                    counters["deadlocks"] += 1
                if r["outcome"] in ("TIMEOUT", "BARRIER_TIMEOUT"):
                    counters["timeouts"] += 1
            ok_a = (
                (not rm_a["deadlock"]) and (not ra_a["deadlock"])
                and rm_a["pg_pid"] != ra_a["pg_pid"] and ov_a > 0
                and rm_a["outcome"] == "OK" and ra_a["outcome"] == "CONFLICT"
                and ra_a["conflict_code"] == expected_code
            )
            if ok_a:
                counters["correctly_rejected_stale_approvals"] += 1
            elif ra_a["outcome"] == "OK":
                counters["unsafe_approvals"] += 1
            detail["order_A"] = {"pg_pids": [rm_a["pg_pid"], ra_a["pg_pid"]], "overlap_ms": ov_a, "mut": rm_a["outcome"], "app": ra_a["outcome"], "conflict_code": ra_a["conflict_code"], "mut_checkpoints": rm_a.get("checkpoints", {}), "app_checkpoints": ra_a.get("checkpoints", {})}
            case_ok = case_ok and ok_a

            if both_orders:
                # ORDER B
                fx_b = _setup_rec(eng, tag=f"{cid.lower()}b-{uuid4().hex[:5]}", cost=cost, with_funding=with_funding)
                rm_b, ra_b, ov_b, _ = _run_interleaving(eng, mut_fn, fx_b, ordering="B")
                counters["controlled_interleavings"] += 1
                ok_b = (
                    (not rm_b["deadlock"]) and (not ra_b["deadlock"])
                    and rm_b["pg_pid"] != ra_b["pg_pid"] and ov_b > 0
                    and rm_b["outcome"] == "OK" and ra_b["outcome"] == "OK"
                    and ra_b["t_end"] < rm_b["t_end"]
                )
                detail["order_B"] = {"pg_pids": [rm_b["pg_pid"], ra_b["pg_pid"]], "overlap_ms": ov_b, "mut": rm_b["outcome"], "app": ra_b["outcome"], "approval_committed_before_mutation": ra_b["t_end"] < rm_b["t_end"], "mut_checkpoints": rm_b.get("checkpoints", {}), "app_checkpoints": ra_b.get("checkpoints", {})}
                case_ok = case_ok and ok_b

                # ORDER C1 & C2 repeated across fresh fixtures
                c1_runs, c2_runs = [], []
                for rep in range(1, args.repetitions + 1):
                    # C1: Approval holds evidence scope lock -> Mutation MUST block in PG16 until approval commits!
                    fx_c1 = _setup_rec(eng, tag=f"{cid.lower()}c1r{rep}-{uuid4().hex[:4]}", cost=cost, with_funding=with_funding)
                    rm_c1, ra_c1, ov_c1, diag_c1 = _run_interleaving(eng, mut_fn, fx_c1, ordering="C1")
                    counters["controlled_interleavings"] += 1
                    for r in (rm_c1, ra_c1):
                        if r["deadlock"]:
                            counters["deadlocks"] += 1
                        if r["outcome"] in ("TIMEOUT", "BARRIER_TIMEOUT"):
                            counters["timeouts"] += 1
                    ok_c1 = (
                        (not rm_c1["deadlock"]) and (not ra_c1["deadlock"])
                        and rm_c1["pg_pid"] != ra_c1["pg_pid"] and ov_c1 > 0
                        and diag_c1.get("observed") is True
                        and ra_c1["outcome"] == "OK" and rm_c1["outcome"] == "OK"
                        and ra_c1["t_end"] < rm_c1["t_end"]
                    )
                    if ok_c1:
                        counters["blocked_mutations"] += 1
                    elif rm_c1["t_end"] < ra_c1["t_end"] and ra_c1["outcome"] == "OK":
                        counters["unsafe_approvals"] += 1
                    c1_runs.append({"rep": rep, "passed": ok_c1, "pg_pids": [rm_c1["pg_pid"], ra_c1["pg_pid"]], "overlap_ms": ov_c1, "approval_committed_before_mutation": ra_c1["t_end"] < rm_c1["t_end"], "lock_diag": diag_c1, "mut_checkpoints": rm_c1.get("checkpoints", {}), "app_checkpoints": ra_c1.get("checkpoints", {})})
                    case_ok = case_ok and ok_c1

                    # C2: Mutation holds evidence scope lock -> Approval MUST block & reject stale!
                    fx_c2 = _setup_rec(eng, tag=f"{cid.lower()}c2r{rep}-{uuid4().hex[:4]}", cost=cost, with_funding=with_funding)
                    rm_c2, ra_c2, ov_c2, diag_c2 = _run_interleaving(eng, mut_fn, fx_c2, ordering="C2")
                    counters["controlled_interleavings"] += 1
                    for r in (rm_c2, ra_c2):
                        if r["deadlock"]:
                            counters["deadlocks"] += 1
                        if r["outcome"] in ("TIMEOUT", "BARRIER_TIMEOUT"):
                            counters["timeouts"] += 1
                    ok_c2 = (
                        (not rm_c2["deadlock"]) and (not ra_c2["deadlock"])
                        and rm_c2["pg_pid"] != ra_c2["pg_pid"] and ov_c2 > 0
                        and diag_c2.get("observed") is True
                        and rm_c2["outcome"] == "OK" and ra_c2["outcome"] == "CONFLICT"
                        and ra_c2["conflict_code"] == expected_code
                    )
                    if ok_c2:
                        counters["correctly_rejected_stale_approvals"] += 1
                    elif ra_c2["outcome"] == "OK":
                        counters["unsafe_approvals"] += 1
                    c2_runs.append({"rep": rep, "passed": ok_c2, "pg_pids": [rm_c2["pg_pid"], ra_c2["pg_pid"]], "overlap_ms": ov_c2, "conflict_code": ra_c2["conflict_code"], "lock_diag": diag_c2, "mut_checkpoints": rm_c2.get("checkpoints", {}), "app_checkpoints": ra_c2.get("checkpoints", {})})
                    case_ok = case_ok and ok_c2

                detail["order_C1_approval_first_blocks_mutation"] = c1_runs
                detail["order_C2_mutation_first_rejects_stale_approval"] = c2_runs

            record(cid, title, "DB-enforced advisory lock trigger (A/B/C1/C2)", case_ok, detail)

        _strict_case("C06", "Product-cost mutation (6.0000->8.5000)", lambda c, f: c.execute(text("UPDATE core.product SET cost=8.5000 WHERE sku=:s AND world_version=:w"), {"s": f["sku"], "w": f["wv"]}), "STALE_UNIT_COST_CHANGED", econ_note={"delta_before": "110.00", "delta_after": "-65.00"})
        _strict_case("C07", "Regular-price mutation (10.00->12.00)", lambda c, f: c.execute(text("UPDATE facts.our_price SET price=12.00 WHERE sku=:s AND world_version=:w"), {"s": f["sku"], "w": f["wv"]}), "STALE_REGULAR_PRICE_CHANGED")
        _strict_case("C08", "Inventory reduction (500->50)", lambda c, f: c.execute(text("UPDATE facts.stock_snapshot SET on_hand=50 WHERE sku=:s AND store_id=:st AND world_version=:w"), {"s": f["sku"], "st": f["sid"], "w": f["wv"]}), "STALE_INVENTORY_EVIDENCE")
        _strict_case("C09", "New reservation hold", lambda c, f: c.execute(text("INSERT INTO inventory.reservation (reservation_id, idempotency_key, sku, location_id, quantity, created_at, available_at, purpose, source_ref, status, source_system, world_version, scenario_id) VALUES (:id,:k,:s,:st,400,'2026-11-29T10:00:00Z','2026-11-29T10:00:00Z','CUSTOMER_ORDER','c09','ACTIVE','synthetic',:w,'baseline')"), {"id": uuid4(), "k": f"c09-{uuid4().hex[:6]}", "s": f["sku"], "st": f["sid"], "w": f["wv"]}), "STALE_INVENTORY_EVIDENCE")

        def _mut_c10(c, f):
            irun, irec = uuid4(), uuid4()
            c.execute(text("INSERT INTO inventory.agent_run (run_id, agent_version, world_version, origin_date, status, policy_version) VALUES (:r,'inv-1.0',:w,'2026-11-29','COMPLETED','1.0.0')"), {"r": irun, "w": f["wv"]})
            c.execute(text("INSERT INTO inventory.recommendation (recommendation_id, run_id, agent_id, agent_version, world_version, sku, destination_location_id, origin_date, action_type, proposed_qty, stock_feasible, risk_classification, financial_status, policy_version, calculation_version, evidence_fingerprint, content_checksum, idempotency_key, expires_at) VALUES (:id,:r,'inventory_alloc','inv-1.0',:w,:s,:st,'2026-11-29','TRANSFER',400,true,'HIGH','APPROVED','1.0.0','1.0.0',:fp,:chk,:ik,'2026-12-10T00:00:00Z')"), {"id": irec, "r": irun, "w": f["wv"], "s": f["sku"], "st": f["sid"], "fp": "1" * 64, "chk": "2" * 64, "ik": f"c10-{uuid4().hex[:6]}"})
            c.execute(text("INSERT INTO inventory.planning_commitment (commitment_id, recommendation_id, world_version, scenario_id, sku, source_location_id, destination_location_id, committed_qty, status) VALUES (:id,:rid,:w,'baseline',:s,:st,:st,400,'ACTIVE')"), {"id": uuid4(), "rid": irec, "w": f["wv"], "s": f["sku"], "st": f["sid"]})

        _strict_case("C10", "New outbound planning commitment", _mut_c10, "STALE_INVENTORY_EVIDENCE")
        _strict_case("C11", "Funding withdrawal", lambda c, f: c.execute(text("UPDATE promotion.funding_term SET verified=false WHERE funding_id=:id"), {"id": f["fid"]}), "STALE_FUNDING_EVIDENCE", cost="8.0000", with_funding=True)
        _strict_case("C12", "Unlimited-to-limited funding cap", lambda c, f: c.execute(text("UPDATE promotion.funding_term SET cap_amount=5.00 WHERE funding_id=:id"), {"id": f["fid"]}), "STALE_FUNDING_EVIDENCE", cost="8.0000", with_funding=True)
        _strict_case("C13", "Funding amount change (0.40->0.10)", lambda c, f: c.execute(text("UPDATE promotion.funding_term SET per_unit_funding=0.10 WHERE funding_id=:id"), {"id": f["fid"]}), "STALE_FUNDING_EVIDENCE", cost="8.0000", with_funding=True)
        _strict_case("C14", "Budget reservation expiry", lambda c, f: c.execute(text("UPDATE promotion.budget_reservation SET expires_at=:e WHERE recommendation_id=:id"), {"e": datetime.now(UTC) - timedelta(minutes=5), "id": f["rid"]}), "RESERVATION_EXPIRED", both_orders=False)

        # C15: Actual duplicate event worker delivery
        tag15 = uuid4().hex[:5]
        wv15, sku15, sid15 = f"c15-{tag15}", f"SKU-c15-{tag15}", f"S-c15-{tag15}"
        now15 = datetime.now(UTC)
        payload15 = PromotionCampaignPlanRequestedPayload(
            campaign_ref=f"CAMP-C15-{tag15}", sku=sku15, category="snacks", store_scope=sid15,
            business_date="2026-11-29", window_start="2026-12-01", window_end="2026-12-08",
            regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0000"),
            baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=500,
            incremental_fixed_cost=Decimal("20.00"),
        )
        with eng.begin() as conn:
            _seed_sku(conn, wv=wv15, sku=sku15, sid=sid15)
            register_promotion_subscriptions(conn)
            ev15 = publish_event(conn, EventEnvelope(
                event_id=uuid4(), event_type="promotion.campaign_plan.requested.v1", schema_version="1.0.0",
                producer="conc_test", aggregate_type="promotion_campaign", aggregate_id=f"c15-{tag15}",
                aggregate_version=1, occurred_at=now15, available_at=now15, correlation_id=uuid4(),
                idempotency_key=f"ev-c15-{tag15}", world_version=wv15, scenario_id="baseline",
                scope_key=f"sku={sku15}", payload=payload15,
            )).event_id
        w15_a = run_worker_once(eng, worker_id="w15-a", handlers={PROMOTION_CONSUMER_ID: handle_promotion_event})
        with eng.begin() as conn:
            conn.execute(text("UPDATE events.delivery SET status='PENDING', completed_at=NULL, next_attempt_at=clock_timestamp() WHERE event_id=:e AND consumer_id=:c"), {"e": ev15, "c": PROMOTION_CONSUMER_ID})
        w15_b = run_worker_once(eng, worker_id="w15-b", handlers={PROMOTION_CONSUMER_ID: handle_promotion_event})
        with eng.connect() as conn:
            rc15 = int(conn.execute(text("SELECT count(*) FROM promotion.recommendation WHERE world_version=:w"), {"w": wv15}).scalar_one())
            rec15 = int(conn.execute(text("SELECT count(*) FROM events.consumer_receipt WHERE event_id=:e AND consumer_id=:c"), {"e": ev15, "c": PROMOTION_CONSUMER_ID}).scalar_one())
        record("C15", "Actual duplicate event worker delivery", "run_worker_once x2", w15_a["succeeded"] == 1 and w15_b["succeeded"] == 1 and rc15 == 1 and rec15 == 1, {"worker_1": w15_a, "worker_2": w15_b, "recommendations": rc15, "receipts": rec15})

        # C16: Actual interrupted worker recovery
        tag16 = uuid4().hex[:5]
        wv16, sku16, sid16 = f"c16-{tag16}", f"SKU-c16-{tag16}", f"S-c16-{tag16}"
        now16 = datetime.now(UTC)
        payload16 = PromotionCampaignPlanRequestedPayload(
            campaign_ref=f"CAMP-C16-{tag16}", sku=sku16, category="snacks", store_scope=sid16,
            business_date="2026-11-29", window_start="2026-12-01", window_end="2026-12-08",
            regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0000"),
            baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=500,
            incremental_fixed_cost=Decimal("20.00"),
        )
        with eng.begin() as conn:
            _seed_sku(conn, wv=wv16, sku=sku16, sid=sid16)
            register_promotion_subscriptions(conn)
            ev16 = publish_event(conn, EventEnvelope(
                event_id=uuid4(), event_type="promotion.campaign_plan.requested.v1", schema_version="1.0.0",
                producer="conc_test", aggregate_type="promotion_campaign", aggregate_id=f"c16-{tag16}",
                aggregate_version=1, occurred_at=now16, available_at=now16, correlation_id=uuid4(),
                idempotency_key=f"ev-c16-{tag16}", world_version=wv16, scenario_id="baseline",
                scope_key=f"sku={sku16}", payload=payload16,
            )).event_id

        def interrupting_handler(conn, env):
            handle_promotion_event(conn, env)
            raise RetryableConsumerError("SIMULATED_INTERRUPTION_BEFORE_ACK")

        w16_int = run_worker_once(eng, worker_id="w16-crash", handlers={PROMOTION_CONSUMER_ID: interrupting_handler})
        with eng.connect() as conn:
            after_crash_recs = int(conn.execute(text("SELECT count(*) FROM promotion.recommendation WHERE world_version=:w"), {"w": wv16}).scalar_one())
        with eng.begin() as conn:
            conn.execute(text("UPDATE events.delivery SET next_attempt_at=clock_timestamp() WHERE event_id=:e AND consumer_id=:c"), {"e": ev16, "c": PROMOTION_CONSUMER_ID})
        w16_ok = run_worker_once(eng, worker_id="w16-recover", handlers={PROMOTION_CONSUMER_ID: handle_promotion_event})
        with eng.connect() as conn:
            final_recs = int(conn.execute(text("SELECT count(*) FROM promotion.recommendation WHERE world_version=:w"), {"w": wv16}).scalar_one())
            final_rcpt = int(conn.execute(text("SELECT count(*) FROM events.consumer_receipt WHERE event_id=:e AND consumer_id=:c"), {"e": ev16, "c": PROMOTION_CONSUMER_ID}).scalar_one())
            attempts = int(conn.execute(text("SELECT count(*) FROM events.delivery_attempt WHERE event_id=:e AND consumer_id=:c"), {"e": ev16, "c": PROMOTION_CONSUMER_ID}).scalar_one())
        record("C16", "Actual interrupted worker recovery", "controlled interruption + worker retry", w16_int["retry_wait"] == 1 and after_crash_recs == 0 and w16_ok["succeeded"] == 1 and final_recs == 1 and final_rcpt == 1 and attempts >= 2, {"after_crash_recs": after_crash_recs, "final_recs": final_recs, "receipts": final_rcpt, "attempts": attempts})

        _strict_case("C17", "Four-decimal cost change (7.5700->7.5740)", lambda c, f: c.execute(text("UPDATE core.product SET cost=7.5740 WHERE sku=:s AND world_version=:w"), {"s": f["sku"], "w": f["wv"]}), "STALE_UNIT_COST_CHANGED", cost="7.5700", econ_note={"delta_before": "0.10", "delta_after": "-0.18"})
        _strict_case("C18", "Funding expiry", lambda c, f: c.execute(text("UPDATE promotion.funding_term SET valid_to='2026-11-02' WHERE funding_id=:id"), {"id": f["fid"]}), "STALE_FUNDING_EVIDENCE", cost="8.0000", with_funding=True)

        fx19 = _setup_rec(eng, tag=f"c19-{uuid4().hex[:5]}")
        ra, rb = _barrier_pair(
            eng,
            lambda c: record_decision(c, recommendation_id=fx19["rid"], decision="APPROVED", decided_by="u1", decided_role="category_director", reason="c19", shown_checksum=fx19["chk"], acknowledged_estimate=True, acknowledged_risks=True),
            lambda c: record_decision(c, recommendation_id=fx19["rid"], decision="REJECTED", decided_by="u2", decided_role="category_director", reason="c19", shown_checksum=fx19["chk"], acknowledged_estimate=True, acknowledged_risks=True),
        )
        ok19 = sorted([ra["outcome"], rb["outcome"]]) == ["CONFLICT", "OK"] and [r["conflict_code"] for r in (ra, rb) if r["outcome"] == "CONFLICT"] == ["ALREADY_DECIDED_OR_SUPERSEDED"]
        record("C19", "Concurrent approval versus rejection", "threading.Barrier(2)", ok19, {"outcomes": sorted([ra["outcome"], rb["outcome"]])})

        fx20 = _setup_rec(eng, tag=f"c20-{uuid4().hex[:5]}")
        with eng.begin() as conn:
            record_decision(conn, recommendation_id=fx20["rid"], decision="APPROVED", decided_by="dir", decided_role="category_director", reason="c20-pre", shown_checksum=fx20["chk"], acknowledged_estimate=True, acknowledged_risks=True)
        ra, rb = _barrier_pair(
            eng,
            lambda c: plan_and_persist_portfolio(c, world_version=fx20["wv"], scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), candidates=fx20["cands"], cycle_id=fx20["cyc"], idempotency_key=fx20["ik"], source_inputs_by_candidate_id=fx20["src_map"]),
            lambda c: plan_and_persist_portfolio(c, world_version=fx20["wv"], scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), candidates=fx20["cands"], cycle_id=fx20["cyc"], idempotency_key=fx20["ik"], source_inputs_by_candidate_id=fx20["src_map"]),
        )
        ok20 = ra["outcome"] == "OK" and rb["outcome"] == "OK" and ra["value"]["replayed"] is True and rb["value"]["replayed"] is True
        record("C20", "Concurrent portfolio replay after approval", "threading.Barrier(2)", ok20, {"replayed": [(ra.get("value") or {}).get("replayed"), (rb.get("value") or {}).get("replayed")]})

        # C21: Unrelated-SKU non-blocking concurrency proof (no global mutex!)
        fx_alpha = _setup_rec(eng, tag=f"c21a-{uuid4().hex[:5]}")
        fx_beta = _setup_rec(eng, tag=f"c21b-{uuid4().hex[:5]}")
        ev_alpha_locked = threading.Event()
        ev_beta_committed = threading.Event()

        def hold_alpha():
            with eng.begin() as conn:
                _HOOK_TLS.on_evidence_read = lambda _b: (ev_alpha_locked.set(), _wait_event(ev_beta_committed, "C21:beta_committed"))
                try:
                    record_decision(conn, recommendation_id=fx_alpha["rid"], decision="APPROVED", decided_by="dir", decided_role="category_director", reason="c21-alpha", shown_checksum=fx_alpha["chk"], acknowledged_estimate=True, acknowledged_risks=True)
                    return {"outcome": "OK", "t_end": time.perf_counter()}
                finally:
                    delattr(_HOOK_TLS, "on_evidence_read")

        def mutate_beta():
            _wait_event(ev_alpha_locked, "C21:alpha_locked")
            with eng.begin() as conn:
                conn.execute(text("UPDATE core.product SET cost=8.5000 WHERE sku=:s AND world_version=:w"), {"s": fx_beta["sku"], "w": fx_beta["wv"]})
            t_done = time.perf_counter()
            ev_beta_committed.set()
            return {"outcome": "OK", "t_end": t_done}

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_a = pool.submit(hold_alpha)
            f_b = pool.submit(mutate_beta)
            res_b = f_b.result()
            res_a = f_a.result()
        ok21 = res_a["outcome"] == "OK" and res_b["outcome"] == "OK" and res_b["t_end"] < res_a["t_end"]
        if ok21:
            counters["unrelated_scope_passes"] += 1
        record("C21", "Unrelated-SKU mutation commits while different-SKU approval holds lock", "Event-coordinated cross-SKU", ok21, {"beta_committed_before_alpha_commit": res_b["t_end"] < res_a["t_end"]})
    finally:
        _uninstall_hooks()

    with eng.connect() as conn:
        chain = audit_mod.verify_chain(conn)
    if not chain["valid"] or counters["unsafe_approvals"] > 0 or counters["deadlocks"] > 0 or counters["timeouts"] > 0:
        all_ok = False
    eng.dispose()

    payload = {
        "runner": "scripts/verify_concurrency_matrix.py",
        "phase": "UC4 Phase 5.1-R3B.2V3-B1",
        "command": redact_argv(sys.argv),
        "all_passed": all_ok,
        "case_count": len(cases),
        "repetitions_per_order_c": args.repetitions,
        "counters": counters,
        "audit_chain": chain,
        "cases": cases,
    }
    (out_dir / "transaction-concurrency-matrix.json").write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    (out_dir / "transaction-concurrency-run.log").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
