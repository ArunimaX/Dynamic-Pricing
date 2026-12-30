"""Phase 7B-3 unit tests: four-role RBAC matrix, submission state machine, Pydantic contracts, and route guards."""
from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from api.main import create_app
from contracts.collaboration import (
    SUBMISSION_TRANSITIONS,
    CreateDraftRequest,
    EscalateRecommendationRequest,
    MandatoryReasonRequest,
    TeamDecisionRequest,
    UpdateDraftRequest,
)
from infra.auth import (
    DEMO_HEADER,
    DEMO_PRINCIPALS,
    ROLE_PERMISSIONS,
    Principal,
    assigned_director_for_category,
    assigned_manager_for_category,
    category_in_scope,
    has_permission,
    org_assignment_summary,
    permissions_for_role,
)
from infra.oidc import ALLOWED_INTERNAL_ROLES, DEFAULT_ROLE_MAP

VALID_CHECKSUM = "a" * 64


# ---------------------------------------------------------------------------
# 1. Centralized four-role permission matrix & demo registry
# ---------------------------------------------------------------------------

def test_four_roles_present_in_matrix_and_demo_registry():
    assert set(ROLE_PERMISSIONS) == {
        "employee_contributor",
        "viewer",
        "pricing_manager",
        "category_director",
    }
    assert "demo.employee" in DEMO_PRINCIPALS
    assert DEMO_PRINCIPALS["demo.employee"].role == "employee_contributor"
    assert DEMO_PRINCIPALS["demo.employee"].allowed_categories == frozenset(
        {"cooking_oils", "snacks"}
    )
    assert "employee_contributor" in ALLOWED_INTERNAL_ROLES
    assert DEFAULT_ROLE_MAP["employee_contributor"] == "employee_contributor"
    assert DEFAULT_ROLE_MAP["EmployeeContributor"] == "employee_contributor"


def test_role_capabilities_enforced_strictly():
    viewer = DEMO_PRINCIPALS["demo.viewer"]
    emp = DEMO_PRINCIPALS["demo.employee"]
    mgr = DEMO_PRINCIPALS["demo.pricing.manager"]
    director = DEMO_PRINCIPALS["demo.category.director"]

    # Viewer is strictly read-only
    assert permissions_for_role(viewer.role) == frozenset({"view_data"})
    assert not has_permission(viewer, "save_draft")
    assert not has_permission(viewer, "approve_recommendation")

    # Employee can contribute, never review/approve/escalate
    for cap in ("view_data", "write_notes", "save_draft", "submit_observation", "view_own_submissions", "respond_info_request"):
        assert has_permission(emp, cap)
    for denied in ("view_team_submissions", "request_info", "accept_submission", "decline_submission", "convert_submission", "approve_recommendation", "reject_recommendation", "escalate_recommendation", "review_escalated"):
        assert not has_permission(emp, denied)

    # Manager can review/convert/approve/reject/escalate, not review_escalated
    for cap in ("view_team_submissions", "request_info", "accept_submission", "decline_submission", "convert_submission", "approve_recommendation", "reject_recommendation", "escalate_recommendation"):
        assert has_permission(mgr, cap)
    assert not has_permission(mgr, "review_escalated")

    # Director can review_escalated
    assert has_permission(director, "review_escalated")
    assert has_permission(director, "approve_recommendation")

    # Unknown role gets empty permissions (fail closed)
    assert permissions_for_role("unknown_role") == frozenset()


def test_category_scope_helper():
    oils_mgr = DEMO_PRINCIPALS["demo.oils.manager"]
    global_mgr = DEMO_PRINCIPALS["demo.pricing.manager"]
    assert category_in_scope(oils_mgr, "cooking_oils") is True
    assert category_in_scope(oils_mgr, "snacks") is False
    assert category_in_scope(oils_mgr, None) is False
    assert category_in_scope(global_mgr, "snacks") is True
    assert category_in_scope(global_mgr, None) is True


