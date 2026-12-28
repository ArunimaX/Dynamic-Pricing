"""Phase 1E-A1 failing-first integration tests reproducing all PR #2 review findings:
- P0: Competitor evidence freshness (before & after agent rerun, missing/pack/streak/sales/winner/new date)
- P1: Recommendation-scoped fingerprints vs cycle fingerprint
- P1: Incomplete legacy price-changing proposals rejected (no legacy_unchecked MATCH bypass)
- P1: Required live inputs (no silent fallback to historical proposal values)
- P2: Authorization ordering (out-of-scope reviewer cannot expire/mutate another category)
- Concurrency: approval vs evidence revision on separate PostgreSQL connections
"""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from agents.competitive import data, graph
from api import repo
from api.main import create_app, get_principal
from infra import audit
from infra.auth import DEMO_HEADER, Principal
from infra.db import get_engine
from infra.settings import get_settings
from mockworld.load import load
from policy import load_policy_snapshot, snapshot_from_dict

pytestmark = pytest.mark.integration
AS_OF = date(2026, 11, 29)
MANAGER = Principal("simulated:demo.pricing.manager", "pricing_manager", None, simulated=True)
OILS_ONLY = Principal("simulated:demo.oils.manager", "pricing_manager", frozenset({"cooking_oils"}), simulated=True)


def _fresh_world(db_url: str) -> None:
    load(db_url)
    with get_engine(db_url).begin() as conn:
        conn.execute(text("TRUNCATE recs.revision_conflict, decisions.approval, recs.recommendation CASCADE"))


def _client(db_url: str, principal: Principal = MANAGER) -> TestClient:
    app = create_app(db_url)
    app.dependency_overrides[get_principal] = lambda: principal
    return TestClient(app)


def _find_rec(client: TestClient, sku: str) -> dict:
    recs = client.get("/api/recommendations").json()
    return next(r for r in recs if r["scope"]["sku"] == sku)


def _approve(client: TestClient, rec_id: str, reason: str = "Review check", *, ack: bool = True):
    detail = client.get(f"/api/recommendations/{rec_id}").json()
    return client.post(
        f"/api/recommendations/{rec_id}/approve",
        json={
            "reason": reason,
            "shown_checksum": detail["shown_checksum"],
            "acknowledge_unvalidated_assumptions": ack,
        },
    ), detail


# ---------- P0: Competitor evidence freshness ----------
def test_p0_competitor_price_change_blocks_approval_before_and_after_rerun(seeded_db):
    _fresh_world(seeded_db)
    graph.run(AS_OF, db_url=seeded_db, llm=None)
    client = _client(seeded_db)
    oil = _find_rec(client, "OIL-001")
    detail_before = client.get(f"/api/recommendations/{oil['id']}").json()
    assert detail_before["approvable"] is True

    # Raise competitor price on AS_OF so gap drops below 6% (keep our price, cost, policy unchanged)
    with get_engine(seeded_db).begin() as conn:
        our_p = conn.execute(text(
            "SELECT price FROM facts.our_price WHERE sku='OIL-001' AND price_date=:d"), {"d": AS_OF}).scalar_one()
        conn.execute(text("""
            UPDATE facts.competitor_price SET price = :p
            WHERE sku='OIL-001' AND competitor_id='DISC' AND price_date=:d"""),
            {"p": our_p, "d": AS_OF})

    # D. Approval MUST be refused BEFORE rerunning agent
    res_before_rerun, detail_stale = _approve(client, oil["id"], "Stale competitor price")
    assert res_before_rerun.status_code == 409
    assert detail_stale["approvable"] is False

    # E. Rerun agent: OIL-001 no longer qualifies (no replacement emitted), MUST remain ineligible!
    rerun = graph.run(AS_OF, db_url=seeded_db, llm=None)
    assert all(r.scope["sku"] != "OIL-001" for r in rerun["recommendations"])
    res_after_rerun, detail_after = _approve(client, oil["id"], "After agent rerun")
    assert res_after_rerun.status_code == 409
    assert detail_after["approvable"] is False

    # Authorized rejection must still succeed on stale pending rec
    rej = client.post(
        f"/api/recommendations/{oil['id']}/reject",
        json={"reason": "Rival raised price", "shown_checksum": detail_after["shown_checksum"]},
    )
    assert rej.status_code == 200


