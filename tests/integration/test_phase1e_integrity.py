"""Phase 1E integration tests against real FastAPI + PostgreSQL 16 (disposable test DB).

Covers:
- Forward migration 003 upgrade from v1 with preserved history
- Bounded SQL query count in gather() (no per-SKU queries)
- Quarantine of incomplete sales history & missing own price without losing unrelated SKUs
- Legitimate zero sales distinguished from missing sales history
- Infeasible fallback HOLD excluded from approvable queue and audited
- Frozen policy snapshot unaffected by mid-cycle policy mutation
- Exact replay idempotency vs changed-evidence durable revision conflict (approved history immutable)
- Concurrent approve/reject on two connections -> exactly one decision + one audit row
- Audit append failure rollback
- Strict status code precedence (403 default deny / role / scope / unknown principal,
  422 malformed / missing checksum on fresh pending / missing risk ack,
  409 mismatch / stale price / stale policy / overlap / already decided / expired,
  503 missing clock)
- Client actor spoofing ignored
- Display-only field changes never break shown_checksum
- Authorized rejection of blocked pending item allowed
- Read-after-restart & audit chain continuity
"""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text

from agents.competitive import data, graph
from api import repo
from api.main import create_app, get_principal
from db.migrate import MIGRATIONS_DIR, migrate
from infra import audit
from infra.auth import DEMO_HEADER, Principal
from infra.db import get_engine
from infra.settings import get_settings
from policy import load_policy_snapshot, snapshot_from_dict

pytestmark = pytest.mark.integration

AS_OF = date(2026, 11, 29)
MANAGER = Principal("simulated:demo.pricing.manager", "pricing_manager", None, simulated=True)
OILS_ONLY = Principal("simulated:demo.oils.manager", "pricing_manager", frozenset({"cooking_oils"}), simulated=True)
VIEWER = Principal("simulated:demo.viewer", "viewer", None, simulated=True)


def _client(db_url: str, principal: Principal | None = MANAGER, *, auth_mode: str | None = None) -> TestClient:
    app = create_app(db_url, auth_mode=auth_mode)
    if principal is not None and auth_mode is None:
        app.dependency_overrides[get_principal] = lambda: principal
    return TestClient(app)


def _reset_recs(db_url: str) -> None:
    with get_engine(db_url).begin() as conn:
        conn.execute(text("TRUNCATE recs.revision_conflict, decisions.approval, recs.recommendation CASCADE"))


def _insert_custom_rec(
    db_url: str,
    *,
    sku: str = "OIL-001",
    category: str = "cooking_oils",
    competitor_id: str = "DISC",
    recommended_option: str = "HOLD",
    current_price: str = "1.00",
    new_price: str = "1.00",
    unit_cost: str = "0.80",
    options: list[dict] | None = None,
    constraints_checked: list[dict] | None = None,
    has_feasible_option: bool = True,
    depends_on_unvalidated_assumption: bool = False,
    policy_sha256: str | None = None,
    rec_ev_fp: str | None = None,
    expires_at: datetime | None = None,
    as_of_date: date = AS_OF,
) -> str:
    # Also check scope_key matches sku=...|competitor=... and seed valid evidence fingerprint if not passed
    rid = uuid4()
    exp = expires_at or datetime(2026, 12, 6, 23, 59, 0, tzinfo=UTC)
    opts = options if options is not None else [
        {"name": recommended_option, "new_price": new_price, "margin_pct": "20.00",
         "passes_guardrails": has_feasible_option}
    ]
    checks = constraints_checked if constraints_checked is not None else [
        {"rule_id": f"{recommended_option}:MARGIN_FLOOR", "passed": has_feasible_option, "detail": "margin check"},
        {"rule_id": f"{recommended_option}:MAX_PRICE_STEP", "passed": True, "detail": "step check"},
    ]
    proposal = {
        "proposal_schema_version": "1.1.0",
        "recommended_option": recommended_option,
        "current_price": current_price,
        "new_price": new_price,
        "competitor_price": "0.89",
        "competitor_pack": "1.000",
        "our_pack": "1.000",
        "unit_cost": unit_cost,
        "gap_pct": "12.36",
        "gap_threshold_pct": "6.0",
        "persistent_days": 5,
        "horizon_days": 28,
        "gap_history_pct": ["12.36"] * 5,
        "has_feasible_option": has_feasible_option,
        "depends_on_unvalidated_assumption": depends_on_unvalidated_assumption,
        "options": opts,
    }
    if policy_sha256 is not None:
        proposal["policy_sha256"] = policy_sha256
    if rec_ev_fp is not None:
        proposal["recommendation_evidence_fingerprint"] = rec_ev_fp
    with get_engine(db_url).begin() as conn:
        conn.execute(text("""
            INSERT INTO recs.recommendation
              (id, cycle_id, agent, action_type, scope_key, scope, proposal, evidence,
               constraints_checked, confidence, narrative, narrative_source, model_versions,
               data_snapshot_id, as_of_date, schema_version, status, expires_at, policy_sha256,
               recommendation_evidence_fingerprint)
            VALUES
              (:id, :cid, 'competitive', 'COMPETITIVE_RESPONSE', :sk,
               CAST(:scope AS jsonb), CAST(:proposal AS jsonb), '[{"kind":"signal","ref":"test"}]'::jsonb,
               CAST(:checks AS jsonb), 0.90, 'test', 'template', '["engines.competitive@1.1.0"]'::jsonb,
               'mock@2026-11-29', :as_of, '1.0.0', 'PENDING', :exp, :psha, :efp)"""), {
            "id": rid,
            "cid": uuid4(),
            "sk": f"sku={sku}|competitor={competitor_id}|t={rid.hex[:6]}",
            "scope": json.dumps({"sku": sku, "name": f"Test {sku}", "category": category,
                                 "competitor_id": competitor_id, "is_kvi": False}),
            "proposal": json.dumps(proposal),
            "checks": json.dumps(checks),
            "as_of": as_of_date,
            "exp": exp,
            "psha": policy_sha256,
            "efp": rec_ev_fp,
        })
    return str(rid)


