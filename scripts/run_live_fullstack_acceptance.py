"""Permanent live full-stack acceptance orchestrator (UC4 Phase 5.1-R3B.4V).

Closes D01 (real production worker W01-W10), D02 (U01-U18 live + transparent delay proxy),
D03 (L01-L15 live staleness & concurrency with exact HTTP 409 + conflict code),
D06 (Commercial & Promotion live browser financial & approve/reject workflows),
D07 (populated responsive & a11y across 6 viewports with placeholder-cleared gates),
D08 (complete untruncated telemetry on ALL contexts, oils positive control, drop/recovery).

Strict isolation rules:
- ZERO mocked application API responses.
- Every `/api/*` request forwards directly to the REAL FastAPI server + REAL PostgreSQL 16 DB.
- Local loopback test-control endpoints (`/__live_test__/*`) live strictly in the test proxy,
  never in `api/main.py`, and never fabricate business JSON responses.
"""
from __future__ import annotations

import argparse
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import http.server
import json
import mimetypes
import os
from pathlib import Path
import socket
import socketserver
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.request
from uuid import UUID, uuid4

from sqlalchemy import text

from agents.commercial.consumer import COMMERCIAL_CONSUMER_ID, handle_commercial_event, register_commercial_subscriptions
from agents.commercial.graph import AGENT_VERSION as COMM_VER, run_commercial_agent
from contracts.events import EventEnvelope, PromotionRecommendationDecidedPayload
from db.migrate import migrate
from infra import audit, commercial_decision_store
from infra.db import get_engine
from infra.events import (
    claim_deliveries,
    publish_event,
    recover_expired_leases,
    requeue_dead_letter,
    run_worker_once,
)
from infra.events.consumer import RetryableConsumerError
from infra.events.retry import RetryPolicy
from infra.promotion_portfolio import create_planning_cycle, plan_and_persist_portfolio
from infra.promotion_store import expire_stale_reservations
from scripts import recovery_fixture_contract as FX
from scripts.cli_resolve import resolve_npx
from scripts.db_safety import OwnedDatabaseHandle, verify_disposable_pg_instance
from scripts.plan_promotions import _build_candidates_from_db
from scripts.redaction import redact_argv
from scripts.verify_db_recovery import _populate_all_five_agents

REPO_ROOT = Path(__file__).resolve().parent.parent
UI_DIST = REPO_ROOT / "ui" / "cockpit" / "dist"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _seed_store(conn, *, wv: str, sid: str) -> None:
    conn.execute(text("INSERT INTO core.store (store_id,name,region,format,source,world_version) VALUES (:s,:s,'SOUTH','SUPERMARKET','live_seed',:w) ON CONFLICT DO NOTHING"), {"s": sid, "w": wv})
    conn.execute(text("INSERT INTO inventory.location (location_id,name,location_type,region,store_id,is_active,source,world_version,scenario_id) VALUES (:s,:s,'STORE','SOUTH',:s,true,'live_seed',:w,:sc) ON CONFLICT DO NOTHING"), {"s": sid, "w": wv, "sc": FX.SCENARIO_ID})


