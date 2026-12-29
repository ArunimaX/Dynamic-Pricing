"""FastAPI routes for Phase 7B-3 employee submissions, manager review queue,
team review / director escalations, and role-scoped workflow notifications.
"""
from __future__ import annotations

from typing import Any, Callable
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query

from contracts.collaboration import (
    CreateDraftRequest,
    EscalateRecommendationRequest,
    MandatoryReasonRequest,
    TeamDecisionRequest,
    UpdateDraftRequest,
    VersionedActionRequest,
)
from infra import collaboration_store as store
from infra import commercial_decision_store
from infra.auth import Principal, has_permission, require_permission


def _map_collab_err(exc: Exception) -> HTTPException:
    if isinstance(exc, store.CollabNotFound) or isinstance(exc, commercial_decision_store.CommercialRecNotFound):
        return HTTPException(404, str(exc))
    if isinstance(exc, store.CollabForbidden) or isinstance(exc, commercial_decision_store.CommercialAuthorityError):
        return HTTPException(403, str(exc))
    if isinstance(exc, store.CollabValidationError) or isinstance(exc, commercial_decision_store.CommercialRiskAckRequired):
        return HTTPException(422, str(exc))
    if isinstance(exc, store.CollabConflict):
        return HTTPException(409, {"message": str(exc), "reason_codes": exc.reason_codes, "requires_regeneration": False})
    if isinstance(exc, commercial_decision_store.CommercialRecConflict):
        return HTTPException(409, {"message": str(exc), "reason_codes": exc.reason_codes, "requires_regeneration": exc.requires_regeneration})
    return HTTPException(500, "unexpected workflow error")