# ---------- 1. Bounded SQL queries ----------
def test_gather_uses_bounded_sql_queries(seeded_db):
    eng = get_engine(seeded_db)
    count = 0

    def _before_exec(conn, cursor, statement, parameters, context, executemany):
        nonlocal count
        if statement.lstrip().upper().startswith("SELECT"):
            count += 1

    event.listen(eng, "before_cursor_execute", _before_exec)
    try:
        with eng.connect() as conn:
            g = data.gather(conn, AS_OF, 14, 14)
    finally:
        event.remove(eng, "before_cursor_execute", _before_exec)
    assert len(g["products"]) == 20
    assert count <= 6, f"expected bounded SQL (no per-SKU queries), saw {count} SELECTs"
    assert len(g["data_fingerprint"]) == 64


# ---------- 2. Sales coverage: zero sales vs missing history ----------
def test_quarantine_incomplete_sales_without_losing_unrelated_skus(seeded_db):
    eng = get_engine(seeded_db)
    # Remove one sales row for OIL-001 inside a rolled-back transaction -> verify gather detects gap
    with eng.begin() as conn:
        conn.execute(text("""
            DELETE FROM facts.sales_daily
            WHERE sku = 'OIL-001' AND sales_date = :d AND store_id = (SELECT min(store_id) FROM core.store)"""),
            {"d": AS_OF})
        g = data.gather(conn, AS_OF, 14, 14)
        state = graph.compute_node({"as_of": AS_OF, "gathered": g, "policy_snapshot": load_policy_snapshot("competitive")})
        # Roll back immediately so seeded_db stays clean
        conn.rollback()

    q_reasons = {(q["sku"], q["reason"]) for q in state["quarantined"]}
    assert ("OIL-001", "INCOMPLETE_SALES_HISTORY") in q_reasons
    assert state["quarantine_counts"].get("INCOMPLETE_SALES_HISTORY", 0) >= 1
    # Unrelated SKU OIL-002 is still evaluated and kept!
    assert any(c["sku"] == "OIL-002" for c in state["candidates"])


def test_legitimate_zero_sales_with_full_coverage_not_quarantined(seeded_db):
    eng = get_engine(seeded_db)
    with eng.begin() as conn:
        conn.execute(text("""
            UPDATE facts.sales_daily SET units = 0
            WHERE sku = 'OIL-001' AND sales_date BETWEEN :s AND :d"""),
            {"s": AS_OF - timedelta(days=13), "d": AS_OF})
        g = data.gather(conn, AS_OF, 14, 14)
        conn.rollback()
    assert g["sales_coverage"]["OIL-001"]["complete"] is True
    assert g["units_per_day"]["OIL-001"] == 0.0