# ---------------------------------------------------------------------------
# 2. Submission lifecycle state machine
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("src", "dst", "allowed"),
    [
        ("DRAFT", "SUBMITTED", True),
        ("DRAFT", "ACCEPTED", False),
        ("DRAFT", "CONVERTED_TO_RECOMMENDATION", False),
        ("SUBMITTED", "UNDER_REVIEW", True),
        ("SUBMITTED", "ACCEPTED", False),
        ("UNDER_REVIEW", "INFORMATION_REQUESTED", True),
        ("UNDER_REVIEW", "ACCEPTED", True),
        ("UNDER_REVIEW", "DECLINED", True),
        ("UNDER_REVIEW", "CONVERTED_TO_RECOMMENDATION", False),
        ("INFORMATION_REQUESTED", "UNDER_REVIEW", True),
        ("INFORMATION_REQUESTED", "ACCEPTED", False),
        ("ACCEPTED", "CONVERTED_TO_RECOMMENDATION", True),
        ("ACCEPTED", "DECLINED", False),
        ("DECLINED", "CLOSED", True),
        ("DECLINED", "ACCEPTED", False),
        ("CONVERTED_TO_RECOMMENDATION", "CLOSED", True),
        ("CLOSED", "DRAFT", False),
    ],
)
def test_submission_transitions(src: str, dst: str, allowed: bool):
    assert (dst in SUBMISSION_TRANSITIONS[src]) is allowed


# ---------------------------------------------------------------------------
# 3. Strict Pydantic contracts
# ---------------------------------------------------------------------------

def test_create_draft_rejects_extra_fields_and_short_text():
    with pytest.raises(ValidationError):
        CreateDraftRequest(
            title="Valid title",
            description="Valid long enough description",
            submission_type="PRICING_OPPORTUNITY",
            category="cooking_oils",
            unexpected="boom",  # type: ignore[call-arg]
        )
    with pytest.raises(ValidationError):
        CreateDraftRequest(
            title="Hi",
            description="Too short",
            submission_type="PRICING_OPPORTUNITY",
            category="cooking_oils",
        )


def test_update_draft_requires_expected_version():
    with pytest.raises(ValidationError):
        UpdateDraftRequest(title="New title")  # type: ignore[call-arg]
    req = UpdateDraftRequest(expected_version=2, title="Updated valid title")
    assert req.expected_version == 2


def test_mandatory_reason_and_checksum_validation():
    with pytest.raises(ValidationError):
        MandatoryReasonRequest(reason="no")
    with pytest.raises(ValidationError):
        EscalateRecommendationRequest(shown_checksum="bad-hex", reason="Needs director review")
    with pytest.raises(ValidationError):
        TeamDecisionRequest(shown_checksum=VALID_CHECKSUM, reason="ok")
    ok = EscalateRecommendationRequest(shown_checksum=VALID_CHECKSUM, reason="High margin sensitivity")
    assert ok.shown_checksum == VALID_CHECKSUM


# ---------------------------------------------------------------------------
# 4. FastAPI route-level RBAC enforcement (no DB writes required)
# ---------------------------------------------------------------------------

@pytest.fixture()
def demo_client(monkeypatch):
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("AUTH_MODE", "demo")
    from infra import settings as settings_mod
    settings_mod.get_settings.cache_clear()
    test_app = create_app(app_env="testing", auth_mode="demo")
    with TestClient(test_app) as client:
        yield client
    settings_mod.get_settings.cache_clear()


def test_me_endpoint_returns_role_permissions(demo_client):
    r = demo_client.get("/api/me", headers={DEMO_HEADER: "demo.employee"})
    assert r.status_code == 200
    body = r.json()
    assert body["role"] == "employee_contributor"
    assert set(body["permissions"]) == set(ROLE_PERMISSIONS["employee_contributor"])
    assert "demo.employee" in body["available_demo_principals"]


def test_collaboration_routes_reject_viewer_writes(demo_client):
    headers = {DEMO_HEADER: "demo.viewer"}
    assert demo_client.post(
        "/api/submissions/drafts",
        headers=headers,
        json={
            "title": "Viewer attempt",
            "description": "Viewer must not be able to create drafts.",
            "submission_type": "OTHER",
            "category": "cooking_oils",
        },
    ).status_code == 403
    assert demo_client.get("/api/submissions/mine", headers=headers).status_code == 403
    assert demo_client.get("/api/submissions", headers=headers).status_code == 403
    assert demo_client.get("/api/team-review", headers=headers).status_code == 403
    assert demo_client.post(
        "/api/commercial/recommendations/00000000-0000-4000-8000-000000000001/escalate",
        headers=headers,
        json={"shown_checksum": VALID_CHECKSUM, "reason": "Viewer cannot escalate"},
    ).status_code == 403


