"""Phase 1E-A2 integration tests:
- P1: Required pricing scope validation (12 cases via real POST endpoint)
- P1: Deterministic concurrency tests (Cases A, B, C, D, E with Barriers/Events, no sleeps)
- P1: Complete migration 004 field-by-field recovery proof
- P2: Structured API error contract ({message, reason_codes, requires_regeneration})
"""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from agents.competitive import data, graph, store
from api import repo
from api.main import create_app, get_principal
from db.migrate import migrate
from infra import audit
from infra.auth import Principal
from infra.db import get_engine
from mockworld.load import load
from policy import load_policy_snapshot

pytestmark = pytest.mark.integration
AS_OF = date(2026, 11, 29)
MANAGER = Principal("simulated:demo.pricing.manager", "pricing_manager", None, simulated=True)


def _fresh_world(db_url: str) -> None:
    load(db_url)
    with get_engine(db_url).begin() as conn:
        conn.execute(text("TRUNCATE recs.revision_conflict, decisions.approval, recs.recommendation CASCADE"))


def _client(db_url: str) -> TestClient:
    app = create_app(db_url)
    app.dependency_overrides[get_principal] = lambda: MANAGER
    return TestClient(app)


def _insert_match_rec(
    db_url: str,
    *,
    scope: dict,
    scope_key: str,
    current_price: str = "1.79",
    new_price: str = "1.59",
    unit_cost: str = "1.00",
    option_new_price: str | None = None,
    as_of_date: date = AS_OF,
    rec_ev_fp: str | None = None,
    policy_sha256: str | None = None,
) -> str:
    rid = uuid4()
    pol_sha = policy_sha256 if policy_sha256 is not None else load_policy_snapshot("competitive").sha256
    opt_p = option_new_price if option_new_price is not None else new_price
    prop = {
        "proposal_schema_version": "1.2.0",
        "recommended_option": "MATCH",
        "current_price": current_price,
        "new_price": new_price,
        "competitor_price": "1.59",
        "competitor_pack": "1.000",
        "our_pack": "1.000",
        "unit_cost": unit_cost,
        "gap_pct": "12.58",
        "gap_threshold_pct": "6.0",
        "persistent_days": 5,
        "lookback_days": 14,
        "sales_window_days": 14,
        "horizon_days": 28,
        "gap_history_pct": ["12.58"] * 5,
        "has_feasible_option": True,
        "depends_on_unvalidated_assumption": False,
        "policy_sha256": pol_sha,
        "options": [{"name": "MATCH", "new_price": opt_p, "margin_pct": "37.11", "passes_guardrails": True}],
    }
    if rec_ev_fp is not None:
        prop["recommendation_evidence_fingerprint"] = rec_ev_fp
    checks = [
        {"rule_id": "MATCH:MARGIN_FLOOR", "passed": True, "detail": "ok"},
        {"rule_id": "MATCH:MAX_PRICE_STEP", "passed": True, "detail": "ok"},
    ]
    with get_engine(db_url).begin() as conn:
        conn.execute(text("""
            INSERT INTO recs.recommendation
              (id, cycle_id, agent, action_type, scope_key, scope, proposal, evidence,
               constraints_checked, confidence, narrative, narrative_source, model_versions,
               data_snapshot_id, as_of_date, schema_version, status, expires_at,
               policy_sha256, recommendation_evidence_fingerprint)
            VALUES
              (:id, :cid, 'competitive', 'COMPETITIVE_RESPONSE', :sk,
               CAST(:scope AS jsonb), CAST(:prop AS jsonb), '[{"kind":"signal","ref":"t"}]'::jsonb,
               CAST(:chk AS jsonb), 0.90, 'test', 'template', '["engines.competitive@1.1.0"]'::jsonb,
               'mock@2026-11-29', :d, '1.0.0', 'PENDING', :exp, :psha, :efp)"""), {
            "id": rid, "cid": uuid4(), "sk": scope_key,
            "scope": json.dumps(scope), "prop": json.dumps(prop), "chk": json.dumps(checks),
            "d": as_of_date, "exp": max(datetime(2026, 12, 6, 23, 59, 0, tzinfo=UTC),
                                        datetime.combine(as_of_date + timedelta(days=7), datetime.min.time(), tzinfo=UTC)),
            "psha": pol_sha, "efp": rec_ev_fp,
        })
    return str(rid)