# ---------- 3. Infeasible fallback HOLD blocked from PENDING queue ----------
def test_infeasible_fallback_never_enters_pending_queue(seeded_db):
    eng = get_engine(seeded_db)
    _reset_recs(seeded_db)
    # Build a synthetic gathered payload where OIL-001 costs £0.90 at £1.00 price vs £0.89 rival
    # -> margin 10% < 15% floor for ALL options!
    snap = load_policy_snapshot("competitive")
    with eng.connect() as conn:
        g = data.gather(conn, AS_OF, 14, 14)
    g["products"] = [dict(p) for p in g["products"] if p["sku"] == "OIL-001"]
    g["products"][0]["our_price"] = Decimal("1.00")
    g["products"][0]["cost"] = Decimal("0.90")
    g["products"][0]["pack_size"] = Decimal("1.000")
    g["our_price_series"] = {
        "OIL-001": [{"price_date": AS_OF - timedelta(days=i), "price": Decimal("1.00")} for i in range(14)]
    }
    g["competitor_series"] = {
        ("OIL-001", "DISC"): [
            {"competitor_id": "DISC", "sku": "OIL-001", "price_date": AS_OF - timedelta(days=i),
             "price": Decimal("0.89"), "pack_size": Decimal("1.000")}
            for i in range(14)
        ]
    }
    state = graph.compute_node({"as_of": AS_OF, "gathered": g, "policy_snapshot": snap})
    assert state["candidates"] == []
    assert len(state["blocked"]) == 1
    assert state["blocked"][0]["sku"] == "OIL-001"
    emitted_state = graph.emit_node({**state, "db_url": seeded_db, "cycle_id": uuid4(), "as_of": AS_OF})
    assert emitted_state["emitted"] == []
    assert emitted_state["blocked_logged"] == 1
    with eng.connect() as conn:
        n_pending = conn.execute(text("SELECT count(*) FROM recs.recommendation WHERE status='PENDING'")).scalar()
        n_audit = conn.execute(text(
            "SELECT count(*) FROM audit.log WHERE action='RECOMMENDATION_BLOCKED_INFEASIBLE'")).scalar()
    assert n_pending == 0 and n_audit >= 1


# ---------- 4. Frozen policy snapshot mid-cycle ----------
def test_mid_cycle_policy_mutation_does_not_affect_run(seeded_db):
    snap = load_policy_snapshot("competitive")
    mutated = snap.as_mutable_dict()
    mutated["gap_threshold_pct"] = 99.0  # would suppress everything if re-read mid-cycle
    mutated_snap = snapshot_from_dict("competitive", mutated)
    _reset_recs(seeded_db)
    state_in = {"as_of": AS_OF, "cycle_id": uuid4(), "db_url": seeded_db,
                "policy_snapshot": snap, "policy": snap.as_mutable_dict(), "errors": []}
    s1 = {**state_in, **graph.gather_node(state_in)}
    # Simulate caller changing policy dict externally
    s1["policy"]["gap_threshold_pct"] = 99.0
    s2 = {**s1, **graph.compute_node(s1)}
    assert len(s2["candidates"]) == 10
    assert mutated_snap.sha256 != snap.sha256


# ---------- 5. Exact replay vs changed-evidence revision conflict ----------
def test_exact_replay_skips_and_changed_evidence_records_revision_conflict(seeded_db):
    _reset_recs(seeded_db)
    first = graph.run(AS_OF, db_url=seeded_db, llm=None)
    assert len(first["emitted"]) == 10

    # Exact replay skips cleanly
    replay = graph.run(AS_OF, db_url=seeded_db, llm=None)
    assert replay["emitted"] == []
    assert replay["skipped_duplicates"] == 10
    assert replay["revision_conflicts"] == []

    # Approve one recommendation first, then rerun with changed policy snapshot
    client = _client(seeded_db)
    target = client.get("/api/recommendations", params={"status": "PENDING"}).json()[0]
    detail = client.get(f"/api/recommendations/{target['id']}").json()
    res = client.post(
        f"/api/recommendations/{target['id']}/approve",
        json={
            "reason": "Approved baseline review",
            "shown_checksum": detail["shown_checksum"],
            "acknowledge_unvalidated_assumptions": bool(detail.get("requires_risk_ack")),
        },
    )
    assert res.status_code == 200

    # Rerun same day with modified policy (e.g., hold_weekly_erosion_pct=2.0) -> revision conflict!
    base_pol = load_policy_snapshot("competitive").as_mutable_dict()
    base_pol["hold_weekly_erosion_pct"] = 2.0
    changed_snap = snapshot_from_dict("competitive", base_pol)
    rerun = graph.run(AS_OF, db_url=seeded_db, llm=None, policy_snapshot=changed_snap)
    assert rerun["emitted"] == []
    assert len(rerun["revision_conflicts"]) == 10

    # Approved record MUST remain APPROVED and unmodified in place!
    with get_engine(seeded_db).connect() as conn:
        row = conn.execute(text(
            "SELECT status, policy_sha256 FROM recs.recommendation WHERE id = :id"), {"id": target["id"]}).one()
        n_conf = conn.execute(text(
            "SELECT count(*) FROM recs.revision_conflict WHERE existing_recommendation_id = :id AND status = 'OPEN'"),
            {"id": target["id"]}).scalar()
    assert row.status == "APPROVED"
    assert row.policy_sha256 == load_policy_snapshot("competitive").sha256
    assert n_conf == 1

    # Another PENDING item with open revision conflict cannot be approved!
    pending = client.get("/api/recommendations", params={"status": "PENDING"}).json()[0]
    pd = client.get(f"/api/recommendations/{pending['id']}").json()
    assert pd["approvable"] is False
    assert pd["revision_conflict"] is not None
    blocked_appr = client.post(
        f"/api/recommendations/{pending['id']}/approve",
        json={"reason": "Trying stale approval", "shown_checksum": pd["shown_checksum"]},
    )
    assert blocked_appr.status_code == 409