def test_collaboration_routes_reject_employee_manager_and_director_actions(demo_client):
    headers = {DEMO_HEADER: "demo.employee"}
    sub_id = "00000000-0000-4000-8000-000000000010"
    assert demo_client.get("/api/submissions", headers=headers).status_code == 403
    assert demo_client.post(f"/api/submissions/{sub_id}/review", headers=headers, json={}).status_code == 403
    assert demo_client.post(
        f"/api/submissions/{sub_id}/request-info",
        headers=headers,
        json={"reason": "Need receipt photo"},
    ).status_code == 403
    assert demo_client.post(f"/api/submissions/{sub_id}/accept", headers=headers, json={}).status_code == 403
    assert demo_client.post(
        f"/api/submissions/{sub_id}/decline",
        headers=headers,
        json={"reason": "Insufficient evidence"},
    ).status_code == 403
    assert demo_client.post(f"/api/submissions/{sub_id}/convert", headers=headers, json={}).status_code == 403
    assert demo_client.get("/api/team-review", headers=headers).status_code == 403
    assert demo_client.post(
        "/api/commercial/recommendations/00000000-0000-4000-8000-000000000001/escalate",
        headers=headers,
        json={"shown_checksum": VALID_CHECKSUM, "reason": "Employee cannot escalate"},
    ).status_code == 403


def test_pricing_manager_cannot_approve_team_escalation_but_director_can_reach_store(demo_client):
    esc_id = "00000000-0000-4000-8000-000000000099"
    payload = {"shown_checksum": VALID_CHECKSUM, "reason": "Director review decision"}

    # Pricing manager blocked at route permission check before touching DB
    r_mgr = demo_client.post(
        f"/api/team-review/{esc_id}/approve",
        headers={DEMO_HEADER: "demo.pricing.manager"},
        json=payload,
    )
    assert r_mgr.status_code == 403

    # Category director passes route RBAC and invokes collaboration store
    with patch("api.main.get_engine", return_value=object()), \
         patch("api.collaboration_routes.store.decide_team_escalation") as mock_decide:
        mock_decide.return_value = {"escalation_id": esc_id, "status": "APPROVED"}
        r_dir = demo_client.post(
            f"/api/team-review/{esc_id}/approve",
            headers={DEMO_HEADER: "demo.category.director"},
            json=payload,
        )
    assert r_dir.status_code == 200
    assert r_dir.json()["status"] == "APPROVED"
    mock_decide.assert_called_once()


def test_deny_mode_and_unknown_demo_principal_rejected(monkeypatch):
    monkeypatch.setenv("APP_ENV", "testing")
    from infra import settings as settings_mod
    settings_mod.get_settings.cache_clear()
    deny_app = create_app(app_env="testing", auth_mode="deny")
    with TestClient(deny_app) as client:
        assert client.get("/api/submissions/mine").status_code == 403
        assert client.get("/api/team-review").status_code == 403
        assert client.get("/api/workflow-notifications").status_code == 403

    demo_app = create_app(app_env="testing", auth_mode="demo")
    with TestClient(demo_app) as client:
        assert client.get("/api/submissions/mine", headers={DEMO_HEADER: "demo.hacker"}).status_code == 403
    settings_mod.get_settings.cache_clear()


def test_director_cannot_escalate_already_escalated_recommendation():
    from unittest.mock import MagicMock
    from uuid import uuid4
    from infra import collaboration_store as cstore

    fake_rec = {
        "recommendation_id": uuid4(),
        "category": "snacks",
        "status": "PENDING",
        "content_checksum": VALID_CHECKSUM,
        "escalation_required": True,
    }
    mock_conn = MagicMock()
    mock_conn.execute.return_value.mappings.return_value.first.return_value = fake_rec
    mock_engine = MagicMock()
    mock_engine.begin.return_value.__enter__.return_value = mock_conn

    with pytest.raises(cstore.CollabConflict) as exc_info:
        cstore.escalate_recommendation(
            mock_engine,
            principal=DEMO_PRINCIPALS["demo.category.director"],
            recommendation_id=fake_rec["recommendation_id"],
            shown_checksum=VALID_CHECKSUM,
            reason="Should not self-escalate",
        )
    assert "ALREADY_ESCALATED_TO_DIRECTOR" in exc_info.value.reason_codes