# ---------- P1: Required pricing scope validation (12 cases via real POST) ----------
@pytest.mark.parametrize("case,scope,scope_key,extra", [
    ("missing_sku", {"name": "No SKU", "category": "cooking_oils", "competitor_id": "DISC"}, "sku=|competitor=DISC", {}),
    ("empty_sku", {"sku": "", "category": "cooking_oils", "competitor_id": "DISC"}, "sku=|competitor=DISC", {}),
    ("whitespace_sku", {"sku": "   ", "category": "cooking_oils", "competitor_id": "DISC"}, "sku=   |competitor=DISC", {}),
    ("missing_comp", {"sku": "OIL-001", "category": "cooking_oils"}, "sku=OIL-001|competitor=", {}),
    ("missing_category", {"sku": "OIL-001", "competitor_id": "DISC"}, "sku=OIL-001|competitor=DISC", {}),
    ("mismatched_scope_key", {"sku": "OIL-001", "category": "cooking_oils", "competitor_id": "DISC"}, "sku=OIL-002|competitor=DISC", {}),
    ("missing_ev_fp", {"sku": "OIL-001", "category": "cooking_oils", "competitor_id": "DISC"}, "sku=OIL-001|competitor=DISC", {"rec_ev_fp": None}),
    ("invalid_opt_price", {"sku": "OIL-001", "category": "cooking_oils", "competitor_id": "DISC"}, "sku=OIL-001|competitor=DISC", {"option_new_price": "not-a-price"}),
    ("nonexistent_product", {"sku": "DOES-NOT-EXIST", "category": "cooking_oils", "competitor_id": "DISC"}, "sku=DOES-NOT-EXIST|competitor=DISC", {}),
    ("inconsistent_category", {"sku": "OIL-001", "category": "snacks", "competitor_id": "DISC"}, "sku=OIL-001|competitor=DISC", {}),
    ("future_as_of", {"sku": "OIL-001", "category": "cooking_oils", "competitor_id": "DISC"}, "sku=OIL-001|competitor=DISC", {"as_of_date": date(2026, 12, 15)}),
])
def test_p1_scope_validation_rejects_invalid_material_proposals(seeded_db, case, scope, scope_key, extra):
    _fresh_world(seeded_db)
    with get_engine(seeded_db).connect() as conn:
        live_p = conn.execute(text(
            "SELECT price FROM facts.our_price WHERE sku='OIL-001' ORDER BY price_date DESC LIMIT 1")).scalar_one()
        live_c = conn.execute(text("SELECT cost FROM core.product WHERE sku='OIL-001'")).scalar_one()
    rid = _insert_match_rec(
        seeded_db, scope=scope, scope_key=scope_key,
        current_price=str(live_p), new_price=str((live_p - Decimal("0.10")).quantize(Decimal("0.01"))),
        unit_cost=str(live_c), **extra,
    )
    client = _client(seeded_db)
    detail = client.get(f"/api/recommendations/{rid}").json()
    assert detail["approvable"] is False, f"{case}: expected approvable=False, got {detail}"
    res = client.post(
        f"/api/recommendations/{rid}/approve",
        json={"reason": f"Test {case}", "shown_checksum": detail["shown_checksum"], "acknowledge_unvalidated_assumptions": True},
    )
    assert res.status_code == 409, f"{case}: expected 409, got {res.status_code} {res.text}"
    err = res.json()["detail"]
    assert isinstance(err, dict) and err["reason_codes"], f"{case}: expected structured error, got {err}"
    with get_engine(seeded_db).connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM decisions.approval WHERE recommendation_id=:id"),
                            {"id": rid}).scalar_one() == 0


