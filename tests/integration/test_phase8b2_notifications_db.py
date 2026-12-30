"""Phase 8B Stage 2 PostgreSQL integration tests: complete recipient-scoped workflow notifications.

Verifies:
- All four roles (`employee_contributor`, `viewer`, `pricing_manager`, `category_director`)
- Sequence A: Manager requests info -> employee receives, reads, persists across reload/restart
- Sequence B: Employee responds -> assigned manager receives, other category manager does NOT
- Sequence C: Manager escalates -> director receives, mark-as-read does NOT alter escalation state
- Sequence D: Director approves/rejects -> submitting manager receives outcome referencing rec & escalation
- Security: cross-user/cross-category/viewer mark-as-read returns 404 anti-IDOR; invalid UUID returns 422;
  empty scope fails closed; repeated mark-as-read is idempotent preserving original read_at/created_at/detail
- Atomicity: failed workflow transition leaves zero notifications
"""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from api.main import create_app, get_principal
from db.migrate import migrate
from infra.auth import DEMO_HEADER, Principal
from infra.db import get_engine

FORBIDDEN_DBS = {"uc4", "uc4_demo", "uc4_provenance_demo", "uc4_collaboration_demo"}


def _safe_test_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    db_name = urlsplit(url).path.lstrip("/")
    assert db_name not in FORBIDDEN_DBS, f"Refusing to run integration tests against {db_name!r}"
    return url


@pytest.fixture(scope="module")
def notif_engine():
    url = _safe_test_url()
    eng = get_engine(url)
    with eng.connect() as conn:
        actual = conn.execute(text("SELECT current_database()")).scalar()
        assert actual not in FORBIDDEN_DBS, f"Refusing to touch {actual!r}"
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
        return TestClient(create_app(db_url=url, app_env="testing", auth_mode="demo"))

    yield _make_client
    settings_mod.get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _clean_collab_state(notif_engine):
    with notif_engine.begin() as conn:
        actual = conn.execute(text("SELECT current_database()")).scalar()
        assert actual not in FORBIDDEN_DBS
        conn.execute(text("DELETE FROM collaboration.notification_receipt"))
        conn.execute(text("DELETE FROM collaboration.notification"))
        conn.execute(text("DELETE FROM collaboration.team_escalation"))
        conn.execute(text("DELETE FROM collaboration.submission_comment"))
        conn.execute(text("DELETE FROM collaboration.submission_transition"))
        conn.execute(text("DELETE FROM collaboration.submission"))