def register_collaboration_routes(
    app: FastAPI,
    engine_fn: Callable[[], Any],
    principal_dep: Callable[..., Principal],
) -> None:
    # ---- Employee drafts & own submissions ----

    @app.post("/api/submissions/drafts", status_code=201)
    def create_submission_draft(
        body: CreateDraftRequest,
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        require_permission(principal, "save_draft")
        try:
            return store.create_draft(
                engine_fn(),
                principal=principal,
                title=body.title,
                description=body.description,
                submission_type=body.submission_type,
                category=body.category,
                sku=body.sku,
                store_id=body.store_id,
                priority=body.priority,
                reason_for_attention=body.reason_for_attention,
                evidence_refs=body.evidence_refs,
                idempotency_key=body.idempotency_key,
            )
        except Exception as exc:
            raise _map_collab_err(exc) from exc

    @app.get("/api/submissions/mine")
    def list_my_submissions(
        status: str | None = None,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        require_permission(principal, "view_own_submissions")
        return store.list_my_submissions(engine_fn(), principal=principal, status=status, limit=limit, offset=offset)

    @app.get("/api/submissions")
    def list_team_submissions(
        status: str | None = None,
        category: str | None = None,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        require_permission(principal, "view_team_submissions")
        return store.list_team_submissions(
            engine_fn(), principal=principal, status=status, category=category, limit=limit, offset=offset
        )

    @app.get("/api/submissions/{submission_id}")
    def get_submission(
        submission_id: UUID,
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        can_own = has_permission(principal, "view_own_submissions")
        can_team = has_permission(principal, "view_team_submissions")
        if not can_own and not can_team:
            raise HTTPException(403, f"role {principal.role!r} cannot view submissions")
        try:
            return store.get_submission_detail(
                engine_fn(), principal=principal, submission_id=submission_id, can_view_team=can_team
            )
        except Exception as exc:
            raise _map_collab_err(exc) from exc

    @app.patch("/api/submissions/{submission_id}")
    def patch_submission_draft(
        submission_id: UUID,
        body: UpdateDraftRequest,
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        require_permission(principal, "save_draft")
        updates = body.model_dump(exclude_unset=True, exclude={"expected_version"})
        try:
            return store.update_draft(
                engine_fn(),
                principal=principal,
                submission_id=submission_id,
                expected_version=body.expected_version,
                updates=updates,
            )
        except Exception as exc:
            raise _map_collab_err(exc) from exc

    @app.delete("/api/submissions/{submission_id}", status_code=204)
    def remove_submission_draft(
        submission_id: UUID,
        principal: Principal = Depends(principal_dep),
    ) -> None:
        require_permission(principal, "save_draft")
        try:
            store.delete_draft(engine_fn(), principal=principal, submission_id=submission_id)
        except Exception as exc:
            raise _map_collab_err(exc) from exc

    @app.post("/api/submissions/{submission_id}/submit")
    def submit_submission(
        submission_id: UUID,
        body: VersionedActionRequest | None = None,
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        require_permission(principal, "submit_observation")
        try:
            return store.submit_observation(
                engine_fn(),
                principal=principal,
                submission_id=submission_id,
                expected_version=body.expected_version if body else None,
            )
        except Exception as exc:
            raise _map_collab_err(exc) from exc

    @app.post("/api/submissions/{submission_id}/respond")
    def respond_info_request(
        submission_id: UUID,
        body: MandatoryReasonRequest,
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        require_permission(principal, "respond_info_request")
        try:
            return store.employee_respond(
                engine_fn(),
                principal=principal,
                submission_id=submission_id,
                reason=body.reason,
                expected_version=body.expected_version,
            )
        except Exception as exc:
            raise _map_collab_err(exc) from exc

    # ---- Pricing Manager review actions ----

    @app.post("/api/submissions/{submission_id}/review")
    def start_review(
        submission_id: UUID,
        body: VersionedActionRequest | None = None,
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        require_permission(principal, "view_team_submissions")
        try:
            return store.manager_transition(
                engine_fn(),
                principal=principal,
                submission_id=submission_id,
                target_status="UNDER_REVIEW",
                comment_kind="REVIEW_NOTE",
                reason=body.reason if body else None,
                expected_version=body.expected_version if body else None,
                action_name="SUBMISSION_UNDER_REVIEW",
            )
        except Exception as exc:
            raise _map_collab_err(exc) from exc

    @app.post("/api/submissions/{submission_id}/request-info")
    def request_info(
        submission_id: UUID,
        body: MandatoryReasonRequest,
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        require_permission(principal, "request_info")
        try:
            return store.manager_transition(
                engine_fn(),
                principal=principal,
                submission_id=submission_id,
                target_status="INFORMATION_REQUESTED",
                comment_kind="INFO_REQUEST",
                reason=body.reason,
                expected_version=body.expected_version,
                action_name="SUBMISSION_INFO_REQUESTED",
                notify_event="SUBMISSION_INFO_REQUESTED",
            )
        except Exception as exc:
            raise _map_collab_err(exc) from exc

    @app.post("/api/submissions/{submission_id}/accept")
    def accept_submission(
        submission_id: UUID,
        body: VersionedActionRequest | None = None,
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        require_permission(principal, "accept_submission")
        try:
            return store.manager_transition(
                engine_fn(),
                principal=principal,
                submission_id=submission_id,
                target_status="ACCEPTED",
                comment_kind="REVIEW_NOTE",
                reason=body.reason if body else None,
                expected_version=body.expected_version if body else None,
                action_name="SUBMISSION_ACCEPTED",
                notify_event="SUBMISSION_ACCEPTED",
            )
        except Exception as exc:
            raise _map_collab_err(exc) from exc

    @app.post("/api/submissions/{submission_id}/decline")
    def decline_submission(
        submission_id: UUID,
        body: MandatoryReasonRequest,
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        require_permission(principal, "decline_submission")
        try:
            return store.manager_transition(
                engine_fn(),
                principal=principal,
                submission_id=submission_id,
                target_status="DECLINED",
                comment_kind="DECLINE_REASON",
                reason=body.reason,
                expected_version=body.expected_version,
                action_name="SUBMISSION_DECLINED",
                notify_event="SUBMISSION_DECLINED",
            )
        except Exception as exc:
            raise _map_collab_err(exc) from exc

    @app.post("/api/submissions/{submission_id}/convert")
    def convert_submission(
        submission_id: UUID,
        body: VersionedActionRequest | None = None,
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        require_permission(principal, "convert_submission")
        try:
            return store.convert_to_recommendation(
                engine_fn(),
                principal=principal,
                submission_id=submission_id,
                reason=body.reason if body else None,
                expected_version=body.expected_version if body else None,
            )
        except Exception as exc:
            raise _map_collab_err(exc) from exc

    # ---- Team Review / Category Director escalation ----

    @app.post("/api/commercial/recommendations/{rec_id}/escalate", status_code=201)
    def escalate_commercial(
        rec_id: UUID,
        body: EscalateRecommendationRequest,
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        require_permission(principal, "escalate_recommendation")
        try:
            src_sid = UUID(body.source_submission_id) if body.source_submission_id else None
        except ValueError as exc:
            raise HTTPException(422, "invalid source_submission_id UUID") from exc
        try:
            return store.escalate_recommendation(
                engine_fn(),
                principal=principal,
                recommendation_id=rec_id,
                shown_checksum=body.shown_checksum,
                reason=body.reason,
                source_submission_id=src_sid,
            )
        except Exception as exc:
            raise _map_collab_err(exc) from exc

    @app.get("/api/team-review")
    def list_team_review(
        status: str | None = None,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        if not has_permission(principal, "review_escalated") and not has_permission(principal, "escalate_recommendation"):
            raise HTTPException(403, f"role {principal.role!r} cannot access team review queue")
        with engine_fn().connect() as conn:
            if not commercial_decision_store.has_team_escalation_table(conn):
                raise HTTPException(
                    503,
                    {
                        "message": "Team Review schema (migration 024: collaboration.team_escalation) is not applied on this database.",
                        "reason_codes": ["TEAM_REVIEW_SCHEMA_MISSING"],
                        "requires_regeneration": False,
                    },
                )
        return store.list_team_escalations(engine_fn(), principal=principal, status=status, limit=limit, offset=offset)

    @app.get("/api/team-review/{escalation_id}")
    def get_team_review_detail(
        escalation_id: UUID,
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        if not has_permission(principal, "review_escalated") and not has_permission(principal, "escalate_recommendation"):
            raise HTTPException(403, f"role {principal.role!r} cannot access team review detail")
        try:
            return store.get_team_escalation(engine_fn(), principal=principal, escalation_id=escalation_id)
        except Exception as exc:
            raise _map_collab_err(exc) from exc

    @app.post("/api/team-review/{escalation_id}/approve")
    def approve_team_review(
        escalation_id: UUID,
        body: TeamDecisionRequest,
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        require_permission(principal, "review_escalated")
        try:
            return store.decide_team_escalation(
                engine_fn(),
                principal=principal,
                escalation_id=escalation_id,
                outcome="APPROVED",
                reason=body.reason,
                shown_checksum=body.shown_checksum,
                acknowledge_unvalidated_assumptions=body.acknowledge_unvalidated_assumptions,
            )
        except Exception as exc:
            raise _map_collab_err(exc) from exc

    @app.post("/api/team-review/{escalation_id}/reject")
    def reject_team_review(
        escalation_id: UUID,
        body: TeamDecisionRequest,
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        require_permission(principal, "review_escalated")
        try:
            return store.decide_team_escalation(
                engine_fn(),
                principal=principal,
                escalation_id=escalation_id,
                outcome="REJECTED",
                reason=body.reason,
                shown_checksum=body.shown_checksum,
                acknowledge_unvalidated_assumptions=False,
            )
        except Exception as exc:
            raise _map_collab_err(exc) from exc

    # ---- Role-scoped workflow notifications ----

    @app.get("/api/workflow-notifications")
    def workflow_notifications(
        limit: int = Query(50, ge=1, le=200),
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        require_permission(principal, "view_data")
        return store.list_workflow_notifications(engine_fn(), principal=principal, limit=limit)

    @app.post("/api/workflow-notifications/{notification_id}/read")
    def mark_workflow_notification_read(
        notification_id: UUID,
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        require_permission(principal, "view_data")
        try:
            return store.mark_workflow_notification_read(
                engine_fn(), principal=principal, notification_id=notification_id
            )
        except Exception as exc:
            raise _map_collab_err(exc) from exc
