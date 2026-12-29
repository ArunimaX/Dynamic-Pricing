"""Permanent OBS-01, OBS-02, OBS-03 carry-forward transaction matrix runner (UC4 Phase 5.1-R3B.3, T01-T18).

Exercises:
- OBS-01 (T01-T06): Authoritative core.store membership & ALL-store inventory coverage protection.
- OBS-02 (T07-T13): promotion.planning_cycle lifecycle, FOR UPDATE locking, scope/currency mismatch,
  no silent default ceiling fallback, and competing shared-budget approvals.
- OBS-03 (T14-T18): Concurrent reservation expiry, deadlock-free bulk expiration, opposing multi-SKU
  update order, single-row SKU-changing update protecting old & new SKU, unrelated SKU concurrency.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import threading
import time
from uuid import UUID, uuid4

from sqlalchemy import text

from infra.db import get_engine
from infra.inventory_store import lock_skus
from infra.promotion_portfolio import create_planning_cycle, plan_and_persist_portfolio
import infra.promotion_store as promo_store_mod
from infra.promotion_store import PromotionConflictError, expire_stale_reservations, record_decision
from scripts.plan_promotions import _build_candidates_from_db
from scripts.redaction import redact_argv

_HOOK_TLS = threading.local()
_ORIG_LOCK_SKUS = promo_store_mod.lock_skus


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _wait_ev(ev: threading.Event, label: str, timeout: float = 10.0) -> None:
    if not ev.wait(timeout=timeout):
        raise TimeoutError(f"EVENT_WAIT_TIMEOUT:{label}")


def _wait_blocker(eng, *, waiter_pid: int, blocker_pid: int, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    with eng.connect() as c:
        while time.monotonic() < deadline:
            r = c.execute(text("""
                SELECT wait_event_type, wait_event, pg_blocking_pids(pid) AS blockers
                FROM pg_stat_activity WHERE pid = :w
            """), {"w": waiter_pid}).mappings().first()
            if r and r["wait_event_type"] == "Lock" and blocker_pid in (r["blockers"] or []):
                return {"observed": True, "waiter_pid": waiter_pid, "blocker_pid": blocker_pid, "wait_event": r["wait_event"], "observed_at": _now_iso()}
            threading.Event().wait(0.005)
    raise TimeoutError(f"PG_LOCK_NOT_OBSERVED waiter={waiter_pid} blocker={blocker_pid}")


def _seed_store(conn, *, wv: str, sid: str) -> None:
    conn.execute(text("INSERT INTO core.store (store_id,name,region,format,source,world_version) VALUES (:s,:s,'SOUTH','SUPERMARKET','tmat',:w) ON CONFLICT DO NOTHING"), {"s": sid, "w": wv})
    conn.execute(text("INSERT INTO inventory.location (location_id,name,location_type,region,store_id,is_active,source,world_version,scenario_id) VALUES (:s,:s,'STORE','SOUTH',:s,true,'tmat',:w,'baseline') ON CONFLICT DO NOTHING"), {"s": sid, "w": wv})


def _seed_sku(conn, *, wv: str, sku: str, sid: str, cost: str = "6.0000", price: str = "10.00", on_hand: int = 500) -> None:
    _seed_store(conn, wv=wv, sid=sid)
    conn.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES (:sku,:sku,'snacks','NATIONAL',1,'kg',:c,'GBP',false,'tmat',:w) ON CONFLICT DO NOTHING"), {"sku": sku, "c": Decimal(cost), "w": wv})
    conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',:p,'tmat',:w) ON CONFLICT DO NOTHING"), {"sku": sku, "p": Decimal(price), "w": wv})
    conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',:oh,'tmat',:w) ON CONFLICT DO NOTHING"), {"sku": sku, "s": sid, "oh": on_hand, "w": wv})


def _make_rec(eng, *, tag: str, store_scope: str | None = None, budget: str = "500.00", fixed_cost: str = "20.00", cost: str = "6.0000", wv: str | None = None, cyc: str | None = None) -> dict:
    wv = wv or f"tx-{tag}"
    sku = f"SKU-{tag}"
    sid = f"S-{tag}"
    cyc = cyc or f"CYC-{tag}"
    scope = store_scope or sid
    with eng.begin() as conn:
        _seed_sku(conn, wv=wv, sku=sku, sid=sid, cost=cost)
        create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id="baseline", category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal(budget))
        smap = {}
        cands = _build_candidates_from_db(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), specs=[{"candidate_id": f"C-{tag}", "sku": sku, "store_scope": scope, "window_start": "2026-12-01", "window_end": "2026-12-08", "promo_price": "9.00", "baseline_fulfilled_units": 80, "expected_demand_units": 150, "incremental_fixed_cost": fixed_cost}], source_inputs_out=smap)
        p = plan_and_persist_portfolio(conn, world_version=wv, scenario_id="baseline", category="snacks", business_date=date(2026, 11, 29), knowledge_cutoff=datetime(2026, 11, 29, 12, 0, tzinfo=UTC), candidates=cands, cycle_id=cyc, idempotency_key=f"ik-{tag}", source_inputs_by_candidate_id=smap)
        rid = UUID(p["recommendation_ids"][f"C-{tag}"])
        chk = conn.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid}).scalar_one()
    return {"wv": wv, "sku": sku, "sid": sid, "cyc": cyc, "rid": rid, "chk": chk}


def _approve(conn, fx: dict, reason: str = "tx-test"):
    return record_decision(conn, recommendation_id=fx["rid"], decision="APPROVED", decided_by="tx.dir", decided_role="category_director", reason=reason, shown_checksum=fx["chk"], acknowledged_estimate=True, acknowledged_risks=True)


def run_carry_forward_matrix(db_url: str, out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    eng = get_engine(db_url)
    cases: list[dict] = []
    logs: list[str] = []

    def rec(tid: str, obs: str, title: str, ok: bool, detail: dict) -> None:
        cases.append({"case_id": tid, "observation": obs, "title": title, "status": "PASS" if ok else "FAIL", **detail})
        line = f"[{tid}] ({obs}) {title}: {'PASS' if ok else 'FAIL'}"
        print(line)
        logs.append(line)

    # Install lightweight TLS hook around load_promotion_evidence for T03/T04/T09/T10/T18
    import agents.promotion.data as pdata
    orig_load = pdata.load_promotion_evidence

    def _hooked_load(*args, **kwargs):
        b = orig_load(*args, **kwargs)
        cb = getattr(_HOOK_TLS, "on_read", None)
        if cb:
            cb(b)
        return b

    pdata.load_promotion_evidence = _hooked_load
    try:
        # ---------- OBS-01: Authoritative store membership & ALL-store coverage ----------
        # T01: Existing ALL-store recommendation with complete stock approves cleanly
        t01 = _make_rec(eng, tag=f"t01-{uuid4().hex[:5]}", store_scope="ALL")
        with eng.begin() as c:
            res01 = _approve(c, t01, "T01 complete ALL-store")
        rec("T01", "OBS-01", "ALL-store recommendation with complete stock approves", res01["status"] == "APPROVED", {"decision_status": res01["status"]})

        # T02: New store added before approval without stock evidence -> STALE_INVENTORY_EVIDENCE
        t02 = _make_rec(eng, tag=f"t02-{uuid4().hex[:5]}", store_scope="ALL")
        with eng.begin() as c:
            _seed_store(c, wv=t02["wv"], sid=f"S-NEW-{uuid4().hex[:4]}")
        try:
            with eng.begin() as c:
                _approve(c, t02, "T02 missing new store stock")
            rec("T02", "OBS-01", "New store without stock blocks ALL-store approval", False, {"error": "NO_ERROR"})
        except PromotionConflictError as exc:
            rec("T02", "OBS-01", "New store without stock blocks ALL-store approval", exc.code == "STALE_INVENTORY_EVIDENCE", {"code": exc.code})

        # T03: Store insertion DURING ALL-store approval blocks on store_world advisory lock!
        t03 = _make_rec(eng, tag=f"t03-{uuid4().hex[:5]}", store_scope="ALL")
        ev_read, ev_ins_go, ev_rel = threading.Event(), threading.Event(), threading.Event()
        pids3: dict[str, int] = {}
        diag3: dict = {}

        def _t03_app():
            with eng.begin() as c:
                pids3["app"] = int(c.execute(text("SELECT pg_backend_pid()")).scalar_one())
                _HOOK_TLS.on_read = lambda _b: (ev_read.set(), _wait_ev(ev_rel, "t03:rel"))
                try:
                    _approve(c, t03, "T03 hold ALL-store lock")
                    return {"outcome": "OK", "t_end": time.perf_counter(), "pid": pids3["app"]}
                finally:
                    delattr(_HOOK_TLS, "on_read")

        def _t03_ins():
            with eng.begin() as c:
                pids3["mut"] = int(c.execute(text("SELECT pg_backend_pid()")).scalar_one())
                _wait_ev(ev_read, "t03:read")
                ev_ins_go.set()
                _seed_store(c, wv=t03["wv"], sid=f"S-T03N-{uuid4().hex[:4]}")
                return {"outcome": "OK", "t_end": time.perf_counter(), "pid": pids3["mut"]}

        def _t03_obs():
            _wait_ev(ev_ins_go, "t03:go")
            diag3.update(_wait_blocker(eng, waiter_pid=pids3["mut"], blocker_pid=pids3["app"]))
            ev_rel.set()

        with ThreadPoolExecutor(max_workers=3) as pool:
            fa = pool.submit(_t03_app); fm = pool.submit(_t03_ins); fo = pool.submit(_t03_obs)
            ra3, rm3 = fa.result(), fm.result(); fo.result()
        rec("T03", "OBS-01", "Store insertion during ALL-store approval blocks until commit", diag3.get("observed") is True and ra3["t_end"] < rm3["t_end"], {"lock_diag": diag3, "pg_pids": pids3})

        # T04: Store removal / world-scope change during ALL-store approval blocks on store_world lock!
        t04 = _make_rec(eng, tag=f"t04-{uuid4().hex[:5]}", store_scope="ALL")
        ev_read4, ev_go4, ev_rel4 = threading.Event(), threading.Event(), threading.Event()
        pids4: dict[str, int] = {}; diag4: dict = {}

        def _t04_app():
            with eng.begin() as c:
                pids4["app"] = int(c.execute(text("SELECT pg_backend_pid()")).scalar_one())
                _HOOK_TLS.on_read = lambda _b: (ev_read4.set(), _wait_ev(ev_rel4, "t04:rel"))
                try:
                    _approve(c, t04, "T04 hold ALL-store lock")
                    return {"outcome": "OK", "t_end": time.perf_counter()}
                finally:
                    delattr(_HOOK_TLS, "on_read")

        def _t04_mut():
            with eng.begin() as c:
                pids4["mut"] = int(c.execute(text("SELECT pg_backend_pid()")).scalar_one())
                _wait_ev(ev_read4, "t04:read")
                ev_go4.set()
                c.execute(text("UPDATE core.store SET world_version=:nw WHERE store_id=:s"), {"nw": t04["wv"] + "-mv", "s": t04["sid"]})
                return {"outcome": "OK", "t_end": time.perf_counter()}

        def _t04_obs():
            _wait_ev(ev_go4, "t04:go")
            diag4.update(_wait_blocker(eng, waiter_pid=pids4["mut"], blocker_pid=pids4["app"]))
            ev_rel4.set()

        with ThreadPoolExecutor(max_workers=3) as pool:
            fa = pool.submit(_t04_app); fm = pool.submit(_t04_mut); fo = pool.submit(_t04_obs)
            ra4, rm4 = fa.result(), fm.result(); fo.result()
        rec("T04", "OBS-01", "Store world_version change during ALL-store approval blocks until commit", diag4.get("observed") is True and ra4["t_end"] < rm4["t_end"], {"lock_diag": diag4, "pg_pids": pids4})

        # T05: Explicit store-scoped approval with missing location -> STALE_INVENTORY_EVIDENCE
        t05 = _make_rec(eng, tag=f"t05-{uuid4().hex[:5]}")
        with eng.begin() as c:
            c.execute(text("UPDATE core.store SET world_version=:nw WHERE store_id=:s"), {"nw": t05["wv"] + "-moved", "s": t05["sid"]})
        try:
            with eng.begin() as c:
                _approve(c, t05, "T05 missing location")
            rec("T05", "OBS-01", "Missing store location blocks approval", False, {"error": "NO_ERROR"})
        except PromotionConflictError as exc:
            rec("T05", "OBS-01", "Missing store location blocks approval", exc.code == "STALE_INVENTORY_EVIDENCE", {"code": exc.code})

        # T06: Unrelated world store insertion commits while ALL-store approval holds lock!
        t06 = _make_rec(eng, tag=f"t06-{uuid4().hex[:5]}", store_scope="ALL")
        ev_r6, ev_d6 = threading.Event(), threading.Event()

        def _t06_app():
            with eng.begin() as c:
                _HOOK_TLS.on_read = lambda _b: (ev_r6.set(), _wait_ev(ev_d6, "t06:done"))
                try:
                    _approve(c, t06, "T06 unrelated world")
                    return time.perf_counter()
                finally:
                    delattr(_HOOK_TLS, "on_read")

        def _t06_other():
            _wait_ev(ev_r6, "t06:read")
            with eng.begin() as c:
                _seed_store(c, wv=f"other-world-{uuid4().hex[:4]}", sid=f"S-OTH-{uuid4().hex[:4]}")
            t = time.perf_counter()
            ev_d6.set()
            return t

        with ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(_t06_app); fo = pool.submit(_t06_other)
            to6, ta6 = fo.result(), fa.result()
        rec("T06", "OBS-01", "Unrelated world store insert commits concurrently with ALL-store approval", to6 < ta6, {"other_committed_first": to6 < ta6})

        # ---------- OBS-02: Planning-cycle lifecycle & shared budget ----------
        # T07: Closed cycle before approval -> CYCLE_CLOSED
        t07 = _make_rec(eng, tag=f"t07-{uuid4().hex[:5]}")
        with eng.begin() as c:
            c.execute(text("UPDATE promotion.planning_cycle SET status='CLOSED' WHERE cycle_id=:c"), {"c": t07["cyc"]})
        try:
            with eng.begin() as c:
                _approve(c, t07, "T07 closed cycle")
            rec("T07", "OBS-02", "Closed planning cycle blocks approval", False, {"error": "NO_ERROR"})
        except PromotionConflictError as exc:
            rec("T07", "OBS-02", "Closed planning cycle blocks approval", exc.code == "CYCLE_CLOSED", {"code": exc.code})

        # T08: Cycle budget reduced below pending exposure -> CATEGORY_BUDGET_EXCEEDED
        t08 = _make_rec(eng, tag=f"t08-{uuid4().hex[:5]}")
        with eng.begin() as c:
            c.execute(text("UPDATE promotion.planning_cycle SET budget_limit=10.00 WHERE cycle_id=:c"), {"c": t08["cyc"]})
        try:
            with eng.begin() as c:
                _approve(c, t08, "T08 reduced budget")
            rec("T08", "OBS-02", "Reduced cycle budget blocks approval", False, {"error": "NO_ERROR"})
        except PromotionConflictError as exc:
            rec("T08", "OBS-02", "Reduced cycle budget blocks approval", exc.code == "CATEGORY_BUDGET_EXCEEDED", {"code": exc.code})

        # T09: Concurrent cycle closure during approval blocks on planning_cycle FOR UPDATE (via hook after read!)
        t09 = _make_rec(eng, tag=f"t09-{uuid4().hex[:5]}")
        ev_c9, ev_g9, ev_r9 = threading.Event(), threading.Event(), threading.Event()
        pids9: dict[str, int] = {}; diag9: dict = {}

        def _t09_app():
            with eng.begin() as c:
                pids9["app"] = int(c.execute(text("SELECT pg_backend_pid()")).scalar_one())
                # Cycle FOR UPDATE is acquired inside record_decision; hold open via post-audit hook before commit!
                orig_aud = promo_store_mod.audit_mod.append
                def _wrap_aud(conn, *a, **kw):
                    r = orig_aud(conn, *a, **kw)
                    ev_c9.set()
                    _wait_ev(ev_r9, "t09:rel")
                    return r
                promo_store_mod.audit_mod.append = _wrap_aud
                try:
                    _approve(c, t09, "T09 concurrent close")
                    return time.perf_counter()
                finally:
                    promo_store_mod.audit_mod.append = orig_aud

        def _t09_close():
            with eng.begin() as c:
                pids9["mut"] = int(c.execute(text("SELECT pg_backend_pid()")).scalar_one())
                _wait_ev(ev_c9, "t09:locked")
                ev_g9.set()
                c.execute(text("UPDATE promotion.planning_cycle SET status='CLOSED' WHERE cycle_id=:c"), {"c": t09["cyc"]})
                return time.perf_counter()

        def _t09_obs():
            _wait_ev(ev_g9, "t09:go")
            diag9.update(_wait_blocker(eng, waiter_pid=pids9["mut"], blocker_pid=pids9["app"]))
            ev_r9.set()

        with ThreadPoolExecutor(max_workers=3) as pool:
            fa = pool.submit(_t09_app); fm = pool.submit(_t09_close); fo = pool.submit(_t09_obs)
            ta9, tm9 = fa.result(), fm.result(); fo.result()
        rec("T09", "OBS-02", "Concurrent cycle closure blocks on planning_cycle FOR UPDATE", diag9.get("observed") is True and ta9 < tm9, {"lock_diag": diag9})

        # T10: Concurrent budget reduction during approval blocks on planning_cycle FOR UPDATE!
        t10 = _make_rec(eng, tag=f"t10-{uuid4().hex[:5]}")
        ev_c10, ev_g10, ev_r10 = threading.Event(), threading.Event(), threading.Event()
        pids10: dict[str, int] = {}; diag10: dict = {}

        def _t10_app():
            with eng.begin() as c:
                pids10["app"] = int(c.execute(text("SELECT pg_backend_pid()")).scalar_one())
                orig_aud = promo_store_mod.audit_mod.append
                def _wrap_aud(conn, *a, **kw):
                    r = orig_aud(conn, *a, **kw)
                    ev_c10.set()
                    _wait_ev(ev_r10, "t10:rel")
                    return r
                promo_store_mod.audit_mod.append = _wrap_aud
                try:
                    _approve(c, t10, "T10 concurrent budget cut")
                    return time.perf_counter()
                finally:
                    promo_store_mod.audit_mod.append = orig_aud

        def _t10_cut():
            with eng.begin() as c:
                pids10["mut"] = int(c.execute(text("SELECT pg_backend_pid()")).scalar_one())
                _wait_ev(ev_c10, "t10:locked")
                ev_g10.set()
                c.execute(text("UPDATE promotion.planning_cycle SET budget_limit=10.00 WHERE cycle_id=:c"), {"c": t10["cyc"]})
                return time.perf_counter()

        def _t10_obs():
            _wait_ev(ev_g10, "t10:go")
            diag10.update(_wait_blocker(eng, waiter_pid=pids10["mut"], blocker_pid=pids10["app"]))
            ev_r10.set()

        with ThreadPoolExecutor(max_workers=3) as pool:
            fa = pool.submit(_t10_app); fm = pool.submit(_t10_cut); fo = pool.submit(_t10_obs)
            ta10, tm10 = fa.result(), fm.result(); fo.result()
        rec("T10", "OBS-02", "Concurrent budget reduction blocks on planning_cycle FOR UPDATE", diag10.get("observed") is True and ta10 < tm10, {"lock_diag": diag10})

        # T11: Two different SKU approvals competing for the same cycle budget (limit 500, each 300)
        tag11 = uuid4().hex[:5]
        wv11, cyc11 = f"t11-{tag11}", f"CYC-T11-{tag11}"
        f11a = _make_rec(eng, tag=f"t11a-{tag11}", wv=wv11, cyc=cyc11, cost="5.0000", fixed_cost="150.00", budget="500.00")
        f11b = _make_rec(eng, tag=f"t11b-{tag11}", wv=wv11, cyc=cyc11, cost="5.0000", fixed_cost="150.00", budget="500.00")
        bar11 = threading.Barrier(2)

        def _try_app(fx):
            bar11.wait(timeout=10)
            try:
                with eng.begin() as c:
                    _approve(c, fx, "T11 compete")
                return "OK", None
            except PromotionConflictError as exc:
                return "CONFLICT", exc.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            r11a, r11b = list(pool.map(_try_app, (f11a, f11b)))
        rec("T11", "OBS-02", "Two different SKU approvals competing for same cycle budget yield 1 OK / 1 BUDGET_EXCEEDED", sorted([r11a[0], r11b[0]]) == ["CONFLICT", "OK"] and "CATEGORY_BUDGET_EXCEEDED" in [r11a[1], r11b[1]], {"outcomes": [r11a, r11b]})

        # T12: Cycle currency mismatch -> CYCLE_CURRENCY_MISMATCH
        t12 = _make_rec(eng, tag=f"t12-{uuid4().hex[:5]}")
        with eng.begin() as c:
            c.execute(text("UPDATE promotion.planning_cycle SET currency='USD' WHERE cycle_id=:c"), {"c": t12["cyc"]})
        try:
            with eng.begin() as c:
                _approve(c, t12, "T12 currency mismatch")
            rec("T12", "OBS-02", "Cycle currency mismatch blocks approval", False, {"error": "NO_ERROR"})
        except PromotionConflictError as exc:
            rec("T12", "OBS-02", "Cycle currency mismatch blocks approval", exc.code == "CYCLE_CURRENCY_MISMATCH", {"code": exc.code})

        # T13: REAL concurrent second approval blocks on shared planning_cycle FOR UPDATE while first updates exposure
        tag13 = uuid4().hex[:5]
        wv13, cyc13 = f"t13-{tag13}", f"CYC-T13-{tag13}"
        f13a = _make_rec(eng, tag=f"t13a-{tag13}", wv=wv13, cyc=cyc13, cost="5.0000", fixed_cost="150.00", budget="500.00")
        f13b = _make_rec(eng, tag=f"t13b-{tag13}", wv=wv13, cyc=cyc13, cost="5.0000", fixed_cost="150.00", budget="500.00")
        ev_h13, ev_g13, ev_r13 = threading.Event(), threading.Event(), threading.Event()
        pids13: dict[str, int] = {}; diag13: dict = {}

        def _t13_first():
            with eng.begin() as c:
                pids13["first"] = int(c.execute(text("SELECT pg_backend_pid()")).scalar_one())
                _HOOK_TLS.on_read = lambda _b: (ev_h13.set(), _wait_ev(ev_r13, "t13:rel"))
                try:
                    _approve(c, f13a, "T13 first concurrent approval")
                    return "OK", time.perf_counter()
                finally:
                    delattr(_HOOK_TLS, "on_read")

        def _t13_second():
            with eng.begin() as c:
                pids13["second"] = int(c.execute(text("SELECT pg_backend_pid()")).scalar_one())
                _wait_ev(ev_h13, "t13:first_holding")
                ev_g13.set()
                try:
                    _approve(c, f13b, "T13 second blocked on cycle")
                    return "OK", None
                except PromotionConflictError as exc:
                    return "CONFLICT", exc.code

        def _t13_obs():
            _wait_ev(ev_g13, "t13:go")
            diag13.update(_wait_blocker(eng, waiter_pid=pids13["second"], blocker_pid=pids13["first"]))
            ev_r13.set()

        with ThreadPoolExecutor(max_workers=3) as pool:
            fa13 = pool.submit(_t13_first); fb13 = pool.submit(_t13_second); fo13 = pool.submit(_t13_obs)
            r13a, r13b = fa13.result(), fb13.result(); fo13.result()
        rec("T13", "OBS-02", "Concurrent shared-cycle approval blocks and rejects second on updated exposure", diag13.get("observed") is True and r13a[0] == "OK" and r13b == ("CONFLICT", "CATEGORY_BUDGET_EXCEEDED"), {"lock_diag": diag13, "first": r13a[0], "second": list(r13b), "pg_pids": pids13})

        # ---------- OBS-03: Reservation expiry & multi-SKU locking ----------
        # T14: REAL production expire_stale_reservations() concurrent with approval of SAME genuinely due reservation
        import psycopg as _psycopg_t14
        from sqlalchemy.exc import OperationalError as _OpErr_t14

        t14 = _make_rec(eng, tag=f"t14-{uuid4().hex[:5]}")
        # Sub-case (b): production expire_stale_reservations() runs FIRST on a genuinely due PENDING reservation -> expires it & approval rejects RESERVATION_EXPIRED!
        t14b = _make_rec(eng, tag=f"t14b-{uuid4().hex[:5]}")
        # Sub-case (c): unlocked genuinely due POSITIVE CONTROL reservation that MUST be expired by the exact same concurrent expire_stale_reservations() call!
        t14c = _make_rec(eng, tag=f"t14c-{uuid4().hex[:5]}")
        with eng.begin() as c:
            c.execute(text("UPDATE promotion.budget_reservation SET expires_at=clock_timestamp() - interval '5 seconds' WHERE recommendation_id=:id"), {"id": t14b["rid"]})
        with eng.begin() as c:
            exp_first_cnt = expire_stale_reservations(c)
        try:
            with eng.begin() as c:
                _approve(c, t14b, "T14b should reject expired")
            t14b_code = "NO_ERROR"
        except PromotionConflictError as exc:
            t14b_code = exc.code

        # Sub-case (a): Set t14 imminent expiration (~1.2s in the future) so approval passes line 486 legitimately,
        # acquires FOR UPDATE locks on (r, b), pauses at on_read until PG clock_timestamp() >= t14.expires_at,
        # THEN expiry transaction starts with tx_now >= t14.expires_at and calls expire_stale_reservations().
        # Make t14c (unlocked positive control) due NOW, strictly AFTER the t14b expiry-first call!
        with eng.begin() as c:
            c.execute(text("UPDATE promotion.budget_reservation SET expires_at=clock_timestamp() - interval '30 seconds' WHERE recommendation_id=:id"), {"id": t14c["rid"]})
            t14_target_exp = c.execute(
                text("UPDATE promotion.budget_reservation SET expires_at=clock_timestamp() + interval '1200 milliseconds' WHERE recommendation_id=:id RETURNING expires_at"),
                {"id": t14["rid"]},
            ).scalar_one()
            t14_target_res_id = str(c.execute(
                text("SELECT reservation_id FROM promotion.budget_reservation WHERE recommendation_id=:id"),
                {"id": t14["rid"]},
            ).scalar_one())
            t14c_exp = c.execute(
                text("SELECT expires_at FROM promotion.budget_reservation WHERE recommendation_id=:id"),
                {"id": t14c["rid"]},
            ).scalar_one()

        ev_h14, ev_due14, ev_r14 = threading.Event(), threading.Event(), threading.Event()
        pids14: dict[str, int] = {}
        diag14: dict = {"target_recommendation_id": str(t14["rid"]), "target_reservation_id": t14_target_res_id, "target_expires_at": str(t14_target_exp), "control_recommendation_id": str(t14c["rid"]), "control_expires_at": str(t14c_exp)}

        def _t14_app():
            with eng.begin() as c:
                pids14["app"] = int(c.execute(text("SELECT pg_backend_pid()")).scalar_one())
                diag14["app_tx_now"] = str(c.execute(text("SELECT now()")).scalar_one())
                diag14["app_clock_at_start"] = str(c.execute(text("SELECT clock_timestamp()")).scalar_one())
                def _on_read(_b):
                    ev_h14.set()
                    _wait_ev(ev_r14, "t14:rel", timeout=15.0)
                _HOOK_TLS.on_read = _on_read
                try:
                    res = _approve(c, t14, "T14 concurrent vs production expire_stale_reservations")
                    diag14["app_clock_at_commit_req"] = str(c.execute(text("SELECT clock_timestamp()")).scalar_one())
                    return res["status"]
                finally:
                    delattr(_HOOK_TLS, "on_read")

        def _t14_wait_due_and_probe():
            _wait_ev(ev_h14, "t14:app_holding", timeout=10.0)
            # Poll PG clock_timestamp() until target reservation is genuinely due (bounded deadline)
            deadline = time.monotonic() + 8.0
            with eng.connect() as c:
                pids14["probe"] = int(c.execute(text("SELECT pg_backend_pid()")).scalar_one())
                while True:
                    clk = c.execute(text("SELECT clock_timestamp()")).scalar_one()
                    if clk >= t14_target_exp + timedelta(milliseconds=80):
                        diag14["probe_clock_when_due"] = str(clk)
                        diag14["target_due_confirmed_by_probe"] = True
                        break
                    if time.monotonic() > deadline:
                        diag14["target_due_confirmed_by_probe"] = False
                        raise TimeoutError(f"target reservation {t14['rid']} did not become due before deadline (clk={clk}, exp={t14_target_exp})")
                    threading.Event().wait(0.05)
            # Prove target row is actively FOR UPDATE locked by approval using NOWAIT probe (55P03)
            try:
                with eng.begin() as cp:
                    cp.execute(text("SELECT 1 FROM promotion.budget_reservation WHERE recommendation_id=:id FOR UPDATE NOWAIT"), {"id": t14["rid"]})
                diag14["nowait_lock_blocked"] = False
                diag14["nowait_sqlstate"] = "NO_ERROR"
            except _OpErr_t14 as oe:
                orig = oe.orig
                sqlstate = getattr(orig, "sqlstate", None)
                diag14["nowait_lock_blocked"] = (isinstance(orig, _psycopg_t14.errors.LockNotAvailable) or sqlstate == "55P03")
                diag14["nowait_sqlstate"] = sqlstate
            # Capture pg_locks evidence for approval backend PID
            with eng.connect() as cl:
                lrows = cl.execute(
                    text("SELECT locktype, mode, granted FROM pg_locks WHERE pid=:p AND relation='promotion.budget_reservation'::regclass"),
                    {"p": pids14["app"]},
                ).mappings().all()
                diag14["app_pg_locks_on_budget_reservation"] = [dict(r) for r in lrows]
            ev_due14.set()

        def _t14_expire():
            try:
                _wait_ev(ev_due14, "t14:due_and_probed", timeout=12.0)
                with eng.begin() as c:
                    pids14["exp"] = int(c.execute(text("SELECT pg_backend_pid()")).scalar_one())
                    exp_tx_now = c.execute(text("SELECT now()")).scalar_one()
                    diag14["exp_tx_now"] = str(exp_tx_now)
                    diag14["exp_target_is_due_under_tx_now"] = bool(exp_tx_now >= t14_target_exp)
                    diag14["exp_control_is_due_under_tx_now"] = bool(exp_tx_now >= t14c_exp)
                    cnt = expire_stale_reservations(c)
                    diag14["concurrent_expired_rows_raw"] = cnt
                    return cnt
            finally:
                ev_r14.set()

        with ThreadPoolExecutor(max_workers=3) as pool:
            fa14 = pool.submit(_t14_app)
            fp14 = pool.submit(_t14_wait_due_and_probe)
            fe14 = pool.submit(_t14_expire)
            fp14.result()
            r14_exp_rows = fe14.result()
            r14_app = fa14.result()

        # Post-approval check: target is unlocked AND strictly past expires_at; expire_stale_reservations() MUST still skip it!
        with eng.begin() as c:
            post_now = c.execute(text("SELECT now()")).scalar_one()
            diag14["post_approval_tx_now"] = str(post_now)
            diag14["post_approval_target_past_expires_at"] = bool(post_now >= t14_target_exp)
            post_app_exp_rows = expire_stale_reservations(c)
        with eng.connect() as c:
            res_st14 = str(c.execute(text("SELECT status FROM promotion.budget_reservation WHERE recommendation_id=:id"), {"id": t14["rid"]}).scalar_one())
            res_st14b = str(c.execute(text("SELECT status FROM promotion.budget_reservation WHERE recommendation_id=:id"), {"id": t14b["rid"]}).scalar_one())
            res_st14c = str(c.execute(text("SELECT status FROM promotion.budget_reservation WHERE recommendation_id=:id"), {"id": t14c["rid"]}).scalar_one())
            rec_st14 = str(c.execute(text("SELECT status FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": t14["rid"]}).scalar_one())
        diag14["skip_locked_ran_cleanly"] = bool(
            diag14.get("target_due_confirmed_by_probe")
            and diag14.get("nowait_lock_blocked")
            and diag14.get("exp_target_is_due_under_tx_now")
            and diag14.get("exp_control_is_due_under_tx_now")
            and r14_exp_rows == 1
            and res_st14c == "EXPIRED"
            and res_st14 == "RESERVED"
        )
        t14_ok = (
            r14_app == "APPROVED"
            and rec_st14 == "APPROVED"
            and diag14["skip_locked_ran_cleanly"]
            and diag14.get("post_approval_target_past_expires_at") is True
            and post_app_exp_rows == 0
            and res_st14 == "RESERVED"
            and exp_first_cnt >= 1
            and t14b_code == "RESERVATION_EXPIRED"
            and res_st14b == "EXPIRED"
        )
        t14_evidence = {
            "phase": "UC4 Phase 5.1-R3B.4V",
            "case_id": "T14",
            "all_passed": t14_ok,
            "pg_pids": pids14,
            "lock_and_due_diagnostics": diag14,
            "approval_status": r14_app,
            "final_target_rec_status": rec_st14,
            "final_target_reservation_status": res_st14,
            "concurrent_expired_rows": r14_exp_rows,
            "unlocked_positive_control_status": res_st14c,
            "post_approval_expired_rows": post_app_exp_rows,
            "expiry_first_count": exp_first_cnt,
            "expiry_first_approval_code": t14b_code,
            "expiry_first_res_status": res_st14b,
        }
        (out_dir / "t14-production-expiry-evidence.json").write_text(json.dumps(t14_evidence, indent=2, default=str), encoding="utf-8")
        rec("T14", "OBS-03", "Production expire_stale_reservations() skips genuinely due FOR-UPDATE-locked target while expiring unlocked due control & protecting APPROVED row", t14_ok, t14_evidence)

        # T15: Bulk expiration (SKIP LOCKED) with TWO active approvals holding locks + TWO unlocked expired rows
        t15a1 = _make_rec(eng, tag=f"t15a1-{uuid4().hex[:5]}")
        t15a2 = _make_rec(eng, tag=f"t15a2-{uuid4().hex[:5]}")
        t15e1 = _make_rec(eng, tag=f"t15e1-{uuid4().hex[:5]}")
        t15e2 = _make_rec(eng, tag=f"t15e2-{uuid4().hex[:5]}")
        with eng.begin() as c:
            for fx_e in (t15e1, t15e2):
                c.execute(text("UPDATE promotion.budget_reservation SET expires_at=:e WHERE recommendation_id=:id"), {"e": datetime.now(UTC) - timedelta(minutes=5), "id": fx_e["rid"]})
        ev_h15_1, ev_h15_2, ev_b15 = threading.Event(), threading.Event(), threading.Event()

        def _t15_app_worker(fx_a, ev_held, label):
            with eng.begin() as c:
                _HOOK_TLS.on_read = lambda _b: (ev_held.set(), _wait_ev(ev_b15, f"t15:bulk_done_{label}"))
                try:
                    return _approve(c, fx_a, f"T15 active approval {label}")["status"]
                finally:
                    delattr(_HOOK_TLS, "on_read")

        def _t15_bulk():
            _wait_ev(ev_h15_1, "t15:holding_1")
            _wait_ev(ev_h15_2, "t15:holding_2")
            with eng.begin() as c:
                cnt = expire_stale_reservations(c)
            ev_b15.set()
            return cnt

        with ThreadPoolExecutor(max_workers=3) as pool:
            fa1 = pool.submit(_t15_app_worker, t15a1, ev_h15_1, "1")
            fa2 = pool.submit(_t15_app_worker, t15a2, ev_h15_2, "2")
            fb = pool.submit(_t15_bulk)
            r15_1, r15_2, r15_cnt = fa1.result(), fa2.result(), fb.result()
        with eng.connect() as c:
            st15 = {
                str(r["recommendation_id"]): str(r["status"])
                for r in c.execute(
                    text("SELECT recommendation_id, status FROM promotion.budget_reservation WHERE recommendation_id = ANY(:ids)"),
                    {"ids": [t15a1["rid"], t15a2["rid"], t15e1["rid"], t15e2["rid"]]},
                ).mappings().all()
            }
        rec("T15", "OBS-03", "Bulk expiration (SKIP LOCKED) skips two active approvals and expires unlocked stale rows", r15_1 == "APPROVED" and r15_2 == "APPROVED" and r15_cnt >= 2 and st15[str(t15e1["rid"])] == "EXPIRED" and st15[str(t15e2["rid"])] == "EXPIRED" and st15[str(t15a1["rid"])] != "EXPIRED" and st15[str(t15a2["rid"])] != "EXPIRED", {"approvals": [r15_1, r15_2], "expired_count": r15_cnt, "reservation_statuses": st15})

        # T16: Opposing multi-SKU update order — cooperating sorted lock_skus + raw opposing deadlock handling
        import psycopg
        from sqlalchemy.exc import OperationalError
        tag16 = uuid4().hex[:5]
        s16a, s16b, w16 = f"SKU-16A-{tag16}", f"SKU-16B-{tag16}", f"w16-{tag16}"
        with eng.begin() as c:
            _seed_sku(c, wv=w16, sku=s16a, sid=f"S16A-{tag16}")
            _seed_sku(c, wv=w16, sku=s16b, sid=f"S16B-{tag16}")
        bar16 = threading.Barrier(2)

        def _upd_pair(order):
            bar16.wait(timeout=10)
            with eng.begin() as c:
                lock_skus(c, order)
                for sku in sorted(order):
                    c.execute(text("UPDATE core.product SET cost=6.2500 WHERE sku=:s AND world_version=:w"), {"s": sku, "w": w16})
            return "OK"

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_upd_pair, [s16a, s16b])
            f2 = pool.submit(_upd_pair, [s16b, s16a])
            r16_sorted = [f1.result(), f2.result()]

        # Sub-check: raw unsorted opposing updates must either complete cleanly or trigger exact SQLSTATE 40P01
        bar16r = threading.Barrier(2)
        def _upd_raw_opposing(first_sku, second_sku):
            try:
                with eng.begin() as c:
                    c.execute(text("UPDATE core.product SET cost=6.3000 WHERE sku=:s AND world_version=:w"), {"s": first_sku, "w": w16})
                    bar16r.wait(timeout=10)
                    c.execute(text("UPDATE core.product SET cost=6.3500 WHERE sku=:s AND world_version=:w"), {"s": second_sku, "w": w16})
                return "COMMITTED"
            except OperationalError as exc:
                orig = exc.orig
                sqlstate = getattr(orig, "sqlstate", None)
                if isinstance(orig, psycopg.errors.DeadlockDetected) or sqlstate == "40P01":
                    return "DEADLOCK_40P01"
                raise

        with ThreadPoolExecutor(max_workers=2) as pool:
            fr1 = pool.submit(_upd_raw_opposing, s16a, s16b)
            fr2 = pool.submit(_upd_raw_opposing, s16b, s16a)
            r16_raw = sorted([fr1.result(), fr2.result()])
        raw_ok = r16_raw in (["COMMITTED", "DEADLOCK_40P01"], ["COMMITTED", "COMMITTED"])
        rec("T16", "OBS-03", "Sorted lock_skus completes deadlock-free and raw opposing updates yield exact 40P01 recovery", r16_sorted == ["OK", "OK"] and raw_ok, {"sorted_outcomes": r16_sorted, "raw_opposing_outcomes": r16_raw})

        # T17: Single-row SKU-changing UPDATE protects BOTH old and new SKU in sorted order!
        tag17 = uuid4().hex[:5]
        s17_old, s17_new, w17 = f"SKU-17A-{tag17}", f"SKU-17Z-{tag17}", f"w17-{tag17}"
        with eng.begin() as c:
            _seed_sku(c, wv=w17, sku=s17_old, sid=f"S17-{tag17}")
            c.execute(text("INSERT INTO promotion.funding_term (funding_id,world_version,scenario_id,sku,supplier_name,per_unit_funding,currency,valid_from,valid_to,verified,evidence_origin,created_at) VALUES (:id,:w,'baseline',:sku,'Sup',0.10,'GBP','2026-11-01','2026-12-31',true,'ASSUMPTION','2026-11-29T08:00:00Z')"), {"id": uuid4(), "w": w17, "sku": s17_old})
        ev_h17, ev_g17, ev_r17 = threading.Event(), threading.Event(), threading.Event()
        pids17: dict[str, int] = {}; diag17: dict = {}

        def _t17_hold_new_sku():
            with eng.begin() as c:
                pids17["holder"] = int(c.execute(text("SELECT pg_backend_pid()")).scalar_one())
                lock_skus(c, [s17_new])
                ev_h17.set()
                _wait_ev(ev_r17, "t17:rel")
                return time.perf_counter()

        def _t17_move_sku():
            with eng.begin() as c:
                pids17["mover"] = int(c.execute(text("SELECT pg_backend_pid()")).scalar_one())
                _wait_ev(ev_h17, "t17:holding_new")
                ev_g17.set()
                c.execute(text("UPDATE promotion.funding_term SET sku=:ns WHERE world_version=:w AND sku=:os"), {"ns": s17_new, "os": s17_old, "w": w17})
                return time.perf_counter()

        def _t17_obs():
            _wait_ev(ev_g17, "t17:go")
            diag17.update(_wait_blocker(eng, waiter_pid=pids17["mover"], blocker_pid=pids17["holder"]))
            ev_r17.set()

        with ThreadPoolExecutor(max_workers=3) as pool:
            fh = pool.submit(_t17_hold_new_sku); fm = pool.submit(_t17_move_sku); fo = pool.submit(_t17_obs)
            th17, tm17 = fh.result(), fm.result(); fo.result()
        rec("T17", "OBS-03", "Single-row SKU-changing UPDATE blocks on NEW.sku advisory lock", diag17.get("observed") is True and th17 < tm17, {"lock_diag": diag17})

        # T18: Independent unrelated SKU remains concurrent while approval holds lock
        t18a = _make_rec(eng, tag=f"t18a-{uuid4().hex[:5]}")
        t18b = _make_rec(eng, tag=f"t18b-{uuid4().hex[:5]}")
        ev_r18, ev_d18 = threading.Event(), threading.Event()

        def _t18_app():
            with eng.begin() as c:
                _HOOK_TLS.on_read = lambda _b: (ev_r18.set(), _wait_ev(ev_d18, "t18:done"))
                try:
                    _approve(c, t18a, "T18 alpha")
                    return time.perf_counter()
                finally:
                    delattr(_HOOK_TLS, "on_read")

        def _t18_other():
            _wait_ev(ev_r18, "t18:read")
            with eng.begin() as c:
                c.execute(text("UPDATE core.product SET cost=7.2500 WHERE sku=:s AND world_version=:w"), {"s": t18b["sku"], "w": t18b["wv"]})
            t = time.perf_counter(); ev_d18.set(); return t

        with ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(_t18_app); fo = pool.submit(_t18_other)
            to18, ta18 = fo.result(), fa.result()
        rec("T18", "OBS-03", "Unrelated SKU write commits concurrently during approval", to18 < ta18, {"other_committed_first": to18 < ta18})
    finally:
        pdata.load_promotion_evidence = orig_load

    eng.dispose()
    all_ok = all(c["status"] == "PASS" for c in cases)
    doc = {
        "runner": "scripts/run_carry_forward_tx_matrix.py",
        "phase": "UC4 Phase 5.1-R3B.3",
        "command": redact_argv(sys.argv),
        "all_passed": all_ok,
        "passed_count": sum(1 for c in cases if c["status"] == "PASS"),
        "total_cases": len(cases),
        "cases": cases,
    }
    (out_dir / "api-carry-forward-transaction-matrix.json").write_text(json.dumps(doc, indent=2, default=str), encoding="utf-8")
    (out_dir / "api-carry-forward-transaction-run.log").write_text("\n".join(logs) + "\n", encoding="utf-8")
    return doc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db-url", default=os.environ.get("DATABASE_URL"))
    ap.add_argument("--output-dir", default=".")
    args = ap.parse_args()
    if not args.db_url:
        ap.error("--db-url or DATABASE_URL is required")
    doc = run_carry_forward_matrix(args.db_url, Path(args.output_dir))
    return 0 if doc["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