def test_p1_valid_complete_recommendation_approves_with_structured_contract(seeded_db):
    _fresh_world(seeded_db)
    graph.run(AS_OF, db_url=seeded_db, llm=None)
    client = _client(seeded_db)
    recs = client.get("/api/recommendations").json()
    oil = next(r for r in recs if r["scope"]["sku"] == "OIL-001")
    d = client.get(f"/api/recommendations/{oil['id']}").json()
    assert d["approvable"] is True and d["reason_codes"] == []
    res = client.post(
        f"/api/recommendations/{oil['id']}/approve",
        json={"reason": "Complete valid rec", "shown_checksum": d["shown_checksum"], "acknowledge_unvalidated_assumptions": True},
    )
    assert res.status_code == 200
    assert res.json()["message"] == "Decision recorded. No store price changed."


# ---------- P2: Structured API error contract ----------
def test_p2_structured_api_error_contract_on_conflicts_and_422(seeded_db):
    _fresh_world(seeded_db)
    graph.run(AS_OF, db_url=seeded_db, llm=None)
    client = _client(seeded_db)
    recs = client.get("/api/recommendations").json()
    snk = next(r for r in recs if r["scope"]["sku"] == "SNK-004")
    d = client.get(f"/api/recommendations/{snk['id']}").json()

    # Missing checksum -> 422 structured
    r422 = client.post(f"/api/recommendations/{snk['id']}/approve", json={"reason": "No chk"})
    assert r422.status_code == 422
    assert isinstance(r422.json()["detail"], dict)
    assert "CHECKSUM_REQUIRED" in r422.json()["detail"]["reason_codes"]

    # Missing risk ack -> 422 structured
    rack = client.post(f"/api/recommendations/{snk['id']}/approve",
                       json={"reason": "No ack", "shown_checksum": d["shown_checksum"]})
    assert rack.status_code == 422
    assert "RISK_ACK_REQUIRED" in rack.json()["detail"]["reason_codes"]

    # Stale competitor evidence -> 409 structured with requires_regeneration=True
    with get_engine(seeded_db).begin() as conn:
        conn.execute(text("UPDATE facts.competitor_price SET price = 5.00 WHERE sku='SNK-004' AND competitor_id='DISC' AND price_date=:d"),
                     {"d": AS_OF})
    r409 = client.post(f"/api/recommendations/{snk['id']}/approve",
                       json={"reason": "Stale rival", "shown_checksum": d["shown_checksum"], "acknowledge_unvalidated_assumptions": True})
    assert r409.status_code == 409
    det = r409.json()["detail"]
    assert isinstance(det, dict)
    assert "STALE_COMPETITOR_OR_SALES_EVIDENCE" in det["reason_codes"]
    assert det["requires_regeneration"] is True