def test_p0_missing_comp_row_pack_change_streak_break_sales_change_and_winner_change(seeded_db):
    eng = get_engine(seeded_db)

    # 1. Missing latest competitor observation
    _fresh_world(seeded_db)
    graph.run(AS_OF, db_url=seeded_db, llm=None)
    client = _client(seeded_db)
    oil = _find_rec(client, "OIL-001")
    with eng.begin() as conn:
        conn.execute(text("DELETE FROM facts.competitor_price WHERE sku='OIL-001' AND competitor_id='DISC' AND price_date=:d"),
                     {"d": AS_OF})
    res, _ = _approve(client, oil["id"])
    assert res.status_code == 409

    # 2. Changed competitor pack size
    _fresh_world(seeded_db)
    graph.run(AS_OF, db_url=seeded_db, llm=None)
    oil = _find_rec(client, "OIL-001")
    with eng.begin() as conn:
        conn.execute(text("""
            UPDATE facts.competitor_price SET pack_size = pack_size * 0.5
            WHERE sku='OIL-001' AND competitor_id='DISC' AND price_date=:d"""), {"d": AS_OF})
    res, _ = _approve(client, oil["id"])
    assert res.status_code == 409

    # 3. Changed historical observation breaking persistence streak
    _fresh_world(seeded_db)
    graph.run(AS_OF, db_url=seeded_db, llm=None)
    oil = _find_rec(client, "OIL-001")
    with eng.begin() as conn:
        conn.execute(text("""
            UPDATE facts.competitor_price SET price = 5.00
            WHERE sku='OIL-001' AND competitor_id='DISC' AND price_date=:d"""),
            {"d": AS_OF - timedelta(days=1)})
    res, _ = _approve(client, oil["id"])
    assert res.status_code == 409

    # 4. Changed relevant sales evidence
    _fresh_world(seeded_db)
    graph.run(AS_OF, db_url=seeded_db, llm=None)
    oil = _find_rec(client, "OIL-001")
    with eng.begin() as conn:
        conn.execute(text("""
            UPDATE facts.sales_daily SET units = units + 50
            WHERE sku='OIL-001' AND sales_date=:d AND store_id=(SELECT min(store_id) FROM core.store)"""),
            {"d": AS_OF})
    res, _ = _approve(client, oil["id"])
    assert res.status_code == 409

    # 5. Different competitor becoming the winner
    _fresh_world(seeded_db)
    graph.run(AS_OF, db_url=seeded_db, llm=None)
    oil = _find_rec(client, "OIL-001")
    with eng.begin() as conn:
        conn.execute(text("""
            UPDATE facts.competitor_price SET price = 0.99
            WHERE sku='OIL-001' AND competitor_id='MAIN' AND price_date BETWEEN :s AND :d"""),
            {"s": AS_OF - timedelta(days=5), "d": AS_OF})
    res_old, _ = _approve(client, oil["id"])
    assert res_old.status_code == 409
    # Rerun agent: MAIN wins now, old DISC pending recommendation MUST be invalidated
    rerun = graph.run(AS_OF, db_url=seeded_db, llm=None)
    assert any(r.scope["sku"] == "OIL-001" and r.scope["competitor_id"] == "MAIN" for r in rerun["recommendations"])
    res_old_after, _ = _approve(client, oil["id"])
    assert res_old_after.status_code == 409