# ---------- 6. Auth fail-closed, roles, category scope, actor spoofing ----------
def test_auth_deny_by_default_and_role_category_guards(seeded_db):
    _reset_recs(seeded_db)
    with get_engine(seeded_db).connect() as conn:
        oil_p = conn.execute(text(
            "SELECT price FROM facts.our_price WHERE sku='OIL-001' ORDER BY price_date DESC LIMIT 1")).scalar_one()
        oil_c = conn.execute(text("SELECT cost FROM core.product WHERE sku='OIL-001'")).scalar_one()
    rid_oil = _insert_custom_rec(
        seeded_db, sku="OIL-001", category="cooking_oils", current_price=str(oil_p), new_price=str(oil_p), unit_cost=str(oil_c)
    )
    rid_snk = _insert_custom_rec(seeded_db, sku="SNK-001", category="snacks")

    # Default AUTH_MODE=deny (no override) -> 403
    deny_client = _client(seeded_db, principal=None, auth_mode="deny")
    assert deny_client.post(f"/api/recommendations/{rid_oil}/approve", json={"reason": "Denied"}).status_code == 403
    assert deny_client.get("/api/me").status_code == 403

    # Unknown demo principal -> 403
    demo_client = _client(seeded_db, principal=None, auth_mode="demo")
    r_unk = demo_client.post(
        f"/api/recommendations/{rid_oil}/approve",
        headers={DEMO_HEADER: "attacker.unknown"},
        json={"reason": "Spoofed"},
    )
    assert r_unk.status_code == 403

    # Viewer role -> 403
    viewer_client = _client(seeded_db, principal=VIEWER)
    chk = viewer_client.get(f"/api/recommendations/{rid_oil}").json()["shown_checksum"]
    assert viewer_client.post(
        f"/api/recommendations/{rid_oil}/approve",
        json={"reason": "Viewer cannot decide", "shown_checksum": chk},
    ).status_code == 403

    # Category-scoped manager rejected on snacks (403)
    oils_client = _client(seeded_db, principal=OILS_ONLY)
    snk_chk = oils_client.get(f"/api/recommendations/{rid_snk}").json()["shown_checksum"]
    assert oils_client.post(
        f"/api/recommendations/{rid_snk}/approve",
        json={"reason": "Out of scope", "shown_checksum": snk_chk},
    ).status_code == 403

    # Client actor spoofing ignored; server records principal.actor_id
    oil_chk = oils_client.get(f"/api/recommendations/{rid_oil}").json()["shown_checksum"]
    ok = oils_client.post(
        f"/api/recommendations/{rid_oil}/approve",
        json={"reason": "In scope oil", "actor": "spoofed.ceo", "shown_checksum": oil_chk},
    )
    assert ok.status_code == 200
    assert ok.json()["actor"] == OILS_ONLY.actor_id


