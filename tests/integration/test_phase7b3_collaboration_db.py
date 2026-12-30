"""Real PostgreSQL integration tests for Phase 7B-3 collaboration workflows.

Strictly targets the configured TEST_DATABASE_URL (never uc4, uc4_demo, or uc4_provenance_demo).
"""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from api.main import create_app
from db.migrate import migrate
from engines.commercial_decision import compute_comm_fp
from infra import audit
from infra.auth import DEMO_HEADER
from infra.db import get_engine
from policy import load_policy_snapshot

FORBIDDEN_DBS = {"uc4", "uc4_demo", "uc4_provenance_demo"}


def _safe_test_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    db_name = urlsplit(url).path.lstrip("/")
    assert db_name not in FORBIDDEN_DBS, f"Refusing to run integration tests against {db_name!r}"
    return url


@pytest.fixture(scope="module")
def collab_engine():
    url = _safe_test_url()
    eng = get_engine(url)
    with eng.connect() as conn:
        actual = conn.execute(text("SELECT current_database()")).scalar()
        assert actual not in FORBIDDEN_DBS, f"Refusing to touch {actual!r}"
    # Ensure migration 024 is applied (idempotent).
    migrate(url)
    return eng


@pytest.fixture()
def app_factory(monkeypatch):
    url = _safe_test_url()
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("AUTH_MODE", "demo")
    from infra import settings as settings_mod
    settings_mod.get_settings.cache_clear()

    def _make_client() -> TestClient:
        app = create_app(db_url=url, app_env="testing", auth_mode="demo")
        return TestClient(app)

    yield _make_client
    settings_mod.get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _clean_collab_state(collab_engine):
    """Isolate collaboration test records between tests without deleting immutable commercial rows."""
    with collab_engine.begin() as conn:
        actual = conn.execute(text("SELECT current_database()")).scalar()
        assert actual not in FORBIDDEN_DBS
        conn.execute(text("DELETE FROM collaboration.notification_receipt"))
        conn.execute(text("DELETE FROM collaboration.notification"))
        conn.execute(text("DELETE FROM collaboration.team_escalation"))
        conn.execute(text("DELETE FROM collaboration.submission_comment"))
        conn.execute(text("DELETE FROM collaboration.submission_transition"))
        conn.execute(text("DELETE FROM collaboration.submission"))


# ---------------------------------------------------------------------------
# 1. Schema, constraints, and migration idempotency
# ---------------------------------------------------------------------------

def test_schema_constraints_and_partial_unique_index(collab_engine):
    with collab_engine.connect() as conn:
        tables = set(conn.execute(text(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'collaboration'"
        )).scalars().all())
        assert tables == {
            "submission",
            "submission_comment",
            "submission_transition",
            "team_escalation",
            "notification",
            "notification_receipt",
        }
        indexes = set(conn.execute(text(
            "SELECT indexname FROM pg_indexes WHERE schemaname = 'collaboration'"
        )).scalars().all())
        assert "uq_collab_open_escalation_rec" in indexes
        assert "ix_collab_sub_author" in indexes
        assert "ix_collab_sub_cat_status" in indexes
        assert "ix_collab_notif_recipient" in indexes
        assert "ix_collab_notif_receipt_actor" in indexes


# ---------------------------------------------------------------------------
# 2. Full four-role workflow + restart persistence + commercial integrity
# ---------------------------------------------------------------------------