def test_deterministic_org_hierarchy_and_me_metadata(demo_client):
    assert assigned_manager_for_category("cooking_oils") == "simulated:demo.oils.manager"
    assert assigned_manager_for_category("snacks") == "simulated:demo.pricing.manager"
    assert assigned_manager_for_category("beverages") == "simulated:demo.pricing.manager"
    assert assigned_manager_for_category("unknown_cat") == "simulated:demo.pricing.manager"
    assert assigned_director_for_category("cooking_oils") == "simulated:demo.category.director"
    assert assigned_director_for_category("snacks") == "simulated:demo.category.director"

    emp_summary = org_assignment_summary(DEMO_PRINCIPALS["demo.employee"])
    assert emp_summary["approval_authority_level"] == "NONE"
    assert emp_summary["managed_categories"] == []
    assert emp_summary["responsible_manager_by_category"] == {
        "cooking_oils": "simulated:demo.oils.manager",
        "snacks": "simulated:demo.pricing.manager",
    }

    r = demo_client.get("/api/me", headers={DEMO_HEADER: "demo.employee"})
    assert r.status_code == 200
    body = r.json()
    assert body["org_hierarchy"]["responsible_manager_by_category"]["cooking_oils"] == "simulated:demo.oils.manager"
    assert body["org_hierarchy"]["authorizing_director_by_category"]["cooking_oils"] == "simulated:demo.category.director"

    r_dir = demo_client.get("/api/me", headers={DEMO_HEADER: "demo.category.director"})
    assert r_dir.status_code == 200
    assert r_dir.json()["org_hierarchy"]["approval_authority_level"] == "DIRECTOR"


def test_submit_observation_stamps_assigned_manager_deterministically():
    from unittest.mock import MagicMock
    from uuid import uuid4
    from infra import collaboration_store as cstore

    sid = uuid4()
    draft_row = {
        "submission_id": sid,
        "author_id": "simulated:demo.employee",
        "author_role": "employee_contributor",
        "title": "Test cooking oil observation",
        "description": "Competitor lowered shelf price significantly in cooking oils.",
        "submission_type": "COMPETITOR_PRICE_OBSERVATION",
        "category": "cooking_oils",
        "priority": "HIGH",
        "status": "DRAFT",
        "assigned_manager_id": None,
        "version": 1,
    }
    submitted_row = {**draft_row, "status": "SUBMITTED", "assigned_manager_id": "simulated:demo.oils.manager", "version": 2}
    mock_conn = MagicMock()
    mock_conn.execute.return_value.mappings.return_value.first.return_value = draft_row
    mock_conn.execute.return_value.mappings.return_value.one.return_value = submitted_row
    mock_engine = MagicMock()
    mock_engine.begin.return_value.__enter__.return_value = mock_conn

    out = cstore.submit_observation(
        mock_engine,
        principal=DEMO_PRINCIPALS["demo.employee"],
        submission_id=sid,
        expected_version=1,
    )
    assert out["assigned_manager_id"] == "simulated:demo.oils.manager"
    assert out["expected_manager_id"] == "simulated:demo.oils.manager"
    assert out["authorizing_director_id"] == "simulated:demo.category.director"
    # Confirm SQL UPDATE received the server-derived assigned_mgr parameter
    update_calls = [c for c in mock_conn.execute.call_args_list if "SET status = 'SUBMITTED'" in str(c.args[0])]
    assert len(update_calls) == 1
    assert update_calls[0].args[1]["assigned_mgr"] == "simulated:demo.oils.manager"