# ---------- P1: Recommendation-scoped fingerprints ----------
def test_p1_changing_oil001_does_not_invalidate_unrelated_snk004(seeded_db):
    _fresh_world(seeded_db)
    graph.run(AS_OF, db_url=seeded_db, llm=None)
    client = _client(seeded_db)
    oil = _find_rec(client, "OIL-001")
    snk = _find_rec(client, "SNK-004")

    # Change ONLY OIL-001 competitor price (still qualifying, different value)
    with get_engine(seeded_db).begin() as conn:
        conn.execute(text("""
            UPDATE facts.competitor_price SET price = price - 0.10
            WHERE sku='OIL-001' AND competitor_id='DISC' AND price_date=:d"""), {"d": AS_OF})

    rerun = graph.run(AS_OF, db_url=seeded_db, llm=None)
    conflict_skus = {c["scope_key"] for c in rerun["revision_conflicts"]}
    assert any("OIL-001" in s for s in conflict_skus)
    assert all("SNK-004" not in s for s in conflict_skus), (
        f"changing OIL-001 must not conflict unrelated SNK-004, got {conflict_skus}"
    )

    # SNK-004 remains approvable; OIL-001 is blocked!
    res_snk, _ = _approve(client, snk["id"], "Unrelated SNK-004 still valid", ack=True)
    assert res_snk.status_code == 200
    res_oil, _ = _approve(client, oil["id"], "OIL-001 changed")
    assert res_oil.status_code == 409


# ---------- P1: Incomplete legacy MATCH proposal rejected ----------
def test_p1_incomplete_legacy_match_proposal_is_not_approvable(seeded_db):
    _fresh_world(seeded_db)
    rid = uuid4()
    with get_engine(seeded_db).begin() as conn:
        conn.execute(text("""
            INSERT INTO recs.recommendation
              (id, cycle_id, agent, action_type, scope_key, scope, proposal, evidence,
               constraints_checked, confidence, narrative, narrative_source, model_versions,
               data_snapshot_id, as_of_date, schema_version, status, expires_at)
            VALUES
              (:id, :cid, 'competitive', 'COMPETITIVE_RESPONSE', 'sku=OIL-001|competitor=DISC',
               CAST(:scope AS jsonb), CAST(:prop AS jsonb), '[]'::jsonb,
               '[]'::jsonb, 0.85, 'incomplete legacy match', 'template',
               '["engines.competitive@1.0.0"]'::jsonb, 'mock@2026-11-29', :d, '1.0.0', 'PENDING', :exp)"""), {
            "id": rid, "cid": uuid4(), "d": AS_OF,
            "exp": datetime(2026, 12, 6, 23, 59, 0, tzinfo=UTC),
            "scope": json.dumps({"sku": "OIL-001", "name": "Oil 1", "category": "cooking_oils",
                                 "competitor_id": "DISC", "is_kvi": False}),
            "prop": json.dumps({"recommended_option": "MATCH", "current_price": "1.79",
                                "new_price": "1.59", "competitor_price": "1.59",
                                "gap_pct": "12.58", "persistent_days": 5, "options": []}),
        })
    client = _client(seeded_db)
    detail = client.get(f"/api/recommendations/{rid}").json()
    assert detail["approvable"] is False
    res, _ = _approve(client, str(rid), "Should refuse incomplete MATCH")
    assert res.status_code == 409


# ---------- P1: Required live inputs (no silent fallback) ----------
def test_p1_missing_live_own_price_blocks_approval(seeded_db):
    _fresh_world(seeded_db)
    graph.run(AS_OF, db_url=seeded_db, llm=None)
    client = _client(seeded_db)
    oil = _find_rec(client, "OIL-001")
    with get_engine(seeded_db).begin() as conn:
        conn.execute(text("DELETE FROM facts.our_price WHERE sku='OIL-001'"))
    res, detail = _approve(client, oil["id"])
    assert res.status_code == 409
    assert detail["approvable"] is False