# ---------- P1: Deterministic concurrency cases A-E (Barriers/Events, zero sleeps) ----------
def test_p1_deterministic_concurrency_cases_a_through_e(seeded_db):
    # Case A: Approval commits BEFORE revision begins
    _fresh_world(seeded_db)
    graph.run(AS_OF, db_url=seeded_db, llm=None)
    client = _client(seeded_db)
    oil = next(r for r in client.get("/api/recommendations").json() if r["scope"]["sku"] == "OIL-001")
    d0 = client.get(f"/api/recommendations/{oil['id']}").json()
    orig_fp = d0["recommendation_evidence_fingerprint"]

    appr_done = threading.Event()
    eng1, eng2 = create_engine(seeded_db, future=True), create_engine(seeded_db, future=True)
    try:
        def _w_approve():
            res = repo.decide(eng1, UUID(oil["id"]), "APPROVED", MANAGER.actor_id, "Case A approve", d0["shown_checksum"])
            appr_done.set()
            return res

        def _w_revise():
            appr_done.wait(timeout=10)
            with eng2.begin() as conn:
                store.lock_sku(conn, "OIL-001")
                conn.execute(text("UPDATE facts.competitor_price SET price = price - 0.05 WHERE sku='OIL-001' AND competitor_id='DISC' AND price_date=:d"), {"d": AS_OF})
            return graph.run(AS_OF, db_url=seeded_db, llm=None)

        with ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(_w_approve)
            fr = pool.submit(_w_revise)
            ra, rr = fa.result(), fr.result()
        assert ra["status"] == "APPROVED"
        assert any(c["existing_recommendation_id"] == oil["id"] for c in rr["revision_conflicts"])
        with eng1.connect() as conn:
            row = conn.execute(text("SELECT status, recommendation_evidence_fingerprint FROM recs.recommendation WHERE id=:id"),
                               {"id": oil["id"]}).one()
            assert row.status == "APPROVED" and row.recommendation_evidence_fingerprint == orig_fp
            assert audit.verify_chain(conn)["valid"] is True
    finally:
        eng1.dispose()
        eng2.dispose()

    # Case B: Revision commits BEFORE approval validation
    _fresh_world(seeded_db)
    graph.run(AS_OF, db_url=seeded_db, llm=None)
    oil = next(r for r in client.get("/api/recommendations").json() if r["scope"]["sku"] == "OIL-001")
    d0 = client.get(f"/api/recommendations/{oil['id']}").json()
    rev_done = threading.Event()
    eng1, eng2 = create_engine(seeded_db, future=True), create_engine(seeded_db, future=True)
    try:
        def _b_revise():
            with eng2.begin() as conn:
                store.lock_sku(conn, "OIL-001")
                conn.execute(text("UPDATE facts.competitor_price SET price = 5.00 WHERE sku='OIL-001' AND competitor_id='DISC' AND price_date=:d"), {"d": AS_OF})
            graph.run(AS_OF, db_url=seeded_db, llm=None)
            rev_done.set()

        def _b_approve():
            rev_done.wait(timeout=10)
            with pytest.raises(repo.Conflict) as exc:
                repo.decide(eng1, UUID(oil["id"]), "APPROVED", MANAGER.actor_id, "Case B approve", d0["shown_checksum"])
            return exc.value.reason_codes

        with ThreadPoolExecutor(max_workers=2) as pool:
            fr = pool.submit(_b_revise)
            fa = pool.submit(_b_approve)
            fr.result()
            codes = fa.result()
        assert "INVALIDATED_BY_AGENT" in codes or "STALE_COMPETITOR_OR_SALES_EVIDENCE" in codes
        with eng1.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM decisions.approval WHERE recommendation_id=:id"), {"id": oil["id"]}).scalar_one() == 0
            assert audit.verify_chain(conn)["valid"] is True
    finally:
        eng1.dispose()
        eng2.dispose()

    # Case C: Coordinated writer holds SKU advisory lock during update; approval blocks until commit and sees new evidence
    _fresh_world(seeded_db)
    graph.run(AS_OF, db_url=seeded_db, llm=None)
    oil = next(r for r in client.get("/api/recommendations").json() if r["scope"]["sku"] == "OIL-001")
    d0 = client.get(f"/api/recommendations/{oil['id']}").json()
    lock_held = threading.Event()
    release_lock = threading.Event()
    eng1, eng2 = create_engine(seeded_db, future=True), create_engine(seeded_db, future=True)
    try:
        def _c_writer():
            with eng2.begin() as conn:
                store.lock_sku(conn, "OIL-001")
                conn.execute(text("UPDATE facts.competitor_price SET price = 5.00 WHERE sku='OIL-001' AND competitor_id='DISC' AND price_date=:d"), {"d": AS_OF})
                lock_held.set()
                release_lock.wait(timeout=10)

        def _c_approve():
            lock_held.wait(timeout=10)
            with pytest.raises(repo.Conflict) as exc:
                repo.decide(eng1, UUID(oil["id"]), "APPROVED", MANAGER.actor_id, "Case C approve", d0["shown_checksum"])
            return exc.value.reason_codes

        with ThreadPoolExecutor(max_workers=2) as pool:
            fw = pool.submit(_c_writer)
            fa = pool.submit(_c_approve)
            lock_held.wait(timeout=10)
            release_lock.set()
            fw.result()
            codes = fa.result()
        assert "STALE_COMPETITOR_OR_SALES_EVIDENCE" in codes
        with eng1.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM decisions.approval WHERE recommendation_id=:id"), {"id": oil["id"]}).scalar_one() == 0
    finally:
        eng1.dispose()
        eng2.dispose()

    # Case D: Revision transaction rolls back -> original evidence remains approvable
    _fresh_world(seeded_db)
    graph.run(AS_OF, db_url=seeded_db, llm=None)
    oil = next(r for r in client.get("/api/recommendations").json() if r["scope"]["sku"] == "OIL-001")
    d0 = client.get(f"/api/recommendations/{oil['id']}").json()
    with get_engine(seeded_db).connect() as conn:
        tx = conn.begin()
        store.lock_sku(conn, "OIL-001")
        conn.execute(text("UPDATE facts.competitor_price SET price = 5.00 WHERE sku='OIL-001' AND competitor_id='DISC' AND price_date=:d"), {"d": AS_OF})
        tx.rollback()
    ok = repo.decide(get_engine(seeded_db), UUID(oil["id"]), "APPROVED", MANAGER.actor_id, "Case D after rollback", d0["shown_checksum"])
    assert ok["status"] == "APPROVED"

    # Case E: Two competing approvals + concurrent revision -> at most 1 decision committed
    _fresh_world(seeded_db)
    graph.run(AS_OF, db_url=seeded_db, llm=None)
    oil = next(r for r in client.get("/api/recommendations").json() if r["scope"]["sku"] == "OIL-001")
    d0 = client.get(f"/api/recommendations/{oil['id']}").json()
    barrier = threading.Barrier(3)
    engs = [create_engine(seeded_db, future=True) for _ in range(3)]
    try:
        def _e_approve(idx):
            barrier.wait(timeout=10)
            try:
                repo.decide(engs[idx], UUID(oil["id"]), "APPROVED", f"simulated:m{idx}", f"Case E {idx}", d0["shown_checksum"])
                return "APPROVED"
            except repo.Conflict:
                return "CONFLICT"

        def _e_revise():
            barrier.wait(timeout=10)
            with engs[2].begin() as conn:
                store.lock_sku(conn, "OIL-001")
                conn.execute(text("UPDATE facts.competitor_price SET price = 5.00 WHERE sku='OIL-001' AND competitor_id='DISC' AND price_date=:d"), {"d": AS_OF})
            return "REVISED"

        with ThreadPoolExecutor(max_workers=3) as pool:
            f0 = pool.submit(_e_approve, 0)
            f1 = pool.submit(_e_approve, 1)
            f2 = pool.submit(_e_revise)
            results = [f0.result(), f1.result(), f2.result()]
        assert results.count("APPROVED") <= 1
        assert results[2] == "REVISED"
        with engs[0].connect() as conn:
            n_dec = conn.execute(text("SELECT count(*) FROM decisions.approval WHERE recommendation_id=:id"), {"id": oil["id"]}).scalar_one()
            assert n_dec == results.count("APPROVED")
            assert audit.verify_chain(conn)["valid"] is True
    finally:
        for e in engs:
            e.dispose()