def test_mark_workflow_notification_read_auth_validation_and_anti_idor(demo_client):
    from infra import collaboration_store as cstore

    nid = "00000000-0000-4000-8000-000000000123"
    # Invalid UUID rejected by FastAPI validation
    assert demo_client.post(
        "/api/workflow-notifications/not-a-uuid/read",
        headers={DEMO_HEADER: "demo.employee"},
    ).status_code == 422

    # Unknown demo principal rejected (403)
    assert demo_client.post(
        f"/api/workflow-notifications/{nid}/read",
        headers={DEMO_HEADER: "demo.hacker"},
    ).status_code == 403

    # Foreign / missing notification returns 404 anti-IDOR
    with patch("api.main.get_engine", return_value=object()), \
         patch("api.collaboration_routes.store.mark_workflow_notification_read", side_effect=cstore.CollabNotFound("notification not found")):
        r_404 = demo_client.post(
            f"/api/workflow-notifications/{nid}/read",
            headers={DEMO_HEADER: "demo.viewer"},
        )
    assert r_404.status_code == 404

    # Empty category scope fails closed in store without hitting DB
    from unittest.mock import MagicMock
    from uuid import UUID
    mock_eng = MagicMock()
    empty_mgr = Principal("simulated:empty.mgr", "pricing_manager", frozenset(), simulated=True)
    with pytest.raises(cstore.CollabNotFound):
        cstore.mark_workflow_notification_read(mock_eng, principal=empty_mgr, notification_id=UUID(nid))
    mock_eng.begin.assert_not_called()

    # Valid direct-recipient mark-as-read updates notification.read_at via COALESCE
    mock_conn = MagicMock()
    direct_row = {
        "notification_id": UUID(nid),
        "recipient_actor_id": "simulated:demo.employee",
        "recipient_role": None,
        "category": "cooking_oils",
        "event_type": "SUBMISSION_INFO_REQUESTED",
        "target_type": "submission",
        "target_id": "sub-1",
        "title": "Need pack size",
        "detail": "Confirm 1L vs 750ml",
        "created_at": "2026-12-29T00:00:00+00:00",
        "read_at": "2026-12-29T01:00:00+00:00",
    }
    mock_conn.execute.return_value.mappings.return_value.first.side_effect = [direct_row, direct_row]
    mock_eng.begin.return_value.__enter__.return_value = mock_conn
    res = cstore.mark_workflow_notification_read(
        mock_eng, principal=DEMO_PRINCIPALS["demo.employee"], notification_id=UUID(nid)
    )
    assert res["notification_id"] == nid
    assert res["read_at"] == "2026-12-29T01:00:00+00:00"
    update_sql = str(mock_conn.execute.call_args_list[1].args[0])
    assert "UPDATE collaboration.notification" in update_sql
    assert "COALESCE(read_at, now())" in update_sql

    # Valid role-broadcast mark-as-read upserts into collaboration.notification_receipt
    mock_conn_bc = MagicMock()
    bc_row = {
        "notification_id": UUID(nid),
        "recipient_actor_id": None,
        "recipient_role": "pricing_manager",
        "category": "cooking_oils",
        "event_type": "SUBMISSION_SUBMITTED",
        "target_type": "submission",
        "target_id": "sub-1",
        "title": "New observation",
        "detail": "Submitted",
        "created_at": "2026-12-29T00:00:00+00:00",
        "read_at": None,
    }
    mock_conn_bc.execute.return_value.mappings.return_value.first.return_value = bc_row
    mock_conn_bc.execute.return_value.mappings.return_value.one.return_value = {
        "read_at": "2026-12-29T02:00:00+00:00",
    }
    mock_eng.begin.return_value.__enter__.return_value = mock_conn_bc
    res_bc = cstore.mark_workflow_notification_read(
        mock_eng, principal=DEMO_PRINCIPALS["demo.oils.manager"], notification_id=UUID(nid)
    )
    assert res_bc["read_at"] == "2026-12-29T02:00:00+00:00"
    sqls = [str(c.args[0]) for c in mock_conn_bc.execute.call_args_list]
    assert any("INSERT INTO collaboration.notification_receipt" in s and "ON CONFLICT" in s for s in sqls)
    assert not any("UPDATE collaboration.notification" in s for s in sqls)


def test_deny_mode_blocks_mark_notification_read(monkeypatch):
    monkeypatch.setenv("APP_ENV", "testing")
    from infra import settings as settings_mod
    settings_mod.get_settings.cache_clear()
    deny_app = create_app(app_env="testing", auth_mode="deny")
    with TestClient(deny_app) as client:
        assert client.post("/api/workflow-notifications/00000000-0000-4000-8000-000000000123/read").status_code == 403
    settings_mod.get_settings.cache_clear()