def test_sequences_a_to_d_persistence_idempotency_and_anti_idor(app_factory, notif_engine):
    emp = {DEMO_HEADER: "demo.employee"}
    oils_mgr = {DEMO_HEADER: "demo.oils.manager"}
    global_mgr = {DEMO_HEADER: "demo.pricing.manager"}
    director = {DEMO_HEADER: "demo.category.director"}
    viewer = {DEMO_HEADER: "demo.viewer"}

    with app_factory() as client:
        # ---- Sequence A: Employee submits cooking_oils -> Oils Manager requests info ----
        sid = client.post("/api/submissions/drafts", headers=emp, json={
            "title": "Sunflower oil shelf gap",
            "description": "Competitor dropped 1L sunflower oil price by 12p across local stores.",
            "submission_type": "COMPETITOR_PRICE_OBSERVATION",
            "category": "cooking_oils",
            "sku": "OIL-001",
            "priority": "HIGH",
        }).json()["submission_id"]
        assert client.post(f"/api/submissions/{sid}/submit", headers=emp).status_code == 200
        assert client.post(f"/api/submissions/{sid}/review", headers=oils_mgr).status_code == 200

        # Invalid transition fails (409) and MUST NOT create a duplicate/spurious notification
        with notif_engine.connect() as conn:
            before_fail = conn.execute(text("SELECT count(*) FROM collaboration.notification")).scalar_one()
        assert client.post(f"/api/submissions/{sid}/convert", headers=oils_mgr, json={}).status_code == 409
        with notif_engine.connect() as conn:
            after_fail = conn.execute(text("SELECT count(*) FROM collaboration.notification")).scalar_one()
        assert after_fail == before_fail

        # Request info with valid reason -> employee receives notification
        req = client.post(
            f"/api/submissions/{sid}/request-info",
            headers=oils_mgr,
            json={"reason": "Confirm exact bottle size and promo tag date."},
        )
        assert req.status_code == 200

        emp_resp = client.get("/api/workflow-notifications", headers=emp)
        assert emp_resp.status_code == 200
        emp_body = emp_resp.json()
        assert emp_body["unread_count"] == 1
        assert emp_body["total"] == 1
        info_notif = emp_body["items"][0]
        info_nid = info_notif["notification_id"]
        assert info_notif["event_type"] == "SUBMISSION_INFO_REQUESTED"
        assert info_notif["recipient_actor_id"] == "simulated:demo.employee"
        assert info_notif["target_type"] == "submission"
        assert info_notif["target_id"] == sid
        assert info_notif["read_at"] is None

        # Cross-user / viewer / invalid UUID security checks
        assert client.post("/api/workflow-notifications/not-a-uuid/read", headers=emp).status_code == 422
        assert client.post(f"/api/workflow-notifications/{info_nid}/read", headers=oils_mgr).status_code == 404
        assert client.post(f"/api/workflow-notifications/{info_nid}/read", headers=global_mgr).status_code == 404
        assert client.post(f"/api/workflow-notifications/{info_nid}/read", headers=director).status_code == 404
        assert client.post(f"/api/workflow-notifications/{info_nid}/read", headers=viewer).status_code == 404

        # Viewer sees 0 notifications
        assert client.get("/api/workflow-notifications", headers=viewer).json()["items"] == []
        assert client.get("/api/workflow-notifications", headers=viewer).json()["unread_count"] == 0

        # Employee marks own notification as read -> idempotent repeated call preserves original read_at
        r1 = client.post(f"/api/workflow-notifications/{info_nid}/read", headers=emp)
        assert r1.status_code == 200, r1.text
        body1 = r1.json()
        assert body1["read_at"] is not None
        assert body1["created_at"] == info_notif["created_at"]
        assert body1["detail"] == info_notif["detail"]

        r2 = client.post(f"/api/workflow-notifications/{info_nid}/read", headers=emp)
        assert r2.status_code == 200
        assert r2.json()["read_at"] == body1["read_at"]

        # Unread count drops to 0
        assert client.get("/api/workflow-notifications", headers=emp).json()["unread_count"] == 0

        # ---- Sequence B: Employee responds -> ONLY assigned manager (demo.oils.manager) receives ----
        assert client.post(
            f"/api/submissions/{sid}/respond",
            headers=emp,
            json={"reason": "Verified 1L bottle, promo valid through Friday."},
        ).status_code == 200

        oils_items = client.get("/api/workflow-notifications", headers=oils_mgr).json()["items"]
        global_items = client.get("/api/workflow-notifications", headers=global_mgr).json()["items"]
        assert any(n["event_type"] == "SUBMISSION_INFO_PROVIDED" and n["target_id"] == sid for n in oils_items)
        assert not any(n["event_type"] == "SUBMISSION_INFO_PROVIDED" and n["target_id"] == sid for n in global_items)

        # ---- Accept & convert ----
        assert client.post(f"/api/submissions/{sid}/accept", headers=oils_mgr, json={"reason": "Verified"}).status_code == 200
        conv = client.post(f"/api/submissions/{sid}/convert", headers=oils_mgr, json={"reason": "Formal review"})
        assert conv.status_code == 200
        rec_id = conv.json()["linked_recommendation_id"]

    with notif_engine.connect() as conn:
        checksum = conn.execute(
            text("SELECT content_checksum FROM commercial.recommendation WHERE recommendation_id = :rid"),
            {"rid": UUID(rec_id)},
        ).scalar_one()

    # Simulate API restart before Sequences C & D
    with app_factory() as client2:
        # Read state from Sequence A survived restart
        emp_after = client2.get("/api/workflow-notifications", headers=emp).json()["items"]
        matched = next(n for n in emp_after if n["notification_id"] == info_nid)
        assert matched["read_at"] == body1["read_at"]

        # ---- Sequence C: Manager escalates -> Director receives; mark-as-read does NOT alter escalation ----
        esc = client2.post(
            f"/api/commercial/recommendations/{rec_id}/escalate",
            headers=oils_mgr,
            json={
                "shown_checksum": checksum,
                "reason": "Escalating sunflower oil match for director approval.",
                "source_submission_id": sid,
            },
        )
        assert esc.status_code == 201, esc.text
        esc_id = esc.json()["escalation_id"]

        dir_notifs = client2.get("/api/workflow-notifications", headers=director).json()["items"]
        esc_notif = next(n for n in dir_notifs if n["event_type"] == "RECOMMENDATION_ESCALATED" and n["target_id"] == esc_id)
        assert client2.post(f"/api/workflow-notifications/{esc_notif['notification_id']}/read", headers=emp).status_code == 404
        assert client2.post(f"/api/workflow-notifications/{esc_notif['notification_id']}/read", headers=oils_mgr).status_code == 404
        assert client2.post(f"/api/workflow-notifications/{esc_notif['notification_id']}/read", headers=director).status_code == 200

        # Business state remains OPEN after director marks notification read
        assert client2.get(f"/api/team-review/{esc_id}", headers=director).json()["status"] == "OPEN"

        # ---- Sequence D: Director approves -> submitting manager receives outcome referencing rec & escalation ----
        approved = client2.post(
            f"/api/team-review/{esc_id}/approve",
            headers=director,
            json={
                "shown_checksum": checksum,
                "reason": "Approved based on verified shelf evidence.",
                "acknowledge_unvalidated_assumptions": True,
            },
        )
        assert approved.status_code == 200

        oils_after = client2.get("/api/workflow-notifications", headers=oils_mgr).json()["items"]
        outcome_notif = next(n for n in oils_after if n["event_type"] == "TEAM_ESCALATION_APPROVED" and n["target_id"] == esc_id)
        assert rec_id in outcome_notif["detail"]
        assert outcome_notif["recipient_actor_id"] == "simulated:demo.oils.manager"
        # Global manager was not the submitting manager and must NOT receive this direct notification
        global_after = client2.get("/api/workflow-notifications", headers=global_mgr).json()["items"]
        assert not any(n["event_type"] == "TEAM_ESCALATION_APPROVED" and n["target_id"] == esc_id for n in global_after)