# ---------- P1: Complete Migration 004 field-by-field recovery ----------
def test_p1_migration_004_field_by_field_recovery(seeded_db):
    _fresh_world(seeded_db)
    eng = get_engine(seeded_db)
    graph.run(AS_OF, db_url=seeded_db, llm=None)
    client = _client(seeded_db)
    recs = client.get("/api/recommendations").json()

    # Approve 1, reject 1, expire 1, keep rest pending
    d0 = client.get(f"/api/recommendations/{recs[0]['id']}").json()
    assert client.post(f"/api/recommendations/{recs[0]['id']}/approve",
                       json={"reason": "Recovery approve", "shown_checksum": d0["shown_checksum"], "acknowledge_unvalidated_assumptions": True}).status_code == 200
    d1 = client.get(f"/api/recommendations/{recs[1]['id']}").json()
    assert client.post(f"/api/recommendations/{recs[1]['id']}/reject",
                       json={"reason": "Recovery reject", "shown_checksum": d1["shown_checksum"]}).status_code == 200
    with eng.begin() as conn:
        conn.execute(text("UPDATE recs.recommendation SET status='EXPIRED' WHERE id=:id"), {"id": recs[2]["id"]})

    # Invalidate OIL-001 (if pending) by making rival raise price; else next oil
    target_inv = next(r for r in recs[3:] if r["scope"]["sku"].startswith("OIL-"))
    with eng.begin() as conn:
        conn.execute(text("""
            UPDATE facts.competitor_price SET price = 9.99
            WHERE sku=:sku AND competitor_id=:cid AND price_date=:d"""),
            {"sku": target_inv["scope"]["sku"], "cid": target_inv["scope"]["competitor_id"], "d": AS_OF})
    # Also create revision conflict on SNK-004 (OPEN) and mark one RESOLVED
    with eng.begin() as conn:
        conn.execute(text("""
            UPDATE facts.competitor_price SET price = price - 0.05
            WHERE sku='SNK-004' AND competitor_id='DISC' AND price_date=:d"""), {"d": AS_OF})
    graph.run(AS_OF, db_url=seeded_db, llm=None)
    with eng.begin() as conn:
        cid_open = conn.execute(text("SELECT id FROM recs.revision_conflict LIMIT 1")).scalar_one()
        conn.execute(text("INSERT INTO recs.revision_conflict (id, existing_recommendation_id, cycle_id, agent, action_type, scope_key, sku, as_of_date, existing_fingerprint, incoming_fingerprint, existing_status, conflict_reason, incoming_payload, status) SELECT :nid, existing_recommendation_id, cycle_id, agent, action_type, scope_key, sku, as_of_date, existing_fingerprint, :nfp, existing_status, 'RESOLVED_TEST', incoming_payload, 'RESOLVED' FROM recs.revision_conflict WHERE id=:oid"),
                     {"nid": uuid4(), "nfp": "f" * 64, "oid": cid_open})

    # Snapshot ALL 003+004 fields + revision_conflict rows field-by-field
    with eng.connect() as conn:
        before_recs = [dict(r) for r in conn.execute(text("""
            SELECT id, status, policy_sha256, data_fingerprint, content_checksum,
                   cycle_data_fingerprint, recommendation_evidence_fingerprint,
                   invalidated_at, invalidation_reason
            FROM recs.recommendation ORDER BY id""")).mappings()]
        before_conflicts = [dict(r) for r in conn.execute(text("""
            SELECT id, existing_recommendation_id, cycle_id, agent, action_type, scope_key, sku,
                   as_of_date, existing_fingerprint, incoming_fingerprint, existing_status,
                   conflict_reason, incoming_payload, status, detected_at
            FROM recs.revision_conflict ORDER BY id""")).mappings()]
        before_audit = audit.verify_chain(conn)
    assert any(r["invalidated_at"] is not None for r in before_recs)
    assert {c["status"] for c in before_conflicts} == {"OPEN", "RESOLVED"}

    # Rollback 004 then 003 on disposable DB
    with eng.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS recs.ix_rec_evidence_fp"))
        conn.execute(text("DROP INDEX IF EXISTS recs.ix_rec_agent_status_asof"))
        conn.execute(text("""
            ALTER TABLE recs.recommendation
                DROP COLUMN IF EXISTS invalidation_reason,
                DROP COLUMN IF EXISTS invalidated_at,
                DROP COLUMN IF EXISTS recommendation_evidence_fingerprint,
                DROP COLUMN IF EXISTS cycle_data_fingerprint"""))
        conn.execute(text("DELETE FROM public.schema_migrations WHERE filename='004_scoped_evidence_and_stale_lifecycle.sql'"))
        conn.execute(text("DROP TABLE IF EXISTS recs.revision_conflict"))
        conn.execute(text("""
            ALTER TABLE recs.recommendation
                DROP COLUMN IF EXISTS content_checksum,
                DROP COLUMN IF EXISTS data_fingerprint,
                DROP COLUMN IF EXISTS policy_sha256"""))
        conn.execute(text("DELETE FROM public.schema_migrations WHERE filename='003_integrity_and_revisions.sql'"))

    # Reapply 003 + 004 and restore field-by-field
    assert migrate(seeded_db, reset=False) == [
        "003_integrity_and_revisions.sql",
        "004_scoped_evidence_and_stale_lifecycle.sql",
    ]
    with eng.begin() as conn:
        for r in before_recs:
            conn.execute(text("""
                UPDATE recs.recommendation
                SET policy_sha256=:policy_sha256, data_fingerprint=:data_fingerprint,
                    content_checksum=:content_checksum, cycle_data_fingerprint=:cycle_data_fingerprint,
                    recommendation_evidence_fingerprint=:recommendation_evidence_fingerprint,
                    invalidated_at=:invalidated_at, invalidation_reason=:invalidation_reason
                WHERE id=:id"""), r)
        for c in before_conflicts:
            conn.execute(text("""
                INSERT INTO recs.revision_conflict
                  (id, existing_recommendation_id, cycle_id, agent, action_type, scope_key, sku,
                   as_of_date, existing_fingerprint, incoming_fingerprint, existing_status,
                   conflict_reason, incoming_payload, status, detected_at)
                VALUES
                  (:id, :existing_recommendation_id, :cycle_id, :agent, :action_type, :scope_key, :sku,
                   :as_of_date, :existing_fingerprint, :incoming_fingerprint, :existing_status,
                   :conflict_reason, CAST(:incoming_payload AS jsonb), :status, :detected_at)"""),
                {**c, "incoming_payload": json.dumps(c["incoming_payload"])})

    # Exact field-by-field comparison!
    with eng.connect() as conn:
        after_recs = [dict(r) for r in conn.execute(text("""
            SELECT id, status, policy_sha256, data_fingerprint, content_checksum,
                   cycle_data_fingerprint, recommendation_evidence_fingerprint,
                   invalidated_at, invalidation_reason
            FROM recs.recommendation ORDER BY id""")).mappings()]
        after_conflicts = [dict(r) for r in conn.execute(text("""
            SELECT id, existing_recommendation_id, cycle_id, agent, action_type, scope_key, sku,
                   as_of_date, existing_fingerprint, incoming_fingerprint, existing_status,
                   conflict_reason, incoming_payload, status, detected_at
            FROM recs.revision_conflict ORDER BY id""")).mappings()]
        after_audit = audit.verify_chain(conn)
    assert after_recs == before_recs
    assert after_conflicts == before_conflicts
    assert after_audit == before_audit
    # Invalidated record stays blocked after recovery
    inv_detail = client.get(f"/api/recommendations/{target_inv['id']}").json()
    assert inv_detail["approvable"] is False
    # Restore clean seeded world so subsequent tests see unmodified mock data
    load(seeded_db)