# ---------- P2: Authorization ordering on expired recommendation ----------
def test_p2_out_of_scope_manager_cannot_expire_other_category(seeded_db, monkeypatch):
    _fresh_world(seeded_db)
    rid = uuid4()
    with get_engine(seeded_db).begin() as conn:
        conn.execute(text("""
            INSERT INTO recs.recommendation
              (id, cycle_id, agent, action_type, scope_key, scope, proposal, evidence,
               constraints_checked, confidence, narrative, narrative_source, model_versions,
               data_snapshot_id, as_of_date, schema_version, status, expires_at)
            VALUES
              (:id, :cid, 'competitive', 'COMPETITIVE_RESPONSE', 'sku=SNK-001|competitor=DISC',
               CAST(:scope AS jsonb), CAST(:prop AS jsonb), '[{"kind":"signal","ref":"t"}]'::jsonb,
               '[]'::jsonb, 0.80, 'expired snack', 'template',
               '["engines.competitive@1.0.0"]'::jsonb, 'mock@2026-11-29', :d, '1.0.0', 'PENDING', :exp)"""), {
            "id": rid, "cid": uuid4(), "d": AS_OF,
            "exp": datetime(2026, 11, 20, 23, 59, 0, tzinfo=UTC),
            "scope": json.dumps({"sku": "SNK-001", "name": "Snack 1", "category": "snacks",
                                 "competitor_id": "DISC", "is_kvi": False}),
            "prop": json.dumps({"recommended_option": "HOLD", "current_price": "1.00",
                                "new_price": "1.00", "options": []}),
        })
    oils_client = _client(seeded_db, principal=OILS_ONLY)
    r = oils_client.post(f"/api/recommendations/{rid}/approve", json={"reason": "Unauthorized attempt"})
    assert r.status_code == 403
    with get_engine(seeded_db).connect() as conn:
        status = conn.execute(text("SELECT status FROM recs.recommendation WHERE id=:id"), {"id": rid}).scalar_one()
        n_aud = conn.execute(text("SELECT count(*) FROM audit.log WHERE subject=:s"),
                             {"s": f"recommendation:{rid}"}).scalar_one()
    assert status == "PENDING", "unauthorized reviewer must not expire another category's recommendation"
    assert n_aud == 0, "unauthorized reviewer must not emit expiry audit entry"


def test_p1_fingerprint_order_independent_and_duplicate_contradictory_checks(seeded_db):
    # Reordering equivalent source rows yields identical recommendation_evidence_fingerprint
    common = dict(
        product={"sku": "OIL-001", "name": "Oil", "category": "cooking_oils",
                 "pack_size": Decimal("1"), "unit": "l", "cost": Decimal("1.00"), "is_kvi": True},
        sales_coverage={"complete": True, "row_count": 2, "expected_rows": 2,
                        "distinct_days": 2, "distinct_stores": 1, "total_units": 10},
        store_count=1,
        window={"from": "2026-11-28", "to": "2026-11-29"},
        sales_window={"from": "2026-11-28", "to": "2026-11-29"},
        policy_sha256="p" * 64,
        engine_version="engines.competitive@1.1.0",
        seed=42,
        assumptions={"kvi_halo_margin_per_extra_unit_gbp": "0.30"},
    )
    own_a = [{"price_date": date(2026, 11, 28), "price": Decimal("1.79")},
             {"price_date": date(2026, 11, 29), "price": Decimal("1.79")}]
    comp_a = [
        {"competitor_id": "DISC", "price_date": date(2026, 11, 28), "price": Decimal("1.59"), "pack_size": Decimal("1")},
        {"competitor_id": "MAIN", "price_date": date(2026, 11, 29), "price": Decimal("1.69"), "pack_size": Decimal("1")},
    ]
    sales_a = [
        {"store_id": "S1", "sales_date": date(2026, 11, 28), "units": 5, "price": Decimal("1.79")},
        {"store_id": "S1", "sales_date": date(2026, 11, 29), "units": 5, "price": Decimal("1.79")},
    ]
    fp1 = data.compute_recommendation_evidence_fingerprint(
        our_price_series=own_a, competitor_series=comp_a, sales_rows=sales_a, **common)
    fp2 = data.compute_recommendation_evidence_fingerprint(
        our_price_series=list(reversed(own_a)),
        competitor_series=list(reversed(comp_a)),
        sales_rows=list(reversed(sales_a)),
        **common,
    )
    assert fp1 == fp2

    # Duplicate and contradictory constraint checks rejected
    _fresh_world(seeded_db)
    graph.run(AS_OF, db_url=seeded_db, llm=None)
    client = _client(seeded_db)
    oil = _find_rec(client, "OIL-001")
    with get_engine(seeded_db).begin() as conn:
        checks = conn.execute(text("SELECT constraints_checked FROM recs.recommendation WHERE id=:id"),
                              {"id": oil["id"]}).scalar_one()
        dup_checks = list(checks) + [checks[0]]
        conn.execute(text("UPDATE recs.recommendation SET constraints_checked = CAST(:c AS jsonb) WHERE id=:id"),
                     {"c": json.dumps(dup_checks), "id": oil["id"]})
    d_dup = client.get(f"/api/recommendations/{oil['id']}").json()
    assert d_dup["approvable"] is False
    assert "DUPLICATE_CONSTRAINT_CHECKS" in d_dup["reason_codes"]

    with get_engine(seeded_db).begin() as conn:
        contra = list(checks) + [{**checks[0], "passed": False, "detail": "contradiction"}]
        conn.execute(text("UPDATE recs.recommendation SET constraints_checked = CAST(:c AS jsonb) WHERE id=:id"),
                     {"c": json.dumps(contra), "id": oil["id"]})
    d_con = client.get(f"/api/recommendations/{oil['id']}").json()
    assert d_con["approvable"] is False
    assert "CONTRADICTORY_CONSTRAINT_CHECKS" in d_con["reason_codes"]