# ---------- 7. Checksum precedence, missing clock 503, display-only stability ----------
def test_checksum_precedence_and_missing_clock_503(seeded_db, monkeypatch):
    _reset_recs(seeded_db)
    rid = _insert_custom_rec(seeded_db, sku="OIL-001", category="cooking_oils", current_price="1.00", new_price="1.00")
    client = _client(seeded_db)
    detail = client.get(f"/api/recommendations/{rid}").json()
    chk = detail["shown_checksum"]

    # Display-only changes must not change checksum
    mutated_display = {**detail, "status": "APPROVED", "is_expired": True, "business_now": "2099-01-01T00:00:00+00:00",
                       "approvable": False, "blocked_reason": "display change", "stale_reasons": ["x"]}
    assert repo.checksum(mutated_display) == chk

    # Malformed checksum -> 422
    assert client.post(
        f"/api/recommendations/{rid}/approve",
        json={"reason": "Bad hash", "shown_checksum": "not-hex"},
    ).status_code == 422

    # Missing checksum on fresh PENDING -> 422 for both approve & reject, zero writes
    assert client.post(f"/api/recommendations/{rid}/approve", json={"reason": "No checksum"}).status_code == 422
    assert client.post(f"/api/recommendations/{rid}/reject", json={"reason": "No checksum"}).status_code == 422

    # Mismatched valid-format checksum -> 409, zero writes
    assert client.post(
        f"/api/recommendations/{rid}/approve",
        json={"reason": "Wrong hash", "shown_checksum": "0" * 64},
    ).status_code == 409

    # Missing business clock -> 503, zero writes
    monkeypatch.setattr(repo.clock, "business_now", lambda conn: None)
    assert client.post(
        f"/api/recommendations/{rid}/approve",
        json={"reason": "No clock", "shown_checksum": chk},
    ).status_code == 503

    with get_engine(seeded_db).connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM decisions.approval WHERE recommendation_id = :id"),
                            {"id": rid}).scalar() == 0
        assert conn.execute(text("SELECT status FROM recs.recommendation WHERE id = :id"),
                            {"id": rid}).scalar() == "PENDING"


# ---------- 8. Revalidation: blocked, stale price, stale policy, overlap, risk ack ----------
def test_approval_revalidation_and_authorized_reject_of_blocked(seeded_db):
    _reset_recs(seeded_db)
    client = _client(seeded_db)

    # Blocked/infeasible item: APPROVE -> 409, authorized REJECT -> 200
    rid_blocked = _insert_custom_rec(
        seeded_db, sku="OIL-001", recommended_option="HOLD", current_price="1.00", new_price="1.00",
        unit_cost="0.90", has_feasible_option=False,
    )
    chk_b = client.get(f"/api/recommendations/{rid_blocked}").json()["shown_checksum"]
    assert client.post(
        f"/api/recommendations/{rid_blocked}/approve",
        json={"reason": "Try approve blocked", "shown_checksum": chk_b},
    ).status_code == 409
    assert client.post(
        f"/api/recommendations/{rid_blocked}/reject",
        json={"reason": "Reject blocked item", "shown_checksum": chk_b},
    ).status_code == 200

    # Stale policy snapshot -> APPROVE 409
    rid_pol = _insert_custom_rec(
        seeded_db, sku="OIL-001", current_price="3.29", new_price="3.29", unit_cost="2.00",
        policy_sha256="a" * 64,
    )
    chk_p = client.get(f"/api/recommendations/{rid_pol}").json()["shown_checksum"]
    assert client.post(
        f"/api/recommendations/{rid_pol}/approve",
        json={"reason": "Stale policy", "shown_checksum": chk_p},
    ).status_code == 409

    # Changed current shelf price vs live facts.our_price -> APPROVE 409
    rid_price = _insert_custom_rec(
        seeded_db, sku="OIL-001", current_price="9.99", new_price="9.99", unit_cost="2.00",
    )
    chk_pr = client.get(f"/api/recommendations/{rid_price}").json()["shown_checksum"]
    assert client.post(
        f"/api/recommendations/{rid_price}/approve",
        json={"reason": "Price moved", "shown_checksum": chk_pr},
    ).status_code == 409

    # Absent/incomplete checks on structured recommendation -> APPROVE 409
    rid_inc = _insert_custom_rec(
        seeded_db, sku="OIL-001", current_price="3.29", new_price="3.29", unit_cost="2.00",
        constraints_checked=[{"rule_id": "HOLD:MARGIN_FLOOR", "passed": True, "detail": "ok"}],  # missing MAX_PRICE_STEP
    )
    chk_i = client.get(f"/api/recommendations/{rid_inc}").json()["shown_checksum"]
    assert client.post(
        f"/api/recommendations/{rid_inc}/approve",
        json={"reason": "Incomplete checks", "shown_checksum": chk_i},
    ).status_code == 409

    # Inconsistent proposal (recommended_option price mismatch) -> APPROVE 409
    rid_bad = _insert_custom_rec(
        seeded_db, sku="OIL-001", recommended_option="MATCH", current_price="3.29", new_price="2.99", unit_cost="2.00",
        options=[{"name": "MATCH", "new_price": "2.89", "margin_pct": "30.80", "passes_guardrails": True}],
    )
    chk_bad = client.get(f"/api/recommendations/{rid_bad}").json()["shown_checksum"]
    assert client.post(
        f"/api/recommendations/{rid_bad}/approve",
        json={"reason": "Inconsistent", "shown_checksum": chk_bad},
    ).status_code == 409

    # Assumption-dependent approval requires explicit acknowledgement (422 -> 200)
    with get_engine(seeded_db).connect() as conn:
        live_oil1_price = conn.execute(text(
            "SELECT price FROM facts.our_price WHERE sku='OIL-001' ORDER BY price_date DESC LIMIT 1")).scalar_one()
        live_oil1_cost = conn.execute(text("SELECT cost FROM core.product WHERE sku='OIL-001'")).scalar_one()
    rid_ack = _insert_custom_rec(
        seeded_db, sku="OIL-001", current_price=str(live_oil1_price), new_price=str(live_oil1_price),
        unit_cost=str(live_oil1_cost), depends_on_unvalidated_assumption=True,
    )
    chk_ack = client.get(f"/api/recommendations/{rid_ack}").json()["shown_checksum"]
    assert client.post(
        f"/api/recommendations/{rid_ack}/approve",
        json={"reason": "Without ack", "shown_checksum": chk_ack},
    ).status_code == 422
    ok_ack = client.post(
        f"/api/recommendations/{rid_ack}/approve",
        json={"reason": "With explicit ack", "shown_checksum": chk_ack, "acknowledge_unvalidated_assumptions": True},
    )
    assert ok_ack.status_code == 200
    assert ok_ack.json()["message"] == "Decision recorded. No store price changed."