def test_cross_category_and_empty_scope_notification_isolation(app_factory, notif_engine):
    url = _safe_test_url()
    emp = {DEMO_HEADER: "demo.employee"}
    oils_mgr = {DEMO_HEADER: "demo.oils.manager"}
    global_mgr = {DEMO_HEADER: "demo.pricing.manager"}

    with app_factory() as client:
        sid = client.post("/api/submissions/drafts", headers=emp, json={
            "title": "Snacks category isolation check",
            "description": "Observation exclusively in snacks to prove oils manager isolation.",
            "submission_type": "PROMOTION_PERFORMANCE",
            "category": "snacks",
            "sku": "SNK-001",
        }).json()["submission_id"]
        assert client.post(f"/api/submissions/{sid}/submit", headers=emp).status_code == 200

        global_items = client.get("/api/workflow-notifications", headers=global_mgr).json()["items"]
        snk_notif = next(n for n in global_items if n["target_id"] == sid)

        # Oils manager cannot list or mark snacks notification read (404 anti-IDOR)
        assert not any(
            n["target_id"] == sid for n in client.get("/api/workflow-notifications", headers=oils_mgr).json()["items"]
        )
        assert client.post(f"/api/workflow-notifications/{snk_notif['notification_id']}/read", headers=oils_mgr).status_code == 404

    # Empty category scope fails closed on both GET and POST /read
    empty_app = create_app(db_url=url)
    empty_mgr = Principal("simulated:empty.mgr", "pricing_manager", frozenset(), simulated=True)
    empty_app.dependency_overrides[get_principal] = lambda: empty_mgr
    with TestClient(empty_app) as empty_client:
        body = empty_client.get("/api/workflow-notifications").json()
        assert body["items"] == []
        assert body["unread_count"] == 0
        assert empty_client.post(f"/api/workflow-notifications/{snk_notif['notification_id']}/read").status_code == 404

    # Unrelated notification read_at remained NULL in PostgreSQL
    with notif_engine.connect() as conn:
        read_at = conn.execute(
            text("SELECT read_at FROM collaboration.notification WHERE notification_id = :nid"),
            {"nid": UUID(snk_notif["notification_id"])},
        ).scalar_one()
    assert read_at is None