def test_p0_concurrent_approval_vs_evidence_revision(seeded_db):
    _fresh_world(seeded_db)
    graph.run(AS_OF, db_url=seeded_db, llm=None)
    client = _client(seeded_db)
    oil = _find_rec(client, "OIL-001")
    chk = client.get(f"/api/recommendations/{oil['id']}").json()["shown_checksum"]

    eng1 = create_engine(seeded_db, future=True)
    eng2 = create_engine(seeded_db, future=True)

    def _approve_worker():
        try:
            repo.decide(eng1, UUID(oil["id"]), "APPROVED", MANAGER.actor_id, "Concurrent approve", chk,
                        acknowledge_unvalidated_assumptions=True)
            return "APPROVED"
        except repo.Conflict:
            return "CONFLICT"

    def _revise_worker():
        with eng2.begin() as conn:
            conn.execute(text("""
                UPDATE facts.competitor_price SET price = 5.00
                WHERE sku='OIL-001' AND competitor_id='DISC' AND price_date=:d"""), {"d": AS_OF})
        graph.run(AS_OF, db_url=seeded_db, llm=None)
        return "REVISED"

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_rev = pool.submit(_revise_worker)
            f_app = pool.submit(_approve_worker)
            res_rev, res_app = f_rev.result(), f_app.result()
    finally:
        eng1.dispose()
        eng2.dispose()

    assert res_rev == "REVISED"
    assert res_app in {"APPROVED", "CONFLICT"}
    with get_engine(seeded_db).connect() as conn:
        assert audit.verify_chain(conn)["valid"] is True
        n_dec = conn.execute(text("SELECT count(*) FROM decisions.approval WHERE recommendation_id=:id"),
                             {"id": oil["id"]}).scalar_one()
        assert n_dec == (1 if res_app == "APPROVED" else 0)


def test_p1_newer_market_date_invalidates_older_pending_rec(seeded_db):
    _fresh_world(seeded_db)
    try:
        graph.run(AS_OF, db_url=seeded_db, llm=None)
        client = _client(seeded_db)
        oil = _find_rec(client, "OIL-001")
        # Insert a newer market date price row so business clock advances past AS_OF
        next_day = AS_OF + timedelta(days=1)
        with get_engine(seeded_db).begin() as conn:
            conn.execute(text("""
                INSERT INTO facts.our_price (sku, price_date, price, source, world_version)
                SELECT sku, :d, price, source, world_version FROM facts.our_price WHERE price_date = :prev"""),
                {"d": next_day, "prev": AS_OF})
        res, detail = _approve(client, oil["id"])
        assert res.status_code == 409
        assert "STALE_MARKET_DATE" in detail["reason_codes"]
        # Running agent on newer date durably invalidates the older pending row
        rerun = graph.run(next_day, db_url=seeded_db, llm=None)
        assert any(inv["id"] == oil["id"] and inv["reason_code"] == "SUPERSEDED_BY_NEWER_DATE"
                   for inv in rerun["invalidated"])
    finally:
        load(seeded_db)