def test_end_to_end_four_role_workflow_and_restart_persistence(app_factory, collab_engine):
    emp = {DEMO_HEADER: "demo.employee"}
    mgr = {DEMO_HEADER: "demo.pricing.manager"}
    oils_mgr = {DEMO_HEADER: "demo.oils.manager"}
    director = {DEMO_HEADER: "demo.category.director"}
    viewer = {DEMO_HEADER: "demo.viewer"}

    with app_factory() as client:
        # --- Employee creates & edits draft ---
        r = client.post("/api/submissions/drafts", headers=emp, json={
            "title": "Rival drop on Sunflower Oil",
            "description": "Competitor lowered Sunflower Oil 1L shelf price to 1.82 across 3 nearby stores.",
            "submission_type": "COMPETITOR_PRICE_OBSERVATION",
            "category": "cooking_oils",
            "sku": "OIL-001",
            "store_id": "ST-M01",
            "priority": "HIGH",
            "reason_for_attention": "Margin risk on key KVI item",
            "evidence_refs": ["photo-01", "flyer-week48"],
            "idempotency_key": "idem-e2e-oil-001",
        })
        assert r.status_code == 201, r.text
        draft = r.json()
        sub_id = draft["submission_id"]
        assert draft["status"] == "DRAFT"
        assert draft["version"] == 1

        # Duplicate idempotency_key returns existing draft without duplicating
        dup = client.post("/api/submissions/drafts", headers=emp, json={
            "title": "Rival drop on Sunflower Oil",
            "description": "Competitor lowered Sunflower Oil 1L shelf price to 1.82 across 3 nearby stores.",
            "submission_type": "COMPETITOR_PRICE_OBSERVATION",
            "category": "cooking_oils",
            "idempotency_key": "idem-e2e-oil-001",
        })
        assert dup.status_code == 201
        assert dup.json()["submission_id"] == sub_id

        # Private draft is hidden from managers
        assert client.get(f"/api/submissions/{sub_id}", headers=mgr).status_code == 403

        # Edit draft with optimistic locking
        upd = client.patch(f"/api/submissions/{sub_id}", headers=emp, json={
            "expected_version": 1,
            "priority": "URGENT",
            "reason_for_attention": "Verified 1.82 price with receipt",
        })
        assert upd.status_code == 200
        assert upd.json()["version"] == 2
        assert upd.json()["priority"] == "URGENT"

        # Stale version rejected with 409
        assert client.patch(f"/api/submissions/{sub_id}", headers=emp, json={
            "expected_version": 1,
            "priority": "LOW",
        }).status_code == 409

        # Submit observation
        sub = client.post(f"/api/submissions/{sub_id}/submit", headers=emp, json={"expected_version": 2})
        assert sub.status_code == 200
        assert sub.json()["status"] == "SUBMITTED"
        assert sub.json()["version"] == 3

        # Duplicate submit rejected
        assert client.post(f"/api/submissions/{sub_id}/submit", headers=emp).status_code == 409

        # --- Viewer strictly read-only ---
        assert client.post("/api/submissions/drafts", headers=viewer, json={
            "title": "Blocked viewer draft",
            "description": "Viewer cannot submit observations into the collaboration workflow.",
            "submission_type": "OTHER",
            "category": "cooking_oils",
        }).status_code == 403
        assert client.get("/api/submissions/mine", headers=viewer).status_code == 403
        assert client.get("/api/submissions", headers=viewer).status_code == 403
        assert client.get("/api/team-review", headers=viewer).status_code == 403

        # --- Manager reviews, requests info, employee responds, manager accepts ---
        team_list = client.get("/api/submissions", headers=oils_mgr)
        assert team_list.status_code == 200
        assert any(i["submission_id"] == sub_id for i in team_list.json()["items"])

        rev = client.post(f"/api/submissions/{sub_id}/review", headers=mgr, json={"expected_version": 3})
        assert rev.status_code == 200
        assert rev.json()["status"] == "UNDER_REVIEW"
        assert rev.json()["version"] == 4

        req_info = client.post(
            f"/api/submissions/{sub_id}/request-info",
            headers=mgr,
            json={"expected_version": 4, "reason": "Please confirm exact pack size (1L vs 750ml)."},
        )
        assert req_info.status_code == 200
        assert req_info.json()["status"] == "INFORMATION_REQUESTED"
        assert req_info.json()["version"] == 5

        resp = client.post(
            f"/api/submissions/{sub_id}/respond",
            headers=emp,
            json={"expected_version": 5, "reason": "Confirmed 1L glass bottle, identical EAN."},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "UNDER_REVIEW"
        assert resp.json()["version"] == 6

        acc = client.post(
            f"/api/submissions/{sub_id}/accept",
            headers=mgr,
            json={"expected_version": 6, "reason": "Verified observation; accept for formal intake."},
        )
        assert acc.status_code == 200
        assert acc.json()["status"] == "ACCEPTED"
        assert acc.json()["version"] == 7

        # --- Convert accepted submission to formal commercial.recommendation ---
        conv = client.post(
            f"/api/submissions/{sub_id}/convert",
            headers=mgr,
            json={"expected_version": 7, "reason": "Create manual intake recommendation for director review."},
        )
        assert conv.status_code == 200, conv.text
        rec_id = conv.json()["linked_recommendation_id"]
        assert rec_id is not None

        # Duplicate conversion rejected
        assert client.post(f"/api/submissions/{sub_id}/convert", headers=mgr).status_code == 409

    # Verify canonical provenance, checksum & policy integrity directly in PostgreSQL
    with collab_engine.connect() as conn:
        rec_row = conn.execute(
            text("SELECT * FROM commercial.recommendation WHERE recommendation_id = :rid"),
            {"rid": UUID(rec_id)},
        ).mappings().one()
        ev = rec_row["evidence_snapshot"]
        assert ev["source_submission_id"] == sub_id
        assert ev["converted_by"] == "simulated:demo.pricing.manager"
        assert ev["evidence_origin"] == "DIRECT_CALL"
        assert ev["policy_file_sha256"] == load_policy_snapshot("commercial_decision.v1").sha256
        assert ev["evidence_refs"] == ["photo-01", "flyer-week48"]
        expected_fp = compute_comm_fp(ev)
        assert rec_row["evidence_fingerprint"] == expected_fp
        assert rec_row["content_checksum"] == compute_comm_fp({"ev_fp": expected_fp, "action": "HOLD_CURRENT_PRICE"})
        assert rec_row["requires_human_approval"] is True
        assert rec_row["escalation_required"] is True
        assert rec_row["assumption_sensitive"] is True
        assert rec_row["financial_status"] == "INSUFFICIENT_FINANCIAL_EVIDENCE"
        checksum = rec_row["content_checksum"]

    # --- Simulate FastAPI restart (brand-new app + TestClient instance) ---
    with app_factory() as client2:
        # Everything survived restart
        detail = client2.get(f"/api/submissions/{sub_id}", headers=emp)
        assert detail.status_code == 200
        d = detail.json()
        assert d["status"] == "CONVERTED_TO_RECOMMENDATION"
        assert d["linked_recommendation_id"] == rec_id
        assert len(d["comments"]) >= 3
        assert len(d["transitions"]) >= 6

        # Stale checksum rejected on escalation
        assert client2.post(
            f"/api/commercial/recommendations/{rec_id}/escalate",
            headers=mgr,
            json={"shown_checksum": "0" * 64, "reason": "Wrong checksum test"},
        ).status_code == 409

        # Manager escalates valid recommendation linked to source submission
        esc = client2.post(
            f"/api/commercial/recommendations/{rec_id}/escalate",
            headers=mgr,
            json={
                "shown_checksum": checksum,
                "reason": "Escalating manual intake recommendation for director sign-off.",
                "source_submission_id": sub_id,
            },
        )
        assert esc.status_code == 201, esc.text
        esc_id = esc.json()["escalation_id"]

        # Repeated escalation blocked by partial unique index / guard
        dup_esc = client2.post(
            f"/api/commercial/recommendations/{rec_id}/escalate",
            headers=mgr,
            json={"shown_checksum": checksum, "reason": "Duplicate escalation attempt"},
        )
        assert dup_esc.status_code == 409

        # Director inspects Team Review detail with linked submission
        tr_detail = client2.get(f"/api/team-review/{esc_id}", headers=director)
        assert tr_detail.status_code == 200
        tr = tr_detail.json()
        assert tr["source_submission"]["submission_id"] == sub_id
        assert tr["escalation_reason"] == "Escalating manual intake recommendation for director sign-off."

        # Pricing manager cannot approve team escalation
        assert client2.post(
            f"/api/team-review/{esc_id}/approve",
            headers=mgr,
            json={"shown_checksum": checksum, "reason": "Manager unauthorized", "acknowledge_unvalidated_assumptions": True},
        ).status_code == 403

        # Director approval WITHOUT risk ack fails (422)
        assert client2.post(
            f"/api/team-review/{esc_id}/approve",
            headers=director,
            json={"shown_checksum": checksum, "reason": "Director without risk ack", "acknowledge_unvalidated_assumptions": False},
        ).status_code == 422

        # Director approval WITH risk ack succeeds atomically
        approved = client2.post(
            f"/api/team-review/{esc_id}/approve",
            headers=director,
            json={"shown_checksum": checksum, "reason": "Approved after reviewing shelf evidence.", "acknowledge_unvalidated_assumptions": True},
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["escalation_status"] == "APPROVED"
        assert approved.json()["outcome"] == "APPROVED"

    # --- Second restart confirms director decision, notifications, and valid audit hash chain ---
    with app_factory() as client3:
        final_esc = client3.get(f"/api/team-review/{esc_id}", headers=director)
        assert final_esc.status_code == 200
        assert final_esc.json()["status"] == "APPROVED"
        assert final_esc.json()["recommendation_status"] == "APPROVED"

        mgr_notifs = client3.get("/api/workflow-notifications", headers=mgr).json()["items"]
        emp_notifs = client3.get("/api/workflow-notifications", headers=emp).json()["items"]
        dir_notifs = client3.get("/api/workflow-notifications", headers=director).json()["items"]
        assert any(n["event_type"] == "SUBMISSION_SUBMITTED" for n in mgr_notifs)
        assert any(n["event_type"] == "TEAM_ESCALATION_APPROVED" for n in mgr_notifs)
        assert any(n["event_type"] == "SUBMISSION_CONVERTED" for n in emp_notifs)
        assert any(n["event_type"] == "RECOMMENDATION_ESCALATED" for n in dir_notifs)

    with collab_engine.connect() as conn:
        chain = audit.verify_chain(conn)
        assert chain["valid"] is True, f"Broken audit chain: {chain}"


# ---------------------------------------------------------------------------
# 3. Cross-category notification isolation
# ---------------------------------------------------------------------------

def test_cross_category_notification_and_submission_isolation(app_factory):
    emp = {DEMO_HEADER: "demo.employee"}
    oils_mgr = {DEMO_HEADER: "demo.oils.manager"}
    global_mgr = {DEMO_HEADER: "demo.pricing.manager"}

    with app_factory() as client:
        r = client.post("/api/submissions/drafts", headers=emp, json={
            "title": "Snacks display promo issue",
            "description": "Promo end-cap missing shelf tags for snacks assortment in store ST-M01.",
            "submission_type": "PROMOTION_PERFORMANCE",
            "category": "snacks",
            "sku": "SNK-001",
            "priority": "NORMAL",
        })
        assert r.status_code == 201
        sid = r.json()["submission_id"]
        assert client.post(f"/api/submissions/{sid}/submit", headers=emp).status_code == 200

        # demo.oils.manager (cooking_oils only) MUST NOT see snacks submission or notification
        assert not any(
            i["submission_id"] == sid for i in client.get("/api/submissions", headers=oils_mgr).json()["items"]
        )
        assert client.get(f"/api/submissions/{sid}", headers=oils_mgr).status_code == 403
        assert not any(
            n["target_id"] == sid for n in client.get("/api/workflow-notifications", headers=oils_mgr).json()["items"]
        )

        # Global pricing manager DOES see snacks submission and notification
        assert any(
            i["submission_id"] == sid for i in client.get("/api/submissions", headers=global_mgr).json()["items"]
        )
        assert any(
            n["target_id"] == sid for n in client.get("/api/workflow-notifications", headers=global_mgr).json()["items"]
        )


# ---------------------------------------------------------------------------
# 4. Concurrency: simultaneous manager review & simultaneous director decisions
# ---------------------------------------------------------------------------

def test_concurrent_director_approve_vs_reject_is_atomic(app_factory, collab_engine):
    emp = {DEMO_HEADER: "demo.employee"}
    mgr = {DEMO_HEADER: "demo.pricing.manager"}
    director = {DEMO_HEADER: "demo.category.director"}

    with app_factory() as client:
        sid = client.post("/api/submissions/drafts", headers=emp, json={
            "title": "Concurrent race test note",
            "description": "Observation created solely to verify atomic concurrent director decisions.",
            "submission_type": "PRICING_OPPORTUNITY",
            "category": "cooking_oils",
            "sku": "OIL-RACE",
        }).json()["submission_id"]
        client.post(f"/api/submissions/{sid}/submit", headers=emp)
        client.post(f"/api/submissions/{sid}/review", headers=mgr)
        client.post(f"/api/submissions/{sid}/accept", headers=mgr)
        rec_id = client.post(f"/api/submissions/{sid}/convert", headers=mgr).json()["linked_recommendation_id"]

    with collab_engine.connect() as conn:
        checksum = conn.execute(
            text("SELECT content_checksum FROM commercial.recommendation WHERE recommendation_id = :rid"),
            {"rid": UUID(rec_id)},
        ).scalar_one()

    with app_factory() as client:
        esc_id = client.post(
            f"/api/commercial/recommendations/{rec_id}/escalate",
            headers=mgr,
            json={"shown_checksum": checksum, "reason": "Escalated for concurrency race verification", "source_submission_id": sid},
        ).json()["escalation_id"]

    def _hit(outcome: str) -> int:
        with app_factory() as c:
            r = c.post(
                f"/api/team-review/{esc_id}/{outcome}",
                headers=director,
                json={"shown_checksum": checksum, "reason": f"Concurrent {outcome}", "acknowledge_unvalidated_assumptions": True},
            )
            return r.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = sorted(pool.map(_hit, ["approve", "reject"]))

    assert codes == [200, 409], f"Expected exactly one 200 and one 409, got {codes}"

    with collab_engine.connect() as conn:
        rec_status = conn.execute(
            text("SELECT status FROM commercial.recommendation WHERE recommendation_id = :rid"),
            {"rid": UUID(rec_id)},
        ).scalar_one()
        esc_status = conn.execute(
            text("SELECT status FROM collaboration.team_escalation WHERE escalation_id = :eid"),
            {"eid": UUID(esc_id)},
        ).scalar_one()
        # NEVER allow split-brain status divergence!
        assert rec_status == esc_status
        assert rec_status in {"APPROVED", "REJECTED"}
        assert audit.verify_chain(conn)["valid"] is True


def test_concurrent_manager_review_and_decline_with_reason(app_factory, collab_engine):
    emp = {DEMO_HEADER: "demo.employee"}
    mgr = {DEMO_HEADER: "demo.pricing.manager"}

    with app_factory() as client:
        sid = client.post("/api/submissions/drafts", headers=emp, json={
            "title": "Simultaneous review test",
            "description": "Observation created to verify concurrent manager review locking.",
            "submission_type": "INVENTORY_ISSUE",
            "category": "cooking_oils",
            "sku": "OIL-REV",
            "idempotency_key": f"idem-rev-{uuid4()}",
        }).json()["submission_id"]
        client.post(f"/api/submissions/{sid}/submit", headers=emp)

    def _review(_: int) -> int:
        with app_factory() as c:
            return c.post(f"/api/submissions/{sid}/review", headers=mgr, json={"expected_version": 2}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = sorted(pool.map(_review, [1, 2]))
    assert codes == [200, 409], f"Expected [200, 409] for concurrent manager review, got {codes}"

    with app_factory() as client:
        # Declining without valid reason fails validation (422)
        assert client.post(f"/api/submissions/{sid}/decline", headers=mgr, json={"reason": "no"}).status_code == 422
        decl = client.post(
            f"/api/submissions/{sid}/decline",
            headers=mgr,
            json={"reason": "Already resolved by warehouse replenishment cycle."},
        )
        assert decl.status_code == 200
        assert decl.json()["status"] == "DECLINED"

    with collab_engine.connect() as conn:
        assert audit.verify_chain(conn)["valid"] is True