# ---------- 9. Overlapping same-SKU national price change across competitors ----------
def test_overlapping_same_sku_national_price_blocked_across_competitors(seeded_db):
    _reset_recs(seeded_db)
    client = _client(seeded_db)
    with get_engine(seeded_db).connect() as conn:
        price = conn.execute(text(
            "SELECT price FROM facts.our_price WHERE sku='OIL-001' ORDER BY price_date DESC LIMIT 1")).scalar_one()
        cost = conn.execute(text("SELECT cost FROM core.product WHERE sku='OIL-001'")).scalar_one()
    # Slight safe cut that passes both 15% margin floor and 12% step cap
    proposed = (price - Decimal("0.10")).quantize(Decimal("0.01"))
    snap = load_policy_snapshot("competitive")
    pol_sha = snap.sha256
    with get_engine(seeded_db).connect() as conn:
        live_ev = data.gather_sku_evidence(conn, "OIL-001", AS_OF, snap.data["lookback_days"], snap.data["sales_window_days"])
    # Temporarily compute matching live evidence fingerprint (with winning competitor DISC)
    ev_fp = data.compute_recommendation_evidence_fingerprint(
        product=live_ev["product"],
        our_price_series=live_ev["our_price_series"],
        competitor_series=live_ev["competitor_series"],
        sales_rows=live_ev["sales_rows"],
        sales_coverage=live_ev["sales_coverage"],
        store_count=live_ev["store_count"],
        window=live_ev["window"],
        sales_window=live_ev["sales_window"],
        policy_sha256=pol_sha,
        engine_version="engines.competitive@1.1.0",
        seed=snap.data["monte_carlo"]["seed"],
        assumptions={
            "kvi_halo_margin_per_extra_unit_gbp": str(snap.data["kvi_halo_margin_per_extra_unit_gbp"]),
            "kvi_elasticity_multiplier": str(snap.data["kvi_elasticity_multiplier"]),
            "hold_weekly_erosion_pct": str(snap.data["hold_weekly_erosion_pct"]),
        },
    )
    rid_disc = _insert_custom_rec(
        seeded_db, sku="OIL-001", competitor_id="DISC", recommended_option="MATCH",
        current_price=str(price), new_price=str(proposed), unit_cost=str(cost),
        policy_sha256=pol_sha, rec_ev_fp=ev_fp,
    )
    rid_main = _insert_custom_rec(
        seeded_db, sku="OIL-001", competitor_id="MAIN", recommended_option="MATCH",
        current_price=str(price), new_price=str(proposed), unit_cost=str(cost),
        policy_sha256=pol_sha, rec_ev_fp=ev_fp,
    )
    c1 = client.get(f"/api/recommendations/{rid_disc}").json()["shown_checksum"]
    c2 = client.get(f"/api/recommendations/{rid_main}").json()["shown_checksum"]
    assert client.post(
        f"/api/recommendations/{rid_disc}/approve",
        json={"reason": "Match DISC", "shown_checksum": c1},
    ).status_code == 200
    overlap = client.post(
        f"/api/recommendations/{rid_main}/approve",
        json={"reason": "Match MAIN too", "shown_checksum": c2},
    )
    assert overlap.status_code == 409
    err_detail = overlap.json()["detail"]
    assert isinstance(err_detail, dict)
    assert "overlapping" in err_detail["message"].lower()
    assert "OVERLAPPING_NATIONAL_PRICE_APPROVAL" in err_detail["reason_codes"]