def _mint_promo(
    eng,
    wv: str,
    sid: str,
    label: str,
    idx: int,
    *,
    category: str = FX.CATEGORY,
    cost: str = "6.0000",
    fixed_cost: str = "20.00",
    budget: str = "500.00",
    with_funding: bool = False,
    funding_per_unit: str = "0.20",
    funding_cap: str = "50.00",
    cycle_id: str | None = None,
    month_year: tuple[int, int] | None = None,
) -> dict[str, Any]:
    sku = f"LIVE-{label.upper()}-{uuid4().hex[:4]}"
    cyc = cycle_id or f"CYC-LIVE-{label.upper()}-{uuid4().hex[:4]}"
    if month_year is None:
        month = ((idx % 10) + 2)
        year = 2027 + (idx // 10)
    else:
        year, month = month_year
    cs = date(year, month, 1)
    ce = date(year, month, 28)
    funding_id = None
    with eng.begin() as c:
        c.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES (:sku,:sku,:cat,'NATIONAL',1,'kg',:cost,'GBP',false,'live_seed',:w)"), {"sku": sku, "cat": category, "cost": Decimal(cost), "w": wv})
        c.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',10.00,'live_seed',:w)"), {"sku": sku, "w": wv})
        c.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',500,'live_seed',:w)"), {"sku": sku, "s": sid, "w": wv})
        if with_funding:
            funding_id = str(uuid4())
            c.execute(text("""
                INSERT INTO promotion.funding_term (
                    funding_id, world_version, scenario_id, sku, supplier_name,
                    per_unit_funding, cap_amount, currency, valid_from, valid_to,
                    verified, evidence_origin, created_at
                ) VALUES (
                    :fid, :w, :sc, :sku, 'LiveSupplier',
                    :pu, :cap, 'GBP', :vf, :vt,
                    true, 'ASSUMPTION', :ca
                )
            """), {
                "fid": UUID(funding_id), "w": wv, "sc": FX.SCENARIO_ID, "sku": sku,
                "pu": Decimal(funding_per_unit), "cap": Decimal(funding_cap),
                "vf": min(FX.AS_OF_DATE, cs), "vt": ce, "ca": FX.BUSINESS_NOW - timedelta(days=2),
            })
        exists = c.execute(text("SELECT 1 FROM promotion.planning_cycle WHERE cycle_id=:c"), {"c": cyc}).first()
        if not exists:
            create_planning_cycle(c, cycle_id=cyc, world_version=wv, scenario_id=FX.SCENARIO_ID, category=category, cycle_start=cs, cycle_end=ce, budget_limit=Decimal(budget))
        sm: dict = {}
        cands = _build_candidates_from_db(
            c, world_version=wv, scenario_id=FX.SCENARIO_ID, category=category,
            business_date=FX.AS_OF_DATE, knowledge_cutoff=FX.BUSINESS_NOW,
            specs=[{
                "candidate_id": f"C-{sku}", "sku": sku, "store_scope": sid,
                "window_start": (cs + timedelta(days=1)).isoformat(),
                "window_end": (cs + timedelta(days=8)).isoformat(),
                "promo_price": "9.00", "baseline_fulfilled_units": 80,
                "expected_demand_units": 150, "incremental_fixed_cost": fixed_cost,
            }],
            source_inputs_out=sm,
        )
        p = plan_and_persist_portfolio(
            c, world_version=wv, scenario_id=FX.SCENARIO_ID, category=category,
            business_date=FX.AS_OF_DATE, knowledge_cutoff=FX.BUSINESS_NOW,
            candidates=cands, cycle_id=cyc, idempotency_key=f"live-{sku}-{uuid4().hex[:5]}",
            source_inputs_by_candidate_id=sm,
        )
        rid = UUID(p["recommendation_ids"][f"C-{sku}"])
        rec_row = c.execute(text("SELECT content_checksum, source_inputs_json FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid}).mappings().one()
        chk = str(rec_row["content_checksum"])
        if with_funding:
            s_in = rec_row["source_inputs_json"]
            if isinstance(s_in, str):
                s_in = json.loads(s_in)
            if str((s_in or {}).get("funding_id")) != str(funding_id):
                raise RuntimeError(f"FIXTURE_BUG: funding_id {funding_id} was not selected in source_inputs_json for {sku}: {s_in}")
    return {"id": str(rid), "chk": chk, "sku": sku, "cyc": cyc, "wv": wv, "sid": sid, "category": category, "funding_id": funding_id, "cs": cs.isoformat(), "ce": ce.isoformat()}


def _mint_comm(eng, wv: str, fx: dict[str, Any], p_src: dict[str, Any], tag: str) -> dict[str, str]:
    st_c = run_commercial_agent(
        sku=FX.SKU_APP, category=FX.CATEGORY, world_version=wv, origin_date=FX.AS_OF_DATE,
        current_price=FX.COMM_CURRENT_PRICE, match_price=FX.COMM_MATCH_PRICE,
        unit_cost=FX.COMM_UNIT_COST, projected_unit_cost=FX.COMM_UNIT_COST,
        hold_demand=FX.COMM_HOLD_DEMAND, match_demand=FX.COMM_MATCH_DEMAND,
        available_inventory=FX.COMM_AVAILABLE_STOCK, scenario_id=FX.SCENARIO_ID,
        inventory_ref_id=UUID(fx["inv_rec_id"]), commodity_ref_id=UUID(fx["cmdt_cost_estimate_id"]),
        forecast_run_id=UUID(fx["elig_fc_id"]), promotion_ref_id=UUID(fx["rid_approved"]),
        promotion_source=p_src,
    )
    rc = st_c["recommendation"]
    with eng.begin() as c:
        commercial_decision_store.persist_agent_run(c, run_id=st_c["run_id"], agent_version=COMM_VER, world_version=wv, origin_date=FX.AS_OF_DATE, policy_version=rc.policy_version, status="SUCCEEDED", scenario_id=FX.SCENARIO_ID, recommendation_count=1)
        commercial_decision_store.persist_recommendation(c, rc, idempotency_key=f"live-comm-{tag}-{uuid4().hex[:6]}")
        chk = str(c.execute(text("SELECT content_checksum FROM commercial.recommendation WHERE recommendation_id=:id"), {"id": rc.recommendation_id}).scalar_one())
    return {"id": str(rc.recommendation_id), "sku": rc.sku, "chk": chk}


def _wait_http(url: str, timeout: float = 15.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                return int(r.status)
        except Exception:
            threading.Event().wait(0.1)
    raise RuntimeError(f"READINESS_TIMEOUT:{url}")


def _make_proxy_server(dist_dir: Path, api_origin: str, port: int, *, eng, live_fx: dict[str, Any]):
    """Loopback static+API reverse proxy with strictly transparent test-control hooks (NO JSON fabrication)."""
    ctrl_lock = threading.Lock()
    state: dict[str, Any] = {
        "delay_rules": [],  # list of {"substr": str, "method": str, "hit": Event, "release": Event, "armed": bool}
        "drop_next_post_substr": None,
        "dropped_count": 0,
    }

    def _mutate(case: str) -> dict[str, Any]:
        wv = live_fx["world_version"]
        with eng.begin() as c:
            if case == "L04":
                f = live_fx["promo_l04_cost"]
                c.execute(text("UPDATE core.product SET cost=8.5000 WHERE sku=:s AND world_version=:w"), {"s": f["sku"], "w": wv})
                return {"mutated": "core.product.cost=8.5000", "sku": f["sku"]}
            if case == "L05":
                f = live_fx["promo_l05_price"]
                c.execute(text("UPDATE facts.our_price SET price=12.00 WHERE sku=:s AND world_version=:w"), {"s": f["sku"], "w": wv})
                return {"mutated": "facts.our_price.price=12.00", "sku": f["sku"]}
            if case == "L06":
                f = live_fx["promo_l06_stock"]
                c.execute(text("UPDATE facts.stock_snapshot SET on_hand=50 WHERE sku=:s AND world_version=:w"), {"s": f["sku"], "w": wv})
                return {"mutated": "facts.stock_snapshot.on_hand=50", "sku": f["sku"]}
            if case == "L07":
                f = live_fx["promo_l07_hold"]
                c.execute(text("""
                    INSERT INTO inventory.reservation (
                        reservation_id, idempotency_key, sku, location_id, quantity,
                        created_at, available_at, expires_at, purpose, source_ref,
                        status, source_system, world_version, scenario_id
                    ) VALUES (
                        :id, :ik, :sku, :loc, 400,
                        :ts, :ts, :exp, 'LIVE_L07_HOLD', 'live_l07',
                        'ACTIVE', 'live_test', :w, :sc
                    )
                """), {
                    "id": uuid4(), "ik": f"ik-l07-{uuid4().hex[:6]}",
                    "sku": f["sku"], "loc": f["sid"],
                    "ts": FX.BUSINESS_NOW - timedelta(hours=1),
                    "exp": FX.BUSINESS_NOW + timedelta(days=2),
                    "w": wv, "sc": FX.SCENARIO_ID,
                })
                return {"mutated": "inventory.reservation quantity=400 ACTIVE", "sku": f["sku"]}
            if case == "L08":
                f = live_fx["promo_l08_commit"]
                c.execute(text("""
                    INSERT INTO inventory.planning_commitment (
                        commitment_id, recommendation_id, world_version, scenario_id,
                        sku, source_location_id, destination_location_id,
                        committed_qty, status, created_at
                    ) VALUES (
                        :id, :rid, :w, :sc,
                        :sku, :loc, :loc,
                        400, 'ACTIVE', :ts
                    )
                """), {
                    "id": uuid4(), "rid": UUID(live_fx["l08_inv_rec_id"]),
                    "w": wv, "sc": FX.SCENARIO_ID,
                    "sku": f["sku"], "loc": f["sid"],
                    "ts": FX.BUSINESS_NOW - timedelta(hours=1),
                })
                return {"mutated": "inventory.planning_commitment committed_qty=400 ACTIVE", "sku": f["sku"]}
            if case == "L09":
                f = live_fx["promo_l09_funding"]
                c.execute(text("UPDATE promotion.funding_term SET verified=false WHERE funding_id=:fid"), {"fid": UUID(f["funding_id"])})
                return {"mutated": "promotion.funding_term.verified=false", "sku": f["sku"], "funding_id": f["funding_id"]}
            if case == "L10":
                f = live_fx["promo_l10_cycle"]
                c.execute(text("UPDATE promotion.planning_cycle SET status='CLOSED' WHERE cycle_id=:c"), {"c": f["cyc"]})
                return {"mutated": "promotion.planning_cycle.status=CLOSED", "cycle_id": f["cyc"]}
            if case == "L11":
                f = live_fx["promo_l11_expire"]
                c.execute(text("UPDATE promotion.budget_reservation SET expires_at=clock_timestamp() - interval '5 seconds' WHERE recommendation_id=:id"), {"id": UUID(f["id"])})
                cnt = expire_stale_reservations(c)
                return {"mutated": "expire_stale_reservations", "expired_rows": cnt, "sku": f["sku"]}
            if case == "L12":
                f = live_fx["promo_l12_superseded"]
                c.execute(text("UPDATE promotion.recommendation SET status='SUPERSEDED' WHERE recommendation_id=:id"), {"id": UUID(f["id"])})
                return {"mutated": "promotion.recommendation.status=SUPERSEDED", "sku": f["sku"]}
            if case == "L13":
                f = live_fx["promo_l13_budget"]
                c.execute(text("UPDATE promotion.planning_cycle SET budget_limit=10.00 WHERE cycle_id=:c"), {"c": f["cyc"]})
                return {"mutated": "promotion.planning_cycle.budget_limit=10.00", "cycle_id": f["cyc"]}
            if case == "U18":
                f = live_fx["promo_u18_stale"]
                c.execute(text("UPDATE core.product SET cost=8.5000 WHERE sku=:s AND world_version=:w"), {"s": f["sku"], "w": wv})
                return {"mutated": "core.product.cost=8.5000", "sku": f["sku"]}
            if case == "U12":
                f = live_fx["promo_u12_delay_err"]
                c.execute(text("UPDATE core.product SET cost=8.5000 WHERE sku=:s AND world_version=:w"), {"s": f["sku"], "w": wv})
                return {"mutated": "core.product.cost=8.5000", "sku": f["sku"]}
        raise ValueError(f"unknown mutate case: {case}")

    def _db_check(rid_str: str, domain: str) -> dict[str, Any]:
        rid = UUID(rid_str)
        with eng.connect() as c:
            if domain == "promotion":
                st = str(c.execute(text("SELECT status FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid}).scalar_one())
                decs = c.execute(text("SELECT decision_id, decision, decided_by, decided_role FROM promotion.decision WHERE recommendation_id=:id ORDER BY decided_at"), {"id": rid}).mappings().all()
                res_st = str(c.execute(text("SELECT status FROM promotion.budget_reservation WHERE recommendation_id=:id"), {"id": rid}).scalar_one())
                evts = c.execute(text("SELECT event_id, event_type, aggregate_id FROM events.outbox WHERE aggregate_id=:aid ORDER BY occurred_at"), {"aid": rid_str}).mappings().all()
                return {
                    "status": st,
                    "decision_count": len(decs),
                    "decisions": [{k: str(v) for k, v in d.items()} for d in decs],
                    "reservation_status": res_st,
                    "outbox_events": [{k: str(v) for k, v in e.items()} for e in evts],
                    "audit_chain_valid": audit.verify_chain(c)["valid"],
                }
            if domain == "commercial":
                st = str(c.execute(text("SELECT status FROM commercial.recommendation WHERE recommendation_id=:id"), {"id": rid}).scalar_one())
                decs = c.execute(text("SELECT approval_id, outcome, actor_id, actor_role FROM commercial.approval WHERE recommendation_id=:id ORDER BY decided_at"), {"id": rid}).mappings().all()
                evts = c.execute(text("SELECT event_id, event_type, aggregate_id FROM events.outbox WHERE aggregate_id=:aid ORDER BY occurred_at"), {"aid": rid_str}).mappings().all()
                return {
                    "status": st,
                    "decision_count": len(decs),
                    "decisions": [{k: str(v) for k, v in d.items()} for d in decs],
                    "outbox_events": [{k: str(v) for k, v in e.items()} for e in evts],
                    "audit_chain_valid": audit.verify_chain(c)["valid"],
                }
        raise ValueError(f"unknown domain {domain}")

    class StaticApiProxy(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def _json(self, code: int, obj: Any) -> None:
            data = json.dumps(obj, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _handle_ctrl(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            path = self.path.split("?", 1)[0]
            try:
                if path.startswith("/__live_test__/mutate/"):
                    return self._json(200, _mutate(path.rsplit("/", 1)[-1]))
                if path == "/__live_test__/db_check":
                    return self._json(200, _db_check(payload["recommendation_id"], payload.get("domain", "promotion")))
                if path == "/__live_test__/delay/arm":
                    rid = str(uuid4())
                    rule = {
                        "id": rid,
                        "method": str(payload.get("method", "GET")).upper(),
                        "substr": str(payload["substr"]),
                        "hit": threading.Event(),
                        "release": threading.Event(),
                        "armed": True,
                    }
                    with ctrl_lock:
                        state["delay_rules"].append(rule)
                    return self._json(200, {"rule_id": rid})
                if path == "/__live_test__/delay/wait":
                    rid = payload["rule_id"]
                    tout = float(payload.get("timeout", 10.0))
                    with ctrl_lock:
                        rule = next((r for r in state["delay_rules"] if r["id"] == rid), None)
                    if not rule:
                        return self._json(404, {"detail": "rule not found"})
                    ok = rule["hit"].wait(timeout=tout)
                    return self._json(200 if ok else 504, {"hit": ok})
                if path == "/__live_test__/delay/release":
                    rid = payload["rule_id"]
                    with ctrl_lock:
                        rule = next((r for r in state["delay_rules"] if r["id"] == rid), None)
                        if rule:
                            rule["armed"] = False
                            rule["release"].set()
                    return self._json(200, {"released": rule is not None})
                if path == "/__live_test__/drop_next_post":
                    with ctrl_lock:
                        state["drop_next_post_substr"] = str(payload["substr"])
                        state["dropped_count"] = 0
                    return self._json(200, {"armed": True})
                if path == "/__live_test__/drop_status":
                    with ctrl_lock:
                        return self._json(200, {"dropped_count": state["dropped_count"]})
                if path == "/__live_test__/worker_process_browser_event":
                    # Run REAL registered production consumer commercial_decision_agent.v1!
                    promo_rid = payload["recommendation_id"]
                    require_comm_rec = bool(payload.get("require_comm_rec", False))
                    with eng.connect() as c:
                        evt = c.execute(text("""
                            SELECT event_id, event_type, aggregate_id
                            FROM events.outbox
                            WHERE aggregate_id = :aid AND event_type = 'promotion.recommendation.decided.v1'
                            ORDER BY occurred_at DESC LIMIT 1
                        """), {"aid": promo_rid}).mappings().first()
                    if not evt:
                        return self._json(404, {"detail": "no promotion.recommendation.decided.v1 outbox event found"})
                    with eng.connect() as c:
                        target_promo_sku = str(c.execute(text("SELECT sku FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": UUID(promo_rid)}).scalar_one())
                        pre_comm_ids = {str(x) for x in c.execute(text("SELECT recommendation_id FROM commercial.recommendation WHERE sku=:s"), {"s": target_promo_sku}).scalars().all()}
                    wr = {"recovered": 0, "claimed": 0, "succeeded": 0, "retry_wait": 0, "dead_letter": 0, "stale_rejected": 0}
                    for _ in range(20):
                        step = run_worker_once(eng, worker_id="r3b4v2-live-browser-w1", handlers={COMMERCIAL_CONSUMER_ID: handle_commercial_event}, batch_size=50)
                        for k, v in step.items():
                            wr[k] = wr.get(k, 0) + v
                        if step["claimed"] == 0:
                            break
                    with eng.connect() as c:
                        drow = c.execute(text("""
                            SELECT delivery_id, status, attempt_count, consumer_id
                            FROM events.delivery
                            WHERE event_id = :eid AND consumer_id = :cid
                        """), {"eid": evt["event_id"], "cid": COMMERCIAL_CONSUMER_ID}).mappings().first()
                        rrow = c.execute(text("""
                            SELECT consumer_id, event_id, effect_ref
                            FROM events.consumer_receipt
                            WHERE event_id = :eid AND consumer_id = :cid
                        """), {"eid": evt["event_id"], "cid": COMMERCIAL_CONSUMER_ID}).mappings().first()
                        eff_ref = str(rrow["effect_ref"]) if rrow and rrow["effect_ref"] else ""
                        comm_rec = None
                        if eff_ref.startswith("COMM_REC:"):
                            crid = UUID(eff_ref.split(":", 1)[1])
                            cr = c.execute(text("""
                                SELECT recommendation_id, sku, category, status, selected_action,
                                       world_version, scenario_id, origin_date,
                                       revenue_impact_vs_hold, gross_margin_impact_vs_hold,
                                       evidence_snapshot
                                FROM commercial.recommendation WHERE recommendation_id=:id
                            """), {"id": crid}).mappings().first()
                            if cr:
                                snap = cr["evidence_snapshot"]
                                if isinstance(snap, str):
                                    snap = json.loads(snap)
                                snap = snap if isinstance(snap, dict) else {}
                                promo_ref = snap.get("promotion_ref_id")
                                if not promo_ref and isinstance(snap.get("promotion_source"), dict):
                                    promo_ref = snap["promotion_source"].get("recommendation_id")
                                if not promo_ref and isinstance(snap.get("agent_contributions"), list):
                                    for ac in snap["agent_contributions"]:
                                        if isinstance(ac, dict) and str(ac.get("agent_name", "")).lower().startswith("promotion"):
                                            promo_ref = ac.get("source_record_id") or ac.get("recommendation_id")
                                comm_rec = {
                                    "recommendation_id": str(cr["recommendation_id"]),
                                    "sku": str(cr["sku"]),
                                    "category": str(cr["category"]),
                                    "status": str(cr["status"]),
                                    "selected_action": str(cr["selected_action"]),
                                    "promotion_ref_id": str(promo_ref) if promo_ref else None,
                                    "world_version": str(cr["world_version"]),
                                    "scenario_id": str(cr["scenario_id"]),
                                    "origin_date": str(cr["origin_date"]),
                                    "revenue_impact_vs_hold": str(cr["revenue_impact_vs_hold"]),
                                    "gross_margin_impact_vs_hold": str(cr["gross_margin_impact_vs_hold"]),
                                }
                        post_comm_ids = {str(x) for x in c.execute(text("SELECT recommendation_id FROM commercial.recommendation WHERE sku=:s"), {"s": target_promo_sku}).scalars().all()}
                    new_comm_ids = sorted(post_comm_ids - pre_comm_ids)
                    if require_comm_rec and comm_rec is None:
                        return self._json(422, {"detail": f"expected COMM_REC business effect, got effect_ref={eff_ref!r}", "event_id": str(evt["event_id"])})
                    return self._json(200, {
                        "event_id": str(evt["event_id"]),
                        "event_type": str(evt["event_type"]),
                        "aggregate_id": str(evt["aggregate_id"]),
                        "worker_result": wr,
                        "delivery": {k: str(v) for k, v in drow.items()} if drow else None,
                        "receipt": {k: str(v) for k, v in rrow.items()} if rrow else None,
                        "commercial_recommendation": comm_rec,
                        "new_commercial_recommendation_ids": new_comm_ids,
                    })
                return self._json(404, {"detail": f"unknown control path {path}"})
            except Exception as exc:
                return self._json(500, {"detail": f"{type(exc).__name__}: {exc}"})

        def _proxy(self) -> None:
            # One-shot connection drop check (never reaches FastAPI!)
            with ctrl_lock:
                drop_sub = state["drop_next_post_substr"]
                if drop_sub and self.command == "POST" and drop_sub in self.path:
                    state["drop_next_post_substr"] = None
                    state["dropped_count"] += 1
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except Exception:
                        pass
                    self.connection.close()
                    return
                matched_rule = next(
                    (r for r in state["delay_rules"] if r["armed"] and r["method"] == self.command and r["substr"] in self.path),
                    None,
                )
                if matched_rule:
                    matched_rule["armed"] = False

            target = f"{api_origin}{self.path}"
            length = int(self.headers.get("Content-Length", "0") or 0)
            body = self.rfile.read(length) if length > 0 else None
            fwd_headers = {
                k: v for k, v in self.headers.items()
                if k.lower() not in {"host", "content-length", "connection", "accept-encoding"}
            }
            req = urllib.request.Request(target, data=body, headers=fwd_headers, method=self.command)
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    data = resp.read()
                    status = resp.status
                    resp_headers = list(resp.headers.items())
            except urllib.error.HTTPError as he:
                data = he.read()
                status = he.code
                resp_headers = [("Content-Type", he.headers.get("Content-Type", "application/json"))]
            except Exception as exc:
                print(f"[PROXY_ERR] {self.command} {self.path} -> {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                data = json.dumps({"detail": f"proxy error: {type(exc).__name__}"}).encode()
                status = 502
                resp_headers = [("Content-Type", "application/json")]

            if matched_rule:
                matched_rule["hit"].set()
                matched_rule["release"].wait(timeout=15.0)

            self.send_response(status)
            for hk, hv in resp_headers:
                if hk.lower() not in {"transfer-encoding", "connection", "content-length"}:
                    self.send_header(hk, hv)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def do_GET(self) -> None:
            if self.path.startswith("/__live_test__/"):
                return self._handle_ctrl()
            if self.path.startswith("/api/"):
                return self._proxy()
            clean = self.path.split("?", 1)[0].lstrip("/")
            fp = (dist_dir / (clean or "index.html")).resolve()
            if not str(fp).startswith(str(dist_dir.resolve())) or not fp.is_file():
                fp = dist_dir / "index.html"
            data = fp.read_bytes()
            ct = mimetypes.guess_type(str(fp))[0] or "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:
            if self.path.startswith("/__live_test__/"):
                return self._handle_ctrl()
            if self.path.startswith("/api/"):
                return self._proxy()
            self.send_response(405)
            self.end_headers()

    class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
        allow_reuse_address = True
        daemon_threads = True

    return ThreadedTCPServer(("127.0.0.1", port), StaticApiProxy)


def _run_real_worker_matrix(
    eng,
    fx: dict[str, Any],
    live_fx: dict[str, Any],
    browser_w01_neg: dict[str, Any] | None,
    browser_w01_pos: dict[str, Any] | None,
    out_dir: Path,
) -> dict[str, Any]:
    """Execute genuine W01-NEG, W01-POS, W02-W04, W05A, W05B, W06-W10 with REAL consumer commercial_decision_agent.v1."""
    logs: list[str] = []
    scenarios: list[dict[str, Any]] = []
    wv = fx["world_version"]
    sid = fx["store_id"]

    def _mk_evt(tag: str, promo_rid: str | None = None) -> EventEnvelope:
        eid = uuid4()
        now = datetime.now(UTC)
        return EventEnvelope(
            event_id=eid,
            event_type="promotion.recommendation.decided.v1",
            producer="uc4.r3b4v2.worker_matrix",
            aggregate_type="promotion_recommendation",
            aggregate_id=str(eid),
            aggregate_version=1,
            occurred_at=now,
            available_at=now,
            correlation_id=uuid4(),
            idempotency_key=f"r3b4v2-{tag}-{eid}",
            world_version=wv,
            scenario_id=FX.SCENARIO_ID,
            scope_key=f"{FX.SKU_APP}:{sid}",
            evidence_fingerprint="a" * 64,
            payload=PromotionRecommendationDecidedPayload(
                recommendation_id=UUID(promo_rid or fx["rid_approved"]),
                decision_id=uuid4(),
                sku=FX.SKU_APP,
                store_scope=sid,
                decision="APPROVED",
                decided_by="simulated:demo.category.director",
                decided_role="category_director",
                reason=f"R3B.4V2 real worker test {tag}",
                shown_checksum="b" * 64,
            ),
        )

    with eng.begin() as c:
        register_commercial_subscriptions(c)

    # W01-NEGATIVE: Missing competitive evidence -> INSUFFICIENT_EVIDENCE, ZERO fabricated Commercial rec!
    neg_eff = str((browser_w01_neg or {}).get("receipt", {}).get("effect_ref", ""))
    neg_new = (browser_w01_neg or {}).get("new_commercial_recommendation_ids") or []
    w01_neg_ok = bool(
        browser_w01_neg
        and browser_w01_neg.get("delivery", {}).get("status") == "SUCCEEDED"
        and neg_eff.startswith("INSUFFICIENT_EVIDENCE:")
        and len(neg_new) == 0
    )
    scenarios.append({
        "id": "W01-NEGATIVE",
        "name": "insufficient_evidence_no_fabricated_commercial_rec",
        "consumer_id": COMMERCIAL_CONSUMER_ID,
        "effect_ref": neg_eff,
        "new_commercial_recs_count": len(neg_new),
        "evidence": browser_w01_neg,
        "status": "PASS" if w01_neg_ok else "FAIL",
    })
    logs.append(f"W01-NEGATIVE effect_ref={neg_eff} new_comm={len(neg_new)} -> {'PASS' if w01_neg_ok else 'FAIL'}")

    # W01-POSITIVE: Browser-originated approval on coherent SKU -> REAL COMM_REC:<uuid> with promotion_ref_id lineage!
    pos_eff = str((browser_w01_pos or {}).get("receipt", {}).get("effect_ref", ""))
    pos_comm = (browser_w01_pos or {}).get("commercial_recommendation")
    expected_promo_pos_id = live_fx["promo_w01_pos"]["id"]
    w01_pos_ok = bool(
        browser_w01_pos
        and browser_w01_pos.get("delivery", {}).get("status") == "SUCCEEDED"
        and pos_eff.startswith("COMM_REC:")
        and not pos_eff.startswith("INSUFFICIENT_EVIDENCE:")
        and pos_comm is not None
        and pos_comm.get("promotion_ref_id") == expected_promo_pos_id
        and pos_comm.get("sku") == FX.SKU_APP
    )
    scenarios.append({
        "id": "W01-POSITIVE",
        "name": "browser_approval_creates_real_commercial_recommendation",
        "consumer_id": COMMERCIAL_CONSUMER_ID,
        "effect_ref": pos_eff,
        "expected_promotion_ref_id": expected_promo_pos_id,
        "commercial_recommendation": pos_comm,
        "evidence": browser_w01_pos,
        "status": "PASS" if w01_pos_ok else "FAIL",
    })
    logs.append(f"W01-POSITIVE effect_ref={pos_eff} promo_ref_match={bool(pos_comm and pos_comm.get('promotion_ref_id') == expected_promo_pos_id)} -> {'PASS' if w01_pos_ok else 'FAIL'}")

    # W02: Worker unavailable -> event retained PENDING with 0 receipts
    e_w2 = _mk_evt("w02_backlog")
    with eng.begin() as c:
        publish_event(c, e_w2)
    with eng.connect() as c:
        d2_pre = dict(c.execute(text("SELECT delivery_id, status, attempt_count FROM events.delivery WHERE event_id=:e AND consumer_id=:cid"), {"e": e_w2.event_id, "cid": COMMERCIAL_CONSUMER_ID}).mappings().one())
        r2_pre = int(c.execute(text("SELECT count(*) FROM events.consumer_receipt WHERE event_id=:e AND consumer_id=:cid"), {"e": e_w2.event_id, "cid": COMMERCIAL_CONSUMER_ID}).scalar_one())
    w02_ok = (d2_pre["status"] == "PENDING" and d2_pre["attempt_count"] == 0 and r2_pre == 0)
    scenarios.append({"id": "W02", "name": "worker_unavailable_event_retained", "event_id": str(e_w2.event_id), "delivery_before": {k: str(v) for k, v in d2_pre.items()}, "receipts_before": r2_pre, "status": "PASS" if w02_ok else "FAIL"})
    logs.append(f"W02 retained PENDING delivery={d2_pre['delivery_id']} -> {'PASS' if w02_ok else 'FAIL'}")

    # W03: Worker starts and recovers backlog via REAL handle_commercial_event
    w3_res = {"recovered": 0, "claimed": 0, "succeeded": 0, "retry_wait": 0, "dead_letter": 0, "stale_rejected": 0}
    for _ in range(20):
        step = run_worker_once(eng, worker_id="r3b4v-w03-restart", handlers={COMMERCIAL_CONSUMER_ID: handle_commercial_event}, batch_size=50)
        for k, v in step.items():
            w3_res[k] = w3_res.get(k, 0) + v
        if step["claimed"] == 0:
            break
    with eng.connect() as c:
        d3_post = dict(c.execute(text("SELECT delivery_id, status, attempt_count FROM events.delivery WHERE event_id=:e AND consumer_id=:cid"), {"e": e_w2.event_id, "cid": COMMERCIAL_CONSUMER_ID}).mappings().one())
        r3_post = c.execute(text("SELECT effect_ref FROM events.consumer_receipt WHERE event_id=:e AND consumer_id=:cid"), {"e": e_w2.event_id, "cid": COMMERCIAL_CONSUMER_ID}).scalars().all()
    w03_ok = (w3_res["succeeded"] >= 1 and d3_post["status"] == "SUCCEEDED" and len(r3_post) == 1)
    scenarios.append({"id": "W03", "name": "worker_restart_backlog_recovery", "event_id": str(e_w2.event_id), "worker_result": w3_res, "delivery_after": {k: str(v) for k, v in d3_post.items()}, "receipt_count": len(r3_post), "effect_ref": r3_post[0] if r3_post else None, "status": "PASS" if w03_ok else "FAIL"})
    logs.append(f"W03 backlog recovered effect_ref={r3_post[0] if r3_post else None} -> {'PASS' if w03_ok else 'FAIL'}")

    # W04: GENUINE duplicate delivery / redelivery (NOT an idle 2nd poll!) + separate idle-poll check!
    # Re-run real handle_commercial_event directly against a forced RETRY_WAIT delivery for the SAME event_id,
    # proving receipt guard skips duplicate side effects AND preserves exactly 1 receipt.
    idle_poll = run_worker_once(eng, worker_id="r3b4v-idle-check", handlers={COMMERCIAL_CONSUMER_ID: handle_commercial_event})
    with eng.begin() as c:
        c.execute(text("UPDATE events.delivery SET status='RETRY_WAIT', completed_at=NULL, next_attempt_at=clock_timestamp() WHERE event_id=:e AND consumer_id=:cid"), {"e": e_w2.event_id, "cid": COMMERCIAL_CONSUMER_ID})
    redeliver_calls = {"invoked": 0}
    def _counting_real_handler(conn, env):
        redeliver_calls["invoked"] += 1
        return handle_commercial_event(conn, env)
    w4_res = run_worker_once(eng, worker_id="r3b4v-w04-redeliver", handlers={COMMERCIAL_CONSUMER_ID: _counting_real_handler})
    with eng.connect() as c:
        r4_cnt = int(c.execute(text("SELECT count(*) FROM events.consumer_receipt WHERE event_id=:e AND consumer_id=:cid"), {"e": e_w2.event_id, "cid": COMMERCIAL_CONSUMER_ID}).scalar_one())
        d4_st = str(c.execute(text("SELECT status FROM events.delivery WHERE event_id=:e AND consumer_id=:cid"), {"e": e_w2.event_id, "cid": COMMERCIAL_CONSUMER_ID}).scalar_one())
    w04_ok = (w4_res["claimed"] == 1 and w4_res["succeeded"] == 1 and redeliver_calls["invoked"] == 0 and r4_cnt == 1 and d4_st == "SUCCEEDED")
    scenarios.append({
        "id": "W04",
        "name": "genuine_redelivery_skipped_by_durable_receipt",
        "event_id": str(e_w2.event_id),
        "redelivery_worker_result": w4_res,
        "handler_reinvoked_count": redeliver_calls["invoked"],
        "receipt_count": r4_cnt,
        "idle_poll_separate": {"claimed": idle_poll["claimed"], "note": "separate idle-poll check, NOT counted as duplicate delivery"},
        "status": "PASS" if w04_ok else "FAIL",
    })
    logs.append(f"W04 genuine redelivery claimed={w4_res['claimed']} handler_reinvoked={redeliver_calls['invoked']} (idle_poll={idle_poll['claimed']}) -> {'PASS' if w04_ok else 'FAIL'}")

    # W05A: Interruption after claim before ack (lease expiry recovery)
    e_w5a = _mk_evt("w05a_lease")
    with eng.begin() as c:
        publish_event(c, e_w5a)
    with eng.begin() as c:
        claimed5 = claim_deliveries(c, worker_id="r3b4v2-crashed-w", consumer_id=COMMERCIAL_CONSUMER_ID, batch_size=5, lease_seconds=1)
        target5 = next(x for x in claimed5 if x.event_id == e_w5a.event_id)
        c.execute(text("UPDATE events.delivery SET lease_expires_at=clock_timestamp() - interval '2 seconds' WHERE delivery_id=:d"), {"d": target5.delivery_id})
    with eng.begin() as c:
        rec5 = recover_expired_leases(c, worker_id="r3b4v2-recover-w", retry_policy=RetryPolicy(max_attempts=5, base_delay_seconds=0, max_delay_seconds=0))
        c.execute(text("UPDATE events.delivery SET next_attempt_at=clock_timestamp() WHERE delivery_id=:d"), {"d": target5.delivery_id})
    w5a_res = run_worker_once(eng, worker_id="r3b4v2-w05a-after-recover", handlers={COMMERCIAL_CONSUMER_ID: handle_commercial_event}, batch_size=50)
    with eng.connect() as c:
        d5a = dict(c.execute(text("SELECT status, attempt_count FROM events.delivery WHERE delivery_id=:d"), {"d": target5.delivery_id}).mappings().one())
        r5a_cnt = int(c.execute(text("SELECT count(*) FROM events.consumer_receipt WHERE event_id=:e AND consumer_id=:cid"), {"e": e_w5a.event_id, "cid": COMMERCIAL_CONSUMER_ID}).scalar_one())
    w05a_ok = (rec5 >= 1 and d5a["status"] == "SUCCEEDED" and d5a["attempt_count"] >= 2 and r5a_cnt == 1)
    scenarios.append({"id": "W05A", "name": "interruption_after_claim_before_ack_lease_recovery", "event_id": str(e_w5a.event_id), "recovered_leases": rec5, "delivery_after": d5a, "receipt_count": r5a_cnt, "status": "PASS" if w05a_ok else "FAIL"})
    logs.append(f"W05A lease recovered={rec5} attempts={d5a['attempt_count']} receipts={r5a_cnt} -> {'PASS' if w05a_ok else 'FAIL'}")

    # W05B: REAL handler executes & writes commercial.recommendation, THEN injected RetryableConsumerError before ack -> FULL ROLLBACK -> retry yields EXACTLY 1 business effect & 1 receipt!
    e_w5b = _mk_evt("w05b_post_handler_rollback", promo_rid=live_fx["promo_w01_pos"]["id"])
    with eng.begin() as c:
        publish_event(c, e_w5b)
    with eng.connect() as c:
        w5b_pre_comm = {str(x) for x in c.execute(text("SELECT recommendation_id FROM commercial.recommendation")).scalars().all()}
    w5b_trace = {"calls": 0, "in_tx_effect_ref": None}
    def _real_handler_then_crash_once(conn, env):
        eff = handle_commercial_event(conn, env)
        if env.event_id == e_w5b.event_id:
            w5b_trace["calls"] += 1
            w5b_trace["in_tx_effect_ref"] = eff
            if w5b_trace["calls"] == 1:
                raise RetryableConsumerError("W05B injected interruption after real handler write before ack")
        return eff
    rp5b = RetryPolicy(max_attempts=3, base_delay_seconds=0, max_delay_seconds=0)
    run_worker_once(eng, worker_id="r3b4v2-w05b-attempt1", handlers={COMMERCIAL_CONSUMER_ID: _real_handler_then_crash_once}, batch_size=50, retry_policy=rp5b)
    with eng.connect() as c:
        w5b_mid_comm = {str(x) for x in c.execute(text("SELECT recommendation_id FROM commercial.recommendation")).scalars().all()}
        w5b_mid_rec_cnt = int(c.execute(text("SELECT count(*) FROM events.consumer_receipt WHERE event_id=:e AND consumer_id=:cid"), {"e": e_w5b.event_id, "cid": COMMERCIAL_CONSUMER_ID}).scalar_one())
        w5b_mid_del = str(c.execute(text("SELECT status FROM events.delivery WHERE event_id=:e AND consumer_id=:cid"), {"e": e_w5b.event_id, "cid": COMMERCIAL_CONSUMER_ID}).scalar_one())
    with eng.begin() as c:
        c.execute(text("UPDATE events.delivery SET next_attempt_at=clock_timestamp() WHERE event_id=:e AND consumer_id=:cid"), {"e": e_w5b.event_id, "cid": COMMERCIAL_CONSUMER_ID})
    run_worker_once(eng, worker_id="r3b4v2-w05b-attempt2", handlers={COMMERCIAL_CONSUMER_ID: _real_handler_then_crash_once}, batch_size=50, retry_policy=rp5b)
    with eng.connect() as c:
        w5b_post_comm = {str(x) for x in c.execute(text("SELECT recommendation_id FROM commercial.recommendation")).scalars().all()}
        w5b_post_rcpts = c.execute(text("SELECT effect_ref FROM events.consumer_receipt WHERE event_id=:e AND consumer_id=:cid"), {"e": e_w5b.event_id, "cid": COMMERCIAL_CONSUMER_ID}).scalars().all()
        w5b_post_del = dict(c.execute(text("SELECT status, attempt_count FROM events.delivery WHERE event_id=:e AND consumer_id=:cid"), {"e": e_w5b.event_id, "cid": COMMERCIAL_CONSUMER_ID}).mappings().one())
    w5b_new_mid = sorted(w5b_mid_comm - w5b_pre_comm)
    w5b_new_post = sorted(w5b_post_comm - w5b_pre_comm)
    w05b_ok = (
        w5b_trace["calls"] == 2
        and str(w5b_trace["in_tx_effect_ref"]).startswith("COMM_REC:")
        and len(w5b_new_mid) == 0
        and w5b_mid_rec_cnt == 0
        and w5b_mid_del == "RETRY_WAIT"
        and len(w5b_new_post) == 1
        and len(w5b_post_rcpts) == 1
        and w5b_post_del["status"] == "SUCCEEDED"
        and w5b_post_del["attempt_count"] == 2
    )
    scenarios.append({
        "id": "W05B",
        "name": "real_handler_writes_then_interrupts_before_ack_rollback_and_single_final_effect",
        "event_id": str(e_w5b.event_id),
        "handler_calls": w5b_trace["calls"],
        "in_tx_effect_ref": w5b_trace["in_tx_effect_ref"],
        "after_attempt1_rolled_back_new_comm_recs": len(w5b_new_mid),
        "after_attempt1_receipt_count": w5b_mid_rec_cnt,
        "after_attempt1_delivery_status": w5b_mid_del,
        "after_attempt2_new_comm_rec_ids": w5b_new_post,
        "after_attempt2_receipt_count": len(w5b_post_rcpts),
        "after_attempt2_effect_ref": w5b_post_rcpts[0] if w5b_post_rcpts else None,
        "after_attempt2_delivery": w5b_post_del,
        "status": "PASS" if w05b_ok else "FAIL",
    })
    logs.append(f"W05B rollback_mid={len(w5b_new_mid)} final_new={len(w5b_new_post)} receipts={len(w5b_post_rcpts)} -> {'PASS' if w05b_ok else 'FAIL'}")

    # W06: Transient retryable error on attempt 1 -> RETRY_WAIT -> REAL handle_commercial_event succeeds on attempt 2
    e_w6 = _mk_evt("w06_retry")
    with eng.begin() as c:
        publish_event(c, e_w6)
    seen_w6 = {"n": 0}
    def _transient_then_real(conn, env):
        if env.event_id == e_w6.event_id:
            seen_w6["n"] += 1
            if seen_w6["n"] == 1:
                raise RetryableConsumerError("injected transient downstream timeout")
        return handle_commercial_event(conn, env)
    rp_fast = RetryPolicy(max_attempts=3, base_delay_seconds=0, max_delay_seconds=0)
    w6_a = run_worker_once(eng, worker_id="r3b4v-w06-a1", handlers={COMMERCIAL_CONSUMER_ID: _transient_then_real}, batch_size=50, retry_policy=rp_fast)
    with eng.begin() as c:
        d6_mid = str(c.execute(text("SELECT status FROM events.delivery WHERE event_id=:e AND consumer_id=:cid"), {"e": e_w6.event_id, "cid": COMMERCIAL_CONSUMER_ID}).scalar_one())
        c.execute(text("UPDATE events.delivery SET next_attempt_at=clock_timestamp() WHERE event_id=:e AND consumer_id=:cid"), {"e": e_w6.event_id, "cid": COMMERCIAL_CONSUMER_ID})
    w6_b = run_worker_once(eng, worker_id="r3b4v-w06-a2", handlers={COMMERCIAL_CONSUMER_ID: _transient_then_real}, batch_size=50, retry_policy=rp_fast)
    with eng.connect() as c:
        d6_fin = dict(c.execute(text("SELECT status, attempt_count FROM events.delivery WHERE event_id=:e AND consumer_id=:cid"), {"e": e_w6.event_id, "cid": COMMERCIAL_CONSUMER_ID}).mappings().one())
    w06_ok = (d6_mid == "RETRY_WAIT" and d6_fin["status"] == "SUCCEEDED" and d6_fin["attempt_count"] == 2)
    scenarios.append({"id": "W06", "name": "retry_and_eventual_success", "event_id": str(e_w6.event_id), "mid_status": d6_mid, "final": d6_fin, "attempt1": w6_a, "attempt2": w6_b, "status": "PASS" if w06_ok else "FAIL"})
    logs.append(f"W06 mid={d6_mid} final={d6_fin} -> {'PASS' if w06_ok else 'FAIL'}")

    # W07: Exhausted retries -> DEAD_LETTER
    e_w7 = _mk_evt("w07_dlq")
    with eng.begin() as c:
        publish_event(c, e_w7)
    def _always_retryable(conn, env):
        if env.event_id == e_w7.event_id:
            raise RetryableConsumerError("injected persistent transient failure")
        return handle_commercial_event(conn, env)
    rp_dlq = RetryPolicy(max_attempts=2, base_delay_seconds=0, max_delay_seconds=0)
    run_worker_once(eng, worker_id="r3b4v-w07-a1", handlers={COMMERCIAL_CONSUMER_ID: _always_retryable}, batch_size=50, retry_policy=rp_dlq)
    with eng.begin() as c:
        c.execute(text("UPDATE events.delivery SET next_attempt_at=clock_timestamp() WHERE event_id=:e AND consumer_id=:cid"), {"e": e_w7.event_id, "cid": COMMERCIAL_CONSUMER_ID})
    run_worker_once(eng, worker_id="r3b4v-w07-a2", handlers={COMMERCIAL_CONSUMER_ID: _always_retryable}, batch_size=50, retry_policy=rp_dlq)
    with eng.connect() as c:
        d7 = dict(c.execute(text("SELECT delivery_id, status, attempt_count FROM events.delivery WHERE event_id=:e AND consumer_id=:cid"), {"e": e_w7.event_id, "cid": COMMERCIAL_CONSUMER_ID}).mappings().one())
    w07_ok = (d7["status"] == "DEAD_LETTER" and d7["attempt_count"] == 2)
    scenarios.append({"id": "W07", "name": "exhausted_retries_dead_letter", "event_id": str(e_w7.event_id), "delivery": {k: str(v) for k, v in d7.items()}, "status": "PASS" if w07_ok else "FAIL"})
    logs.append(f"W07 status={d7['status']} attempts={d7['attempt_count']} -> {'PASS' if w07_ok else 'FAIL'}")

    # W08: Authorized admin requeue (plus unauthorized refusal proof!) -> REAL handle_commercial_event succeeds
    unauth_denied = False
    try:
        with eng.begin() as c:
            requeue_dead_letter(c, delivery_id=d7["delivery_id"], operator_id="viewer.try", reason="unauthorized requeue", operator_role="VIEWER")
    except Exception:
        unauth_denied = True
    with eng.begin() as c:
        rq_ok = requeue_dead_letter(c, delivery_id=d7["delivery_id"], operator_id="ops.lead", reason="R3B.4V admin recovery", operator_role="EVENT_OPERATOR")
    w8_res = run_worker_once(eng, worker_id="r3b4v-w08-requeued", handlers={COMMERCIAL_CONSUMER_ID: handle_commercial_event})
    with eng.connect() as c:
        d8 = dict(c.execute(text("SELECT status, attempt_count FROM events.delivery WHERE delivery_id=:d"), {"d": d7["delivery_id"]}).mappings().one())
        r8_cnt = int(c.execute(text("SELECT count(*) FROM events.consumer_receipt WHERE event_id=:e AND consumer_id=:cid"), {"e": e_w7.event_id, "cid": COMMERCIAL_CONSUMER_ID}).scalar_one())
    w08_ok = (unauth_denied and rq_ok and d8["status"] == "SUCCEEDED" and r8_cnt == 1)
    scenarios.append({"id": "W08", "name": "authorized_admin_requeue_and_process", "unauthorized_role_refused": unauth_denied, "requeued": rq_ok, "worker_result": w8_res, "delivery_after": d8, "receipt_count": r8_cnt, "status": "PASS" if w08_ok else "FAIL"})
    logs.append(f"W08 unauth_denied={unauth_denied} final={d8['status']} receipts={r8_cnt} -> {'PASS' if w08_ok else 'FAIL'}")

    # W09: Zero duplicate receipts or duplicate effects across all worker events
    with eng.connect() as c:
        dup_receipts = int(c.execute(text("SELECT count(*) FROM (SELECT consumer_id, event_id, count(*) c FROM events.consumer_receipt GROUP BY consumer_id, event_id HAVING count(*) > 1) t")).scalar_one())
        dup_deliveries = int(c.execute(text("SELECT count(*) FROM (SELECT consumer_id, event_id, count(*) c FROM events.delivery GROUP BY consumer_id, event_id HAVING count(*) > 1) t")).scalar_one())
    w09_ok = (dup_receipts == 0 and dup_deliveries == 0)
    scenarios.append({"id": "W09", "name": "zero_duplicate_receipts_or_deliveries", "duplicate_receipt_groups": dup_receipts, "duplicate_delivery_groups": dup_deliveries, "status": "PASS" if w09_ok else "FAIL"})
    logs.append(f"W09 dup_receipts={dup_receipts} dup_deliveries={dup_deliveries} -> {'PASS' if w09_ok else 'FAIL'}")

    # W10: Audit-chain validity & persisted state reconciliation
    with eng.connect() as c:
        chain = audit.verify_chain(c)
        rem_dlq = int(c.execute(text("SELECT count(*) FROM events.delivery WHERE status='DEAD_LETTER'")).scalar_one())
    w10_ok = (chain["valid"] is True and rem_dlq == 0)
    scenarios.append({"id": "W10", "name": "audit_chain_and_state_reconciliation", "audit_chain_valid": chain["valid"], "audit_rows": chain["rows"], "remaining_dead_letters": rem_dlq, "status": "PASS" if w10_ok else "FAIL"})
    logs.append(f"W10 chain_valid={chain['valid']} rows={chain['rows']} remaining_dlq={rem_dlq} -> {'PASS' if w10_ok else 'FAIL'}")

    doc = {
        "phase": "UC4 Phase 5.1-R3B.4V2",
        "real_production_consumer_id": COMMERCIAL_CONSUMER_ID,
        "uses_noop_stub_handler": False,
        "all_passed": all(s["status"] == "PASS" for s in scenarios),
        "passed_count": sum(1 for s in scenarios if s["status"] == "PASS"),
        "total_scenarios": len(scenarios),
        "scenarios": scenarios,
    }
    (out_dir / "live-worker-integration-matrix.json").write_text(json.dumps(doc, indent=2, default=str), encoding="utf-8")
    (out_dir / "worker-business-effect-evidence.json").write_text(json.dumps({
        "phase": "UC4 Phase 5.1-R3B.4V2",
        "consumer_id": COMMERCIAL_CONSUMER_ID,
        "w01_negative": scenarios[0],
        "w01_positive": scenarios[1],
        "w05b_rollback_and_single_final_effect": next(s for s in scenarios if s["id"] == "W05B"),
    }, indent=2, default=str), encoding="utf-8")
    (out_dir / "live-worker.log").write_text("\n".join(logs) + "\n", encoding="utf-8")
    return doc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-db-url", default=os.environ.get("DATABASE_URL"))
    ap.add_argument("--output-dir", required=True)
    args = ap.parse_args()
    if not args.base_db_url:
        ap.error("--base-db-url or DATABASE_URL is required")
    if not (UI_DIST / "index.html").is_file():
        raise RuntimeError(f"built UI missing at {UI_DIST}; run `npm run build` in ui/cockpit first")

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "screenshots").mkdir(parents=True, exist_ok=True)
    for stale_f in ("live-worker-w01-neg-browser.json", "live-worker-w01-pos-browser.json"):
        p_st = out_dir / stale_f
        if p_st.exists():
            p_st.unlink()
    pg_info = verify_disposable_pg_instance(args.base_db_url, expected_major=16)

    with OwnedDatabaseHandle(args.base_db_url, prefix="uc4_r3b4v_live") as h:
        db_url = h.db_url
        migrate(db_url, reset=False)
        fx = _populate_all_five_agents(db_url)
        wv, sid = fx["world_version"], fx["store_id"]
        eng = get_engine(db_url)

        # Register real production consumer BEFORE live browser approves so promotion.recommendation.decided.v1 gets a real delivery!
        with eng.begin() as c:
            register_commercial_subscriptions(c)

        # Build commercial p_src once from fx approved promo rec
        with eng.connect() as c:
            ps = c.execute(text("SELECT action, status, currency, recommended_promo_price, fulfilled_units, funding_applied, delta_vs_baseline, incremental_fixed_cost, requires_escalation, content_checksum, evidence_fingerprint FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": UUID(fx["rid_approved"])}).mappings().one()
        p_src = {"action": ps["action"], "source_status": ps["status"], "currency": ps["currency"], "promo_price": str(ps["recommended_promo_price"]), "expected_demand_units": FX.PROMO_DEMAND_UNITS, "available_stock_units": FX.PROMO_AVAILABLE_STOCK, "fulfilled_units": int(ps["fulfilled_units"]), "funding_applied": str(ps["funding_applied"]), "delta_vs_baseline": str(ps["delta_vs_baseline"]), "funding_per_unit": str(FX.PROMO_FUNDING_PER_UNIT), "funding_cap": str(FX.PROMO_FUNDING_CAP), "funding_verified": True, "funding_currency": "GBP", "incremental_fixed_cost": str(ps["incremental_fixed_cost"]), "requires_escalation": bool(ps["requires_escalation"]), "content_checksum": ps["content_checksum"], "evidence_fingerprint": ps["evidence_fingerprint"]}

        live_fx: dict[str, Any] = {
            "world_version": wv,
            "store_id": sid,
            "promo_4dp_approved_id": fx["rid_approved"],
            "comm_approved_id": fx["comm_rec_id"],
            "cmdt_cost_estimate_id": fx["cmdt_cost_estimate_id"],
            "inv_approved_id": fx["inv_rec_id"],
            "comp_approved_id": fx["comp_approved_id"],
            "promo_app": _mint_promo(eng, wv, sid, "app", 1),
            "promo_rej": _mint_promo(eng, wv, sid, "rej", 2),
            "promo_iso_a": _mint_promo(eng, wv, sid, "isoa", 3),
            "promo_iso_b": _mint_promo(eng, wv, sid, "isob", 4),
            "promo_oils_pos": _mint_promo(eng, wv, sid, "oils", 5, category="cooking_oils"),
            "promo_l01": _mint_promo(eng, wv, sid, "l01", 6),
            "promo_l02": _mint_promo(eng, wv, sid, "l02", 7),
            "promo_l03": _mint_promo(eng, wv, sid, "l03", 8),
            "promo_l04_cost": _mint_promo(eng, wv, sid, "l04", 9),
            "promo_l05_price": _mint_promo(eng, wv, sid, "l05", 10),
            "promo_l06_stock": _mint_promo(eng, wv, sid, "l06", 11),
            "promo_l07_hold": _mint_promo(eng, wv, sid, "l07", 12),
            "promo_l08_commit": _mint_promo(eng, wv, sid, "l08", 13),
            "promo_l09_funding": _mint_promo(eng, wv, sid, "l09", 14, with_funding=True),
            "promo_l10_cycle": _mint_promo(eng, wv, sid, "l10", 15),
            "promo_l11_expire": _mint_promo(eng, wv, sid, "l11", 16),
            "promo_l12_superseded": _mint_promo(eng, wv, sid, "l12", 17),
            "promo_l13_budget": _mint_promo(eng, wv, sid, "l13", 18),
            "promo_l15_recover": _mint_promo(eng, wv, sid, "l15", 19),
            "promo_u14_dbl": _mint_promo(eng, wv, sid, "u14", 20),
            "promo_u18_stale": _mint_promo(eng, wv, sid, "u18", 21),
            "promo_u11_delay_ok": _mint_promo(eng, wv, sid, "u11", 22),
            "promo_u12_delay_err": _mint_promo(eng, wv, sid, "u12", 23),
            "promo_u13_nav_away": _mint_promo(eng, wv, sid, "u13", 24),
            "promo_u15_id_chg": _mint_promo(eng, wv, sid, "u15", 25),
            "promo_l14b_auth": _mint_promo(eng, wv, sid, "l14b", 26),
            "comm_pending_app": _mint_comm(eng, wv, fx, p_src, "app"),
            "comm_pending_rej": _mint_comm(eng, wv, fx, p_src, "rej"),
        }
        # Seed coherent W01-POSITIVE fixture on FX.SKU_APP (which already has product, price, stock, sales, forecasts, funding, inventory & commodity refs!)
        # Only missing upstream record was a validated competitive recommendation in recs.recommendation.
        w01_comp_id = uuid4()
        w01_cyc = f"CYC-W01POS-{uuid4().hex[:5]}"
        with eng.begin() as c:
            # Ensure deterministic 7-day trailing sales_daily evidence for FX.SKU_APP (eliminates uuid4() tie-break flakiness when the 1-day horizon forecast run ties on created_at)
            for d_off in range(7):
                sd = FX.AS_OF_DATE - timedelta(days=d_off)
                c.execute(text("""
                    INSERT INTO facts.sales_daily (sku, store_id, sales_date, units, price, source, world_version)
                    VALUES (:sku, :sid, :sd, 15, 10.00, 'live_seed_w01pos', :wv)
                    ON CONFLICT DO NOTHING
                """), {"sku": FX.SKU_APP, "sid": sid, "sd": sd, "wv": wv})
            c.execute(text("""
                INSERT INTO recs.recommendation (
                    id, cycle_id, agent, action_type, scope_key, scope, proposal, evidence,
                    constraints_checked, confidence, narrative, narrative_source, model_versions,
                    data_snapshot_id, as_of_date, schema_version, status, created_at, expires_at
                ) VALUES (
                    :id, :cyc, 'competitive', 'COMPETITIVE_RESPONSE', :skey,
                    CAST(:scope AS jsonb), CAST(:prop AS jsonb), CAST('[]' AS jsonb),
                    CAST('[]' AS jsonb), 0.90, 'W01-POSITIVE competitive match fixture', 'template',
                    CAST('{"engine":"1.1.0"}' AS jsonb), :snap, :od, '1.2.0', 'APPROVED',
                    :cat, :exp
                )
            """), {
                "id": w01_comp_id, "cyc": uuid4(), "skey": f"sku:{FX.SKU_APP}",
                "scope": json.dumps({"sku": FX.SKU_APP, "category": FX.CATEGORY, "name": "R3B2V App SKU"}),
                "prop": json.dumps({"recommended_option": "HOLD", "new_price": "10.00", "current_price": "10.00"}),
                "snap": f"{wv}@2026-11-29#w01pos", "od": FX.AS_OF_DATE,
                "cat": FX.BUSINESS_NOW - timedelta(hours=2), "exp": FX.BUSINESS_NOW + timedelta(days=30),
            })
            create_planning_cycle(c, cycle_id=w01_cyc, world_version=wv, scenario_id=FX.SCENARIO_ID, category=FX.CATEGORY, cycle_start=date(2030, 2, 1), cycle_end=date(2030, 2, 28), budget_limit=Decimal("500.00"))
            sm_w1: dict = {}
            cands_w1 = _build_candidates_from_db(
                c, world_version=wv, scenario_id=FX.SCENARIO_ID, category=FX.CATEGORY,
                business_date=FX.AS_OF_DATE, knowledge_cutoff=FX.BUSINESS_NOW,
                specs=[{
                    "candidate_id": "C-W01-POS", "sku": FX.SKU_APP, "store_scope": sid,
                    "window_start": "2030-02-02", "window_end": "2030-02-09",
                    "promo_price": "9.00", "baseline_fulfilled_units": 80,
                    "expected_demand_units": 150, "incremental_fixed_cost": "20.00",
                }],
                source_inputs_out=sm_w1,
            )
            p_w1 = plan_and_persist_portfolio(
                c, world_version=wv, scenario_id=FX.SCENARIO_ID, category=FX.CATEGORY,
                business_date=FX.AS_OF_DATE, knowledge_cutoff=FX.BUSINESS_NOW,
                candidates=cands_w1, cycle_id=w01_cyc, idempotency_key=f"live-w01pos-{uuid4().hex[:5]}",
                source_inputs_by_candidate_id=sm_w1,
            )
            rid_w1 = UUID(p_w1["recommendation_ids"]["C-W01-POS"])
            chk_w1 = str(c.execute(text("SELECT content_checksum FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": rid_w1}).scalar_one())
        live_fx["promo_w01_pos"] = {"id": str(rid_w1), "chk": chk_w1, "sku": FX.SKU_APP, "cyc": w01_cyc, "comp_ref_id": str(w01_comp_id)}
        # Fresh dedicated inventory.recommendation ID for L08 planning_commitment unique constraint!
        from agents.inventory.graph import AGENT_VERSION as _INV_VER, run_allocation_agent as _run_inv
        from contracts.inventory_recommendations import DonorLocationState as _Donor, RecipientDemandState as _Recip
        from infra import inventory_recommendation_store as _inv_store
        _st_l08 = _run_inv(
            sku=live_fx["promo_l08_commit"]["sku"], world_version=wv, scenario_id=FX.SCENARIO_ID, origin_date=FX.AS_OF_DATE,
            donors=[_Donor(location_id=fx["donor_id"], physical_stock=FX.INV_EXPECTED_PHYSICAL, reserved_stock=0, safety_stock=10, projected_own_demand=10, transfer_cost_per_unit_low=Decimal("0.20"), transfer_cost_per_unit_high=Decimal("0.35"), transit_days=1)],
            recipients=[_Recip(location_id=sid, physical_stock=10, reserved_stock=0, safety_stock=10, scenario_demand=40, unit_contribution_margin=Decimal("4.00"))],
            case_pack_qty=10,
        )
        _r_l08 = _st_l08["recommendations"][0]
        with eng.begin() as c:
            _inv_store.persist_agent_run(c, run_id=_st_l08["run_id"], agent_version=_INV_VER, world_version=wv, origin_date=FX.AS_OF_DATE, policy_version=_r_l08.policy_version, status="SUCCEEDED", scenario_id=FX.SCENARIO_ID, opportunity_count=1, recommendation_count=1)
            _inv_store.persist_recommendation(c, _r_l08, idempotency_key=f"live-l08-inv-{uuid4().hex[:6]}")
        live_fx["l08_inv_rec_id"] = str(_r_l08.recommendation_id)

        api_port = _free_port()
        ui_port = _free_port()
        api_origin = f"http://127.0.0.1:{api_port}"
        ui_origin = f"http://127.0.0.1:{ui_port}"

        api_proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "api.main:app", "--host", "127.0.0.1", "--port", str(api_port), "--log-level", "warning"],
            env={**os.environ, "DATABASE_URL": db_url, "AUTH_MODE": "demo", "UI_ORIGIN": ui_origin},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        ui_srv = _make_proxy_server(UI_DIST, api_origin, ui_port, eng=eng, live_fx=live_fx)
        ui_thread = threading.Thread(target=ui_srv.serve_forever, daemon=True)
        ui_thread.start()
        try:
            api_status = _wait_http(f"{api_origin}/api/health")
            ui_status = _wait_http(f"{ui_origin}/")
            proxy_status = _wait_http(f"{ui_origin}/api/health")
            env_manifest = {
                "phase": "UC4 Phase 5.1-R3B.4V",
                "postgres": pg_info,
                "owned_database": h.db_name,
                "migrations_applied": 31,
                "api_pid": api_proc.pid,
                "api_origin": api_origin,
                "api_health_status": api_status,
                "ui_server_port": ui_port,
                "ui_origin": ui_origin,
                "ui_root_status": ui_status,
                "ui_proxy_health_status": proxy_status,
                "real_worker_consumer_id": COMMERCIAL_CONSUMER_ID,
                "browsers_requested": ["chromium"],
                "browsers_unavailable_locally": ["firefox", "webkit"],
                "fixtures": live_fx,
            }
            (out_dir / "live-env-manifest.json").write_text(json.dumps(env_manifest, indent=2), encoding="utf-8")
            (out_dir / "live-fixtures.json").write_text(json.dumps(live_fx, indent=2), encoding="utf-8")

            pw_env = {
                **os.environ,
                "LIVE_BASE_URL": ui_origin,
                "LIVE_API_URL": api_origin,
                "LIVE_FIXTURES_FILE": str(out_dir / "live-fixtures.json"),
                "LIVE_OUT_DIR": str(out_dir),
            }
            pw_res = subprocess.run(
                [resolve_npx(), "playwright", "test", "e2e-live/live-fullstack.spec.ts", "--config=playwright.live.config.ts", "--reporter=list,json"],
                cwd=str(REPO_ROOT / "ui" / "cockpit"),
                env=pw_env,
                capture_output=True, text=True, check=False,
            )
            (out_dir / "playwright-live.log").write_text(pw_res.stdout + "\n" + pw_res.stderr, encoding="utf-8")
            print(pw_res.stdout)
            if pw_res.returncode != 0:
                print(pw_res.stderr, file=sys.stderr)

            # Read browser W01-NEGATIVE & W01-POSITIVE results written by Playwright spec
            b_w01_neg_file = out_dir / "live-worker-w01-neg-browser.json"
            b_w01_pos_file = out_dir / "live-worker-w01-pos-browser.json"
            browser_w01_neg = json.loads(b_w01_neg_file.read_text(encoding="utf-8")) if b_w01_neg_file.exists() else None
            browser_w01_pos = json.loads(b_w01_pos_file.read_text(encoding="utf-8")) if b_w01_pos_file.exists() else None
            worker_rep = _run_real_worker_matrix(eng, fx, live_fx, browser_w01_neg, browser_w01_pos, out_dir)

            # Independent post-run DB audit across ALL live browser workflows
            with eng.connect() as c:
                st_app = str(c.execute(text("SELECT status FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": UUID(live_fx["promo_app"]["id"])}).scalar_one())
                st_rej = str(c.execute(text("SELECT status FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": UUID(live_fx["promo_rej"]["id"])}).scalar_one())
                res_rej = str(c.execute(text("SELECT status FROM promotion.budget_reservation WHERE recommendation_id=:id"), {"id": UUID(live_fx["promo_rej"]["id"])}).scalar_one())
                st_comm_app = str(c.execute(text("SELECT status FROM commercial.recommendation WHERE recommendation_id=:id"), {"id": UUID(live_fx["comm_pending_app"]["id"])}).scalar_one())
                st_comm_rej = str(c.execute(text("SELECT status FROM commercial.recommendation WHERE recommendation_id=:id"), {"id": UUID(live_fx["comm_pending_rej"]["id"])}).scalar_one())
                dec_u14 = int(c.execute(text("SELECT count(*) FROM promotion.decision WHERE recommendation_id=:id"), {"id": UUID(live_fx["promo_u14_dbl"]["id"])}).scalar_one())
                dec_l15 = int(c.execute(text("SELECT count(*) FROM promotion.decision WHERE recommendation_id=:id"), {"id": UUID(live_fx["promo_l15_recover"]["id"])}).scalar_one())
                chain = audit.verify_chain(c)
            post_db = {
                "promo_app_status": st_app,
                "promo_rej_status": st_rej,
                "promo_rej_reservation": res_rej,
                "comm_pending_app_status": st_comm_app,
                "comm_pending_rej_status": st_comm_rej,
                "u14_double_click_decision_count": dec_u14,
                "l15_recovery_decision_count": dec_l15,
                "audit_chain_valid": chain["valid"],
                "audit_rows": chain["rows"],
            }
            post_ok = (
                st_app == "APPROVED"
                and st_rej == "REJECTED"
                and res_rej == "RELEASED"
                and st_comm_app == "APPROVED"
                and st_comm_rej == "REJECTED"
                and dec_u14 == 1
                and dec_l15 == 1
                and chain["valid"]
            )
            (out_dir / "live-post-db-verification.json").write_text(json.dumps({"all_passed": post_ok, **post_db}, indent=2), encoding="utf-8")

            ok_all = (pw_res.returncode == 0) and worker_rep["all_passed"] and post_ok
            print(f"LIVE_FULLSTACK_V2_OK={ok_all} PW_RC={pw_res.returncode} WORKER_OK={worker_rep['all_passed']} ({worker_rep['passed_count']}/{worker_rep['total_scenarios']}) POST_DB_OK={post_ok}")
            return 0 if ok_all else 1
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