def test_broadcast_per_recipient_receipts_two_managers_concurrency_and_restart(notif_engine):
    url = _safe_test_url()
    mgr_a = Principal("simulated:test.oils.manager.a", "pricing_manager", frozenset({"cooking_oils"}), simulated=True)
    mgr_b = Principal("simulated:test.oils.manager.b", "pricing_manager", frozenset({"cooking_oils"}), simulated=True)
    snacks_mgr = Principal("simulated:test.snacks.manager", "pricing_manager", frozenset({"snacks"}), simulated=True)
    empty_mgr = Principal("simulated:test.empty.manager", "pricing_manager", frozenset(), simulated=True)

    def _client(principal: Principal) -> TestClient:
        app = create_app(db_url=url)
        app.dependency_overrides[get_principal] = lambda: principal
        return TestClient(app)

    nid = uuid4()
    with notif_engine.begin() as conn:
        # Deliberately populate legacy shared notification.read_at on a broadcast row:
        # Stage 2.1 MUST ignore it and treat missing per-user receipts as unread!
        conn.execute(
            text(
                """
                INSERT INTO collaboration.notification
                  (notification_id, recipient_role, recipient_actor_id, category, event_type,
                   target_type, target_id, title, detail, read_at)
                VALUES
                  (:nid, 'pricing_manager', NULL, 'cooking_oils', 'SUBMISSION_SUBMITTED',
                   'submission', :tid, 'Broadcast oils note', 'Two managers must track independent read state.', now())
                """
            ),
            {"nid": nid, "tid": str(uuid4())},
        )

    # 1. Both managers retrieve notification and see it UNREAD (despite legacy shared read_at)
    with _client(mgr_a) as ca, _client(mgr_b) as cb:
        ra0 = ca.get("/api/workflow-notifications").json()
        rb0 = cb.get("/api/workflow-notifications").json()
        assert ra0["unread_count"] == 1 and rb0["unread_count"] == 1
        assert ra0["items"][0]["notification_id"] == str(nid)
        assert ra0["items"][0]["read_at"] is None
        assert rb0["items"][0]["read_at"] is None

        # Cross-category and empty-scope fail closed (404 anti-IDOR)
        with _client(snacks_mgr) as cs, _client(empty_mgr) as ce:
            assert cs.get("/api/workflow-notifications").json()["items"] == []
            assert cs.post(f"/api/workflow-notifications/{nid}/read").status_code == 404
            assert ce.get("/api/workflow-notifications").json()["items"] == []
            assert ce.post(f"/api/workflow-notifications/{nid}/read").status_code == 404

        # 2. Manager A marks it as read (concurrent duplicate calls create ONLY 1 receipt)
        def _mark_a(_: int) -> str:
            with _client(mgr_a) as c:
                r = c.post(f"/api/workflow-notifications/{nid}/read")
                assert r.status_code == 200, r.text
                return r.json()["read_at"]

        with ThreadPoolExecutor(max_workers=4) as pool:
            ts_a_list = list(pool.map(_mark_a, range(4)))
        assert len(set(ts_a_list)) == 1
        ts_a = ts_a_list[0]

        # 3. Manager A sees READ (unread=0); Manager B STILL sees UNREAD (unread=1)!
        ra1 = ca.get("/api/workflow-notifications").json()
        rb1 = cb.get("/api/workflow-notifications").json()
        assert ra1["unread_count"] == 0
        assert ra1["items"][0]["read_at"] == ts_a
        assert rb1["unread_count"] == 1
        assert rb1["items"][0]["read_at"] is None

        # Repeated call for Manager A preserves original read_at
        assert ca.post(f"/api/workflow-notifications/{nid}/read").json()["read_at"] == ts_a

    # 4. Concurrent mark-as-read by Manager B and another distinct actor succeed with separate receipts
    mgr_c = Principal("simulated:test.oils.manager.c", "pricing_manager", frozenset({"cooking_oils"}), simulated=True)

    def _mark_actor(p: Principal) -> str:
        with _client(p) as c:
            r = c.post(f"/api/workflow-notifications/{nid}/read")
            assert r.status_code == 200, r.text
            return r.json()["read_at"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        ts_b, ts_c = list(pool.map(_mark_actor, [mgr_b, mgr_c]))
    assert ts_b is not None and ts_c is not None

    # 5. Simulate API restart: every manager retains their own exact receipt timestamp
    with _client(mgr_a) as ca2, _client(mgr_b) as cb2, _client(mgr_c) as cc2:
        assert ca2.get("/api/workflow-notifications").json()["items"][0]["read_at"] == ts_a
        assert ca2.get("/api/workflow-notifications").json()["unread_count"] == 0
        assert cb2.get("/api/workflow-notifications").json()["items"][0]["read_at"] == ts_b
        assert cb2.get("/api/workflow-notifications").json()["unread_count"] == 0
        assert cc2.get("/api/workflow-notifications").json()["items"][0]["read_at"] == ts_c
        assert cc2.get("/api/workflow-notifications").json()["unread_count"] == 0

    with notif_engine.connect() as conn:
        receipt_count = conn.execute(
            text("SELECT count(*) FROM collaboration.notification_receipt WHERE notification_id = :nid"),
            {"nid": nid},
        ).scalar_one()
        assert receipt_count == 3