# ---------- 10. Concurrent approve/reject on two connections ----------
def test_concurrent_approve_reject_produces_exactly_one_decision(seeded_db):
    _reset_recs(seeded_db)
    with get_engine(seeded_db).connect() as conn:
        price = conn.execute(text(
            "SELECT price FROM facts.our_price WHERE sku='OIL-001' ORDER BY price_date DESC LIMIT 1")).scalar_one()
        cost = conn.execute(text("SELECT cost FROM core.product WHERE sku='OIL-001'")).scalar_one()
    rid = _insert_custom_rec(
        seeded_db, sku="OIL-001", current_price=str(price), new_price=str(price), unit_cost=str(cost),
    )
    chk = _client(seeded_db).get(f"/api/recommendations/{rid}").json()["shown_checksum"]

    eng1 = create_engine(seeded_db, future=True)
    eng2 = create_engine(seeded_db, future=True)

    def _run(eng, outcome):
        try:
            repo.decide(eng, uuid_from(rid), outcome, f"simulated:{outcome.lower()}", "Concurrent click", chk)
            return ("OK", outcome)
        except repo.Conflict:
            return ("CONFLICT", outcome)

    def uuid_from(s):
        from uuid import UUID
        return UUID(s)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_run, eng1, "APPROVED")
            f2 = pool.submit(_run, eng2, "REJECTED")
            results = [f1.result(), f2.result()]
    finally:
        eng1.dispose()
        eng2.dispose()

    statuses = sorted(r[0] for r in results)
    assert statuses == ["CONFLICT", "OK"], f"expected one winner and one conflict, got {results}"
    with get_engine(seeded_db).connect() as conn:
        n_dec = conn.execute(text("SELECT count(*) FROM decisions.approval WHERE recommendation_id = :id"),
                             {"id": rid}).scalar()
        n_aud = conn.execute(text(
            "SELECT count(*) FROM audit.log WHERE subject = :s "
            "AND action IN ('RECOMMENDATION_APPROVED', 'RECOMMENDATION_REJECTED')"),
            {"s": f"recommendation:{rid}"}).scalar()
        chain_ok = audit.verify_chain(conn)["valid"]
    assert n_dec == 1 and n_aud == 1 and chain_ok


# ---------- 11. Injected audit append failure rolls back decision ----------
def test_audit_append_failure_rolls_back_decision(seeded_db, monkeypatch):
    _reset_recs(seeded_db)
    with get_engine(seeded_db).connect() as conn:
        price = conn.execute(text(
            "SELECT price FROM facts.our_price WHERE sku='OIL-001' ORDER BY price_date DESC LIMIT 1")).scalar_one()
        cost = conn.execute(text("SELECT cost FROM core.product WHERE sku='OIL-001'")).scalar_one()
    rid = _insert_custom_rec(
        seeded_db, sku="OIL-001", current_price=str(price), new_price=str(price), unit_cost=str(cost),
    )
    chk = _client(seeded_db).get(f"/api/recommendations/{rid}").json()["shown_checksum"]

    def _boom(*args, **kwargs):
        raise RuntimeError("injected audit failure")

    monkeypatch.setattr(repo.audit, "append", _boom)
    with pytest.raises(RuntimeError, match="injected audit failure"):
        from uuid import UUID
        repo.decide(get_engine(seeded_db), UUID(rid), "APPROVED", MANAGER.actor_id, "Should roll back", chk)

    with get_engine(seeded_db).connect() as conn:
        n_dec = conn.execute(text("SELECT count(*) FROM decisions.approval WHERE recommendation_id = :id"),
                             {"id": rid}).scalar()
        status = conn.execute(text("SELECT status FROM recs.recommendation WHERE id = :id"),
                              {"id": rid}).scalar()
        chain_ok = audit.verify_chain(conn)["valid"]
    assert n_dec == 0 and status == "PENDING" and chain_ok


# ---------- 12. Migration 003 upgrade from v1 preserves existing history ----------
def test_migration_003_upgrades_v1_and_preserves_history(seeded_db):
    # Apply only 001 and 002 on a clean reset, insert v1 history, then run migrate() to apply 003
    eng = get_engine(seeded_db)
    with eng.begin() as conn:
        for schema in ["commodity", "commercial", "forecasting", "events", "inventory", "llm", "audit", "decisions", "recs", "facts", "core"]:
            conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        conn.execute(text("DROP TABLE IF EXISTS public.schema_migrations"))
        conn.execute(text("CREATE TABLE public.schema_migrations (filename text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"))
        raw = conn.connection.driver_connection
        for name in ("001_schemas_and_master_data.sql", "002_recs_decisions_audit_llm.sql"):
            raw.execute((MIGRATIONS_DIR / name).read_text(encoding="utf-8"))
            conn.execute(text("INSERT INTO public.schema_migrations (filename) VALUES (:f)"), {"f": name})
        legacy_id = uuid4()
        conn.execute(text("""
            INSERT INTO recs.recommendation
              (id, cycle_id, agent, action_type, scope_key, scope, proposal, evidence,
               constraints_checked, confidence, narrative, narrative_source, model_versions,
               data_snapshot_id, as_of_date, schema_version, status, expires_at)
            VALUES
              (:id, :cid, 'competitive', 'COMPETITIVE_RESPONSE', 'sku=LEG-1|competitor=DISC',
               CAST(:scope AS jsonb), CAST(:proposal AS jsonb),
               CAST(:evidence AS jsonb), '[]'::jsonb, 0.8, 'legacy note', 'template',
               CAST(:mv AS jsonb), 'mock@2026-11-29', '2026-11-29', '1.0.0', 'APPROVED',
               '2026-12-06T23:59:00+00:00')"""), {
            "id": legacy_id,
            "cid": uuid4(),
            "scope": json.dumps({"sku": "LEG-1", "name": "Legacy Item", "category": "snacks",
                                 "competitor_id": "DISC", "is_kvi": False}),
            "proposal": json.dumps({"recommended_option": "HOLD", "current_price": "1.00", "new_price": "1.00",
                                    "competitor_price": "0.90", "gap_pct": "11.11", "persistent_days": 4,
                                    "options": []}),
            "evidence": json.dumps([{"kind": "signal", "ref": "legacy"}]),
            "mv": json.dumps(["engines.competitive@1.0.0"]),
        })
        conn.execute(text("""
            INSERT INTO decisions.approval (id, recommendation_id, actor, outcome, reason, shown_checksum)
            VALUES (:id, :rid, 'legacy.manager', 'APPROVED', 'Legacy approval', :chk)"""),
            {"id": uuid4(), "rid": legacy_id, "chk": "b" * 64})
        audit.append(conn, actor="legacy.manager", action="RECOMMENDATION_APPROVED",
                     subject=f"recommendation:{legacy_id}", payload={"reason": "Legacy approval"})

    applied = migrate(seeded_db, reset=False)
    assert applied == [
        "003_integrity_and_revisions.sql",
        "004_scoped_evidence_and_stale_lifecycle.sql",
        "005_inventory_foundation.sql",
        "006_inventory_hardening.sql",
        "007_inventory_temporal_integrity.sql",
        "008_inventory_receipt_evidence.sql",
        "009_inventory_planning_separation.sql",
        "010_event_outbox.sql",
        "011_event_projections.sql",
        "012_event_ordering_and_world_isolation.sql",
        "013_forecasting_and_inventory_intelligence.sql",
        "014_inventory_allocation_agent.sql",
        "015_inventory_planning_commitments.sql",
        "016_commercial_decision_agent.sql",
        "017_commodity_intelligence.sql",
        "018_commercial_evidence_snapshot.sql",
        "019_commercial_provenance_immutability.sql",
        "020_append_only_truncate_guards.sql",
        "021_promotion_optimization.sql",
        "022_promotion_full_immutability.sql",
        "023_promotion_portfolios.sql",
        "024_portfolio_request_fingerprint.sql",
        "025_portfolio_integrity_and_response_guards.sql",
        "026_fingerprint_versioning_and_provenance.sql",
        "027_exact_cost_and_fixture_isolation.sql",
        "028_recommendation_source_immutability.sql",
        "029_discovery_summary_and_immutability.sql",
        "030_promotion_evidence_scope_locks.sql",
        "031_store_and_cycle_scope_locks.sql",
    ]

    # Read after upgrade: legacy record readable, history preserved, audit chain valid
    fresh_eng = create_engine(seeded_db, future=True)
    try:
        with fresh_eng.connect() as conn:
            row = conn.execute(text("SELECT status, policy_sha256 FROM recs.recommendation WHERE id = :id"),
                               {"id": legacy_id}).one()
            chain = audit.verify_chain(conn)
        assert row.status == "APPROVED" and row.policy_sha256 is None
        assert chain["valid"] is True and chain["rows"] == 1
        detail = repo.get_recommendation(fresh_eng, legacy_id)
        assert detail["legacy_unchecked"] is True
    finally:
        fresh_eng.dispose()
        # Re-seed so any subsequent test in the session sees normal seeded data
        from mockworld.load import load
        load(seeded_db)
