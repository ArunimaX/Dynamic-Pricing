"""Transactional PostgreSQL store for Phase 7B-3 employee submissions, manager review,
formal commercial recommendation conversion, team escalations, and workflow notifications.
"""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text

from contracts.collaboration import SUBMISSION_TRANSITIONS
from engines.commercial_decision import compute_comm_fp
from infra import audit, commercial_decision_store
from infra.auth import (
    Principal,
    assigned_director_for_category,
    assigned_manager_for_category,
    category_in_scope,
)
from policy import load_policy_snapshot


class CollabNotFound(LookupError):
    pass


class CollabForbidden(PermissionError):
    pass


class CollabConflict(RuntimeError):
    def __init__(self, message: str, reason_codes: list[str] | None = None) -> None:
        super().__init__(message)
        self.reason_codes = reason_codes or ["CONFLICT"]


class CollabValidationError(ValueError):
    pass


def _sha256_json(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _serialize_row(row: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in dict(row).items():
        if isinstance(v, UUID):
            out[k] = str(v)
        elif hasattr(v, "isoformat"):
            out[k] = v.isoformat()
        elif hasattr(v, "quantize"):
            out[k] = str(v)
        else:
            out[k] = v
    return out


def _serialize_submission(row: Any) -> dict[str, Any]:
    out = _serialize_row(row)
    cat = out.get("category")
    out["expected_manager_id"] = assigned_manager_for_category(cat)
    out["authorizing_director_id"] = assigned_director_for_category(cat)
    return out


def _record_transition(
    conn: Connection,
    *,
    submission_id: UUID,
    from_status: str | None,
    to_status: str,
    actor: Principal,
    reason: str | None,
    correlation_id: UUID | None = None,
) -> None:
    conn.execute(
        text(
            """
            INSERT INTO collaboration.submission_transition
              (transition_id, submission_id, from_status, to_status, actor_id, actor_role, reason, correlation_id)
            VALUES (:tid, :sid, :frm, :to, :aid, :arole, :reason, :cid)
            """
        ),
        {
            "tid": uuid4(),
            "sid": submission_id,
            "frm": from_status,
            "to": to_status,
            "aid": actor.actor_id,
            "arole": actor.role,
            "reason": reason,
            "cid": correlation_id,
        },
    )


def _record_comment(
    conn: Connection,
    *,
    submission_id: UUID,
    actor: Principal,
    comment_kind: str,
    body: str,
) -> dict[str, Any]:
    cid = uuid4()
    row = conn.execute(
        text(
            """
            INSERT INTO collaboration.submission_comment
              (comment_id, submission_id, author_id, author_role, comment_kind, body)
            VALUES (:cid, :sid, :aid, :arole, :kind, :body)
            RETURNING *
            """
        ),
        {
            "cid": cid,
            "sid": submission_id,
            "aid": actor.actor_id,
            "arole": actor.role,
            "kind": comment_kind,
            "body": body.strip(),
        },
    ).mappings().one()
    return _serialize_row(row)


def _notify(
    conn: Connection,
    *,
    recipient_role: str | None,
    recipient_actor_id: str | None,
    category: str | None,
    event_type: str,
    target_type: str,
    target_id: str,
    title: str,
    detail: str,
) -> None:
    conn.execute(
        text(
            """
            INSERT INTO collaboration.notification
              (notification_id, recipient_role, recipient_actor_id, category, event_type, target_type, target_id, title, detail)
            VALUES (:nid, :rrole, :ractor, :cat, :etype, :ttype, :tid, :title, :detail)
            """
        ),
        {
            "nid": uuid4(),
            "rrole": recipient_role,
            "ractor": recipient_actor_id,
            "cat": category,
            "etype": event_type,
            "ttype": target_type,
            "tid": target_id,
            "title": title,
            "detail": detail,
        },
    )


def _check_transition(current: str, target: str) -> None:
    allowed = SUBMISSION_TRANSITIONS.get(current, frozenset())
    if target not in allowed:
        raise CollabConflict(
            f"invalid submission transition from {current} to {target}",
            reason_codes=["INVALID_TRANSITION"],
        )


def _check_version(row_version: int, expected: int | None) -> None:
    if expected is not None and int(row_version) != int(expected):
        raise CollabConflict(
            f"stale submission version: expected {expected}, current is {row_version}",
            reason_codes=["STALE_VERSION"],
        )


def _load_submission_for_update(conn: Connection, submission_id: UUID) -> dict[str, Any]:
    row = conn.execute(
        text("SELECT * FROM collaboration.submission WHERE submission_id = :sid FOR UPDATE"),
        {"sid": submission_id},
    ).mappings().first()
    if row is None:
        raise CollabNotFound("submission not found")
    return dict(row)


def _assert_can_view_submission(row: dict[str, Any], principal: Principal, *, can_view_team: bool) -> None:
    if row["author_id"] == principal.actor_id:
        return
    if can_view_team and category_in_scope(principal, row["category"]):
        if row["status"] == "DRAFT":
            raise CollabForbidden("cannot view another user's private draft")
        return
    raise CollabForbidden("not authorized to access this submission")


def create_draft(
    engine: Engine,
    *,
    principal: Principal,
    title: str,
    description: str,
    submission_type: str,
    category: str,
    sku: str | None = None,
    store_id: str | None = None,
    priority: str = "NORMAL",
    reason_for_attention: str = "",
    evidence_refs: list[str] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    if not category_in_scope(principal, category):
        raise CollabForbidden(f"category {category!r} is outside your authorized scope")

    with engine.begin() as conn:
        if idempotency_key:
            existing = conn.execute(
                text("SELECT * FROM collaboration.submission WHERE idempotency_key = :k"),
                {"k": idempotency_key},
            ).mappings().first()
            if existing is not None:
                if existing["author_id"] != principal.actor_id:
                    raise CollabConflict("duplicate idempotency key", ["DUPLICATE_SUBMISSION"])
                return _serialize_submission(existing)

        sid = uuid4()
        row = conn.execute(
            text(
                """
                INSERT INTO collaboration.submission (
                  submission_id, author_id, author_role, title, description,
                  submission_type, sku, category, store_id, priority,
                  reason_for_attention, evidence_refs, status, idempotency_key, version
                )
                VALUES (
                  :sid, :aid, :arole, :title, :desc, :stype, :sku, :cat, :store,
                  :prio, :reason, CAST(:refs AS jsonb), 'DRAFT', :idem, 1
                )
                RETURNING *
                """
            ),
            {
                "sid": sid,
                "aid": principal.actor_id,
                "arole": principal.role,
                "title": title.strip(),
                "desc": description.strip(),
                "stype": submission_type,
                "sku": sku.strip() if sku else None,
                "cat": category.strip(),
                "store": store_id.strip() if store_id else None,
                "prio": priority,
                "reason": reason_for_attention.strip(),
                "refs": json.dumps([r.strip() for r in (evidence_refs or []) if r and r.strip()]),
                "idem": idempotency_key,
            },
        ).mappings().one()

        _record_transition(conn, submission_id=sid, from_status=None, to_status="DRAFT", actor=principal, reason="Draft created")
        audit.append(
            conn,
            principal.actor_id,
            "SUBMISSION_DRAFT_CREATED",
            f"submission:{sid}",
            {"category": category, "submission_type": submission_type, "sku": sku},
        )
        return _serialize_submission(row)


def update_draft(
    engine: Engine,
    *,
    principal: Principal,
    submission_id: UUID,
    expected_version: int,
    updates: dict[str, Any],
) -> dict[str, Any]:
    with engine.begin() as conn:
        row = _load_submission_for_update(conn, submission_id)
        if row["author_id"] != principal.actor_id:
            raise CollabForbidden("only the author can edit a draft")
        if row["status"] != "DRAFT":
            raise CollabConflict("submitted records cannot be edited directly", ["NOT_A_DRAFT"])
        _check_version(row["version"], expected_version)

        new_cat = updates.get("category", row["category"])
        if not category_in_scope(principal, new_cat):
            raise CollabForbidden(f"category {new_cat!r} is outside your authorized scope")

        new_refs = updates.get("evidence_refs")
        refs_json = (
            json.dumps([r.strip() for r in new_refs if r and r.strip()])
            if new_refs is not None
            else json.dumps(row["evidence_refs"] or [])
        )

        updated = conn.execute(
            text(
                """
                UPDATE collaboration.submission
                SET title = :title,
                    description = :desc,
                    submission_type = :stype,
                    category = :cat,
                    sku = :sku,
                    store_id = :store,
                    priority = :prio,
                    reason_for_attention = :reason,
                    evidence_refs = CAST(:refs AS jsonb),
                    version = version + 1,
                    updated_at = now()
                WHERE submission_id = :sid
                RETURNING *
                """
            ),
            {
                "sid": submission_id,
                "title": (updates.get("title") or row["title"]).strip(),
                "desc": (updates.get("description") or row["description"]).strip(),
                "stype": updates.get("submission_type") or row["submission_type"],
                "cat": new_cat.strip(),
                "sku": updates["sku"].strip() if "sku" in updates and updates["sku"] else (None if "sku" in updates else row["sku"]),
                "store": updates["store_id"].strip() if "store_id" in updates and updates["store_id"] else (None if "store_id" in updates else row["store_id"]),
                "prio": updates.get("priority") or row["priority"],
                "reason": updates["reason_for_attention"].strip() if "reason_for_attention" in updates and updates["reason_for_attention"] is not None else row["reason_for_attention"],
                "refs": refs_json,
            },
        ).mappings().one()
        return _serialize_submission(updated)


def delete_draft(engine: Engine, *, principal: Principal, submission_id: UUID) -> None:
    with engine.begin() as conn:
        row = _load_submission_for_update(conn, submission_id)
        if row["author_id"] != principal.actor_id:
            raise CollabForbidden("only the author can delete their draft")
        if row["status"] != "DRAFT":
            raise CollabConflict("only DRAFT submissions can be deleted", ["NOT_A_DRAFT"])
        conn.execute(text("DELETE FROM collaboration.submission WHERE submission_id = :sid"), {"sid": submission_id})
        audit.append(
            conn,
            principal.actor_id,
            "SUBMISSION_DRAFT_DELETED",
            f"submission:{submission_id}",
            {"category": row["category"]},
        )


def submit_observation(
    engine: Engine,
    *,
    principal: Principal,
    submission_id: UUID,
    expected_version: int | None = None,
) -> dict[str, Any]:
    with engine.begin() as conn:
        row = _load_submission_for_update(conn, submission_id)
        if row["author_id"] != principal.actor_id:
            raise CollabForbidden("only the author can submit this observation")
        _check_version(row["version"], expected_version)
        _check_transition(row["status"], "SUBMITTED")

        assigned_mgr = assigned_manager_for_category(row["category"])
        updated = conn.execute(
            text(
                """
                UPDATE collaboration.submission
                SET status = 'SUBMITTED',
                    assigned_manager_id = :assigned_mgr,
                    submitted_at = now(),
                    updated_at = now(),
                    version = version + 1
                WHERE submission_id = :sid
                RETURNING *
                """
            ),
            {"sid": submission_id, "assigned_mgr": assigned_mgr},
        ).mappings().one()

        cid = uuid4()
        _record_transition(
            conn,
            submission_id=submission_id,
            from_status="DRAFT",
            to_status="SUBMITTED",
            actor=principal,
            reason=f"Submitted for Pricing Manager review (assigned to {assigned_mgr})",
            correlation_id=cid,
        )
        _notify(
            conn,
            recipient_role="pricing_manager",
            recipient_actor_id=None,
            category=row["category"],
            event_type="SUBMISSION_SUBMITTED",
            target_type="submission",
            target_id=str(submission_id),
            title=f"New observation: {row['title']}",
            detail=f"{principal.actor_id} submitted a {row['priority']} priority observation in {row['category']} (assigned to {assigned_mgr}).",
        )
        audit.append(
            conn,
            principal.actor_id,
            "SUBMISSION_SUBMITTED",
            f"submission:{submission_id}",
            {
                "from_status": "DRAFT",
                "to_status": "SUBMITTED",
                "category": row["category"],
                "assigned_manager_id": assigned_mgr,
                "correlation_id": str(cid),
            },
        )
        return _serialize_submission(updated)


def list_my_submissions(
    engine: Engine,
    *,
    principal: Principal,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    clauses = ["author_id = :aid"]
    params: dict[str, Any] = {"aid": principal.actor_id, "limit": limit, "offset": offset}
    if status:
        clauses.append("status = :status")
        params["status"] = status
    where = " AND ".join(clauses)
    # Predicates assembled strictly from internal literals; all values bound via params.
    with engine.connect() as conn:
        total = int(conn.execute(text(f"SELECT count(*) FROM collaboration.submission WHERE {where}"), params).scalar() or 0)  # nosec B608
        rows = conn.execute(
            text(f"SELECT * FROM collaboration.submission WHERE {where} ORDER BY updated_at DESC, submission_id DESC LIMIT :limit OFFSET :offset"),  # nosec B608
            params,
        ).mappings().all()
    return {"items": [_serialize_submission(r) for r in rows], "limit": limit, "offset": offset, "total": total}


def list_team_submissions(
    engine: Engine,
    *,
    principal: Principal,
    status: str | None = None,
    category: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    clauses = ["status <> 'DRAFT'"]
    params: dict[str, Any] = {"limit": limit, "offset": offset}
    if category:
        if not category_in_scope(principal, category):
            return {"items": [], "limit": limit, "offset": offset, "total": 0}
        clauses.append("category = :cat")
        params["cat"] = category
    elif principal.allowed_categories is not None:
        if not principal.allowed_categories:
            return {"items": [], "limit": limit, "offset": offset, "total": 0}
        clauses.append("category = ANY(:cats)")
        params["cats"] = sorted(principal.allowed_categories)
    if status:
        clauses.append("status = :status")
        params["status"] = status
    where = " AND ".join(clauses)
    # Predicates assembled strictly from internal literals; all values bound via params.
    with engine.connect() as conn:
        total = int(conn.execute(text(f"SELECT count(*) FROM collaboration.submission WHERE {where}"), params).scalar() or 0)  # nosec B608
        rows = conn.execute(
            text(f"SELECT * FROM collaboration.submission WHERE {where} ORDER BY submitted_at DESC NULLS LAST, submission_id DESC LIMIT :limit OFFSET :offset"),  # nosec B608
            params,
        ).mappings().all()
    return {"items": [_serialize_submission(r) for r in rows], "limit": limit, "offset": offset, "total": total}


def get_submission_detail(
    engine: Engine,
    *,
    principal: Principal,
    submission_id: UUID,
    can_view_team: bool,
) -> dict[str, Any]:
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT * FROM collaboration.submission WHERE submission_id = :sid"),
            {"sid": submission_id},
        ).mappings().first()
        if row is None:
            raise CollabNotFound("submission not found")
        row_d = dict(row)
        _assert_can_view_submission(row_d, principal, can_view_team=can_view_team)
        comments = conn.execute(
            text("SELECT * FROM collaboration.submission_comment WHERE submission_id = :sid ORDER BY created_at ASC"),
            {"sid": submission_id},
        ).mappings().all()
        transitions = conn.execute(
            text("SELECT * FROM collaboration.submission_transition WHERE submission_id = :sid ORDER BY created_at ASC"),
            {"sid": submission_id},
        ).mappings().all()
    out = _serialize_submission(row_d)
    out["comments"] = [_serialize_row(c) for c in comments]
    out["transitions"] = [_serialize_row(t) for t in transitions]
    return out


def manager_transition(
    engine: Engine,
    *,
    principal: Principal,
    submission_id: UUID,
    target_status: str,
    comment_kind: str | None = None,
    reason: str | None = None,
    expected_version: int | None = None,
    action_name: str,
    notify_event: str | None = None,
) -> dict[str, Any]:
    with engine.begin() as conn:
        row = _load_submission_for_update(conn, submission_id)
        if not category_in_scope(principal, row["category"]):
            raise CollabForbidden(f"category {row['category']!r} is outside your authorized scope")
        _check_version(row["version"], expected_version)
        _check_transition(row["status"], target_status)

        if target_status in {"INFORMATION_REQUESTED", "DECLINED"} and (not reason or len(reason.strip()) < 3):
            raise CollabValidationError("a reason of at least 3 characters is required")

        updated = conn.execute(
            text(
                """
                UPDATE collaboration.submission
                SET status = :to_status,
                    assigned_manager_id = COALESCE(assigned_manager_id, :mgr),
                    decision_reason = CASE WHEN :to_status IN ('DECLINED', 'ACCEPTED') THEN :reason ELSE decision_reason END,
                    version = version + 1,
                    updated_at = now()
                WHERE submission_id = :sid
                RETURNING *
                """
            ),
            {
                "sid": submission_id,
                "to_status": target_status,
                "mgr": principal.actor_id,
                "reason": reason.strip() if reason else None,
            },
        ).mappings().one()

        cid = uuid4()
        _record_transition(conn, submission_id=submission_id, from_status=row["status"], to_status=target_status, actor=principal, reason=reason, correlation_id=cid)
        if comment_kind and reason and reason.strip():
            _record_comment(conn, submission_id=submission_id, actor=principal, comment_kind=comment_kind, body=reason)

        if notify_event:
            _notify(
                conn,
                recipient_role=None,
                recipient_actor_id=row["author_id"],
                category=row["category"],
                event_type=notify_event,
                target_type="submission",
                target_id=str(submission_id),
                title=f"Submission {target_status.replace('_', ' ').lower()}: {row['title']}",
                detail=reason.strip() if reason else f"Updated by {principal.actor_id}.",
            )

        audit.append(
            conn,
            principal.actor_id,
            action_name,
            f"submission:{submission_id}",
            {"from_status": row["status"], "to_status": target_status, "reason": reason, "correlation_id": str(cid)},
        )
        return _serialize_submission(updated)


def employee_respond(
    engine: Engine,
    *,
    principal: Principal,
    submission_id: UUID,
    reason: str,
    expected_version: int | None = None,
) -> dict[str, Any]:
    with engine.begin() as conn:
        row = _load_submission_for_update(conn, submission_id)
        if row["author_id"] != principal.actor_id:
            raise CollabForbidden("only the submission author can respond to information requests")
        _check_version(row["version"], expected_version)
        _check_transition(row["status"], "UNDER_REVIEW")

        updated = conn.execute(
            text(
                """
                UPDATE collaboration.submission
                SET status = 'UNDER_REVIEW',
                    version = version + 1,
                    updated_at = now()
                WHERE submission_id = :sid
                RETURNING *
                """
            ),
            {"sid": submission_id},
        ).mappings().one()

        cid = uuid4()
        _record_comment(conn, submission_id=submission_id, actor=principal, comment_kind="INFO_RESPONSE", body=reason)
        _record_transition(conn, submission_id=submission_id, from_status="INFORMATION_REQUESTED", to_status="UNDER_REVIEW", actor=principal, reason=reason, correlation_id=cid)
        _notify(
            conn,
            recipient_role="pricing_manager",
            recipient_actor_id=row["assigned_manager_id"],
            category=row["category"],
            event_type="SUBMISSION_INFO_PROVIDED",
            target_type="submission",
            target_id=str(submission_id),
            title=f"Employee responded: {row['title']}",
            detail=reason.strip(),
        )
        audit.append(
            conn,
            principal.actor_id,
            "SUBMISSION_INFO_RESPONDED",
            f"submission:{submission_id}",
            {"from_status": "INFORMATION_REQUESTED", "to_status": "UNDER_REVIEW", "correlation_id": str(cid)},
        )
        return _serialize_submission(updated)


def convert_to_recommendation(
    engine: Engine,
    *,
    principal: Principal,
    submission_id: UUID,
    reason: str | None = None,
    expected_version: int | None = None,
) -> dict[str, Any]:
    """Convert an ACCEPTED employee observation into a formal linked commercial.recommendation.

    Preserves all Commercial immutability, checksum, policy, risk-acknowledgement, and
    director-escalation safeguards. Does NOT bypass pricing policy or alter the submission history.
    """
    with engine.begin() as conn:
        row = _load_submission_for_update(conn, submission_id)
        if not category_in_scope(principal, row["category"]):
            raise CollabForbidden(f"category {row['category']!r} is outside your authorized scope")
        _check_version(row["version"], expected_version)
        _check_transition(row["status"], "CONVERTED_TO_RECOMMENDATION")

        run_id = uuid4()
        rec_id = uuid4()
        now_utc = datetime.now(UTC)
        origin_date = now_utc.date()
        expires_at = now_utc + timedelta(days=7)

        conn.execute(
            text(
                """
                INSERT INTO commercial.agent_run
                  (run_id, agent_id, agent_version, world_version, scenario_id, origin_date, status, recommendation_count, policy_version)
                VALUES
                  (:run_id, 'commercial_decision_agent', 'comm-manual-intake@1.0.0', 'manual-intake', :scenario, :origin_date, 'COMPLETED', 1, 'uc4-policy-1.0')
                """
            ),
            {"run_id": run_id, "scenario": f"submission-{submission_id}", "origin_date": origin_date},
        )

        policy_snap = load_policy_snapshot("commercial_decision.v1")
        evidence_snapshot = {
            "snapshot_schema_version": "2.0",
            "source_type": "EMPLOYEE_SUBMISSION_INTAKE",
            "evidence_origin": "DIRECT_CALL",
            "policy_file_sha256": policy_snap.sha256,
            "source_submission_id": str(submission_id),
            "source_author_id": row["author_id"],
            "converted_by": principal.actor_id,
            "submission_type": row["submission_type"],
            "evidence_refs": row["evidence_refs"] or [],
            "agent_contributions": [],
        }
        evidence_fingerprint = compute_comm_fp(evidence_snapshot)
        content_checksum = compute_comm_fp({"ev_fp": evidence_fingerprint, "action": "HOLD_CURRENT_PRICE"})
        explanation = (
            f"Manual intake from employee observation '{row['title']}' ({str(submission_id)[:8]}). "
            f"{row['description'][:300]}"
        )

        conn.execute(
            text(
                """
                INSERT INTO commercial.recommendation (
                  recommendation_id, run_id, agent_id, agent_version, world_version, scenario_id,
                  sku, category, location_scope, origin_date, selected_action, alternatives,
                  revenue_impact_vs_hold, gross_margin_impact_vs_hold, stock_feasible,
                  financial_status, risk_classification, assumption_sensitive, escalation_required,
                  status, execution_status, explanation, explanation_source,
                  policy_version, calculation_version, evidence_fingerprint, content_checksum,
                  requires_human_approval, estimation_flag, reason_codes, assumptions,
                  evidence_snapshot, idempotency_key, expires_at
                )
                VALUES (
                  :rec_id, :run_id, 'commercial_decision_agent', 'comm-manual-intake@1.0.0', 'manual-intake', :scenario,
                  :sku, :cat, :loc, :origin_date, 'HOLD_CURRENT_PRICE', '[]'::jsonb,
                  0, 0, true,
                  'INSUFFICIENT_FINANCIAL_EVIDENCE', 'MODERATE', true, true,
                  'PENDING', 'DISABLED_NO_COMMERCIAL_ACTION_EXECUTED', :explanation, 'template',
                  'uc4-policy-1.0', 'manual-intake@1.0.0', :ev_fp, :checksum,
                  true, 'ESTIMATE', ARRAY['MANUAL_SUBMISSION_INTAKE','REQUIRES_FULL_POLICY_EVALUATION'],
                  ARRAY['Originated from employee observation; no automated price or margin impact computed.'],
                  CAST(:ev_snap AS jsonb), :idem, :expires_at
                )
                """
            ),
            {
                "rec_id": rec_id,
                "run_id": run_id,
                "scenario": f"submission-{submission_id}",
                "sku": row["sku"] or "UNSPECIFIED",
                "cat": row["category"],
                "loc": row["store_id"] or "NATIONAL",
                "origin_date": origin_date,
                "explanation": explanation,
                "ev_fp": evidence_fingerprint,
                "checksum": content_checksum,
                "ev_snap": json.dumps(evidence_snapshot),
                "idem": f"submission-convert-{submission_id}",
                "expires_at": expires_at,
            },
        )

        updated = conn.execute(
            text(
                """
                UPDATE collaboration.submission
                SET status = 'CONVERTED_TO_RECOMMENDATION',
                    linked_recommendation_id = :rec_id,
                    version = version + 1,
                    updated_at = now()
                WHERE submission_id = :sid
                RETURNING *
                """
            ),
            {"sid": submission_id, "rec_id": rec_id},
        ).mappings().one()

        cid = uuid4()
        note = reason.strip() if reason and reason.strip() else f"Converted to formal recommendation {rec_id}"
        _record_comment(conn, submission_id=submission_id, actor=principal, comment_kind="CONVERSION_NOTE", body=note)
        _record_transition(conn, submission_id=submission_id, from_status="ACCEPTED", to_status="CONVERTED_TO_RECOMMENDATION", actor=principal, reason=note, correlation_id=cid)
        _notify(
            conn,
            recipient_role=None,
            recipient_actor_id=row["author_id"],
            category=row["category"],
            event_type="SUBMISSION_CONVERTED",
            target_type="recommendation",
            target_id=str(rec_id),
            title=f"Observation converted to recommendation: {row['title']}",
            detail=f"Linked recommendation {rec_id} created for formal review.",
        )
        audit.append(
            conn,
            principal.actor_id,
            "SUBMISSION_CONVERTED_TO_RECOMMENDATION",
            f"submission:{submission_id}",
            {"recommendation_id": str(rec_id), "category": row["category"], "correlation_id": str(cid)},
        )
        out = _serialize_submission(updated)
        out["linked_recommendation_id"] = str(rec_id)
        return out


def escalate_recommendation(
    engine: Engine,
    *,
    principal: Principal,
    recommendation_id: UUID,
    shown_checksum: str,
    reason: str,
    source_submission_id: UUID | None = None,
) -> dict[str, Any]:
    with engine.begin() as conn:
        rec = conn.execute(
            text("SELECT * FROM commercial.recommendation WHERE recommendation_id = :rid"),
            {"rid": recommendation_id},
        ).mappings().first()
        if rec is None:
            raise CollabNotFound("commercial recommendation not found")
        if not category_in_scope(principal, rec["category"]):
            raise CollabForbidden(f"category {rec['category']!r} is outside your authorized scope")
        if rec["status"] != "PENDING":
            raise CollabConflict(f"cannot escalate recommendation in status {rec['status']}", ["NOT_PENDING"])
        if rec["content_checksum"] != shown_checksum:
            raise CollabConflict("recommendation checksum mismatch; refresh before escalating", ["CHECKSUM_MISMATCH"])
        if rec.get("escalation_required") and principal.role == "category_director":
            raise CollabConflict(
                "recommendation is already escalated for Category Director review; review and decide it directly",
                ["ALREADY_ESCALATED_TO_DIRECTOR"],
            )

        existing = conn.execute(
            text("SELECT escalation_id FROM collaboration.team_escalation WHERE recommendation_id = :rid AND status = 'OPEN'"),
            {"rid": recommendation_id},
        ).scalar()
        if existing is not None:
            raise CollabConflict("recommendation already has an open team escalation", ["DUPLICATE_ESCALATION"])

        eid = uuid4()
        row = conn.execute(
            text(
                """
                INSERT INTO collaboration.team_escalation (
                  escalation_id, recommendation_id, source_submission_id,
                  submitting_manager_id, submitting_manager_role, category,
                  shown_checksum, escalation_reason, status
                )
                VALUES (:eid, :rid, :sid, :mid, :mrole, :cat, :chk, :reason, 'OPEN')
                RETURNING *
                """
            ),
            {
                "eid": eid,
                "rid": recommendation_id,
                "sid": source_submission_id,
                "mid": principal.actor_id,
                "mrole": principal.role,
                "cat": rec["category"],
                "chk": shown_checksum,
                "reason": reason.strip(),
            },
        ).mappings().one()

        _notify(
            conn,
            recipient_role="category_director",
            recipient_actor_id=None,
            category=rec["category"],
            event_type="RECOMMENDATION_ESCALATED",
            target_type="team_escalation",
            target_id=str(eid),
            title=f"Team review requested: {rec['sku']}",
            detail=f"{principal.actor_id} escalated recommendation {str(recommendation_id)[:8]}: {reason.strip()}",
        )
        audit.append(
            conn,
            principal.actor_id,
            "TEAM_ESCALATION_CREATED",
            f"commercial_recommendation:{recommendation_id}",
            {"escalation_id": str(eid), "category": rec["category"], "reason": reason.strip()},
        )
        return _serialize_row(row)


def list_team_escalations(
    engine: Engine,
    *,
    principal: Principal,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    clauses: list[str] = []
    params: dict[str, Any] = {"limit": limit, "offset": offset}
    if principal.allowed_categories is not None:
        if not principal.allowed_categories:
            return {"items": [], "limit": limit, "offset": offset, "total": 0}
        clauses.append("e.category = ANY(:cats)")
        params["cats"] = sorted(principal.allowed_categories)
    if status:
        clauses.append("e.status = :status")
        params["status"] = status
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    # Predicates assembled strictly from internal literals; all values bound via params.
    with engine.connect() as conn:
        total = int(conn.execute(text(f"SELECT count(*) FROM collaboration.team_escalation e {where}"), params).scalar() or 0)  # nosec B608
        rows = conn.execute(
            text(
                f"""
                SELECT e.*, r.sku, r.selected_action, r.status AS recommendation_status,
                       r.content_checksum, r.escalation_required, r.assumption_sensitive,
                       r.financial_status, r.explanation
                FROM collaboration.team_escalation e
                JOIN commercial.recommendation r ON r.recommendation_id = e.recommendation_id
                {where}
                ORDER BY (e.status = 'OPEN') DESC, e.created_at DESC, e.escalation_id DESC
                LIMIT :limit OFFSET :offset
                """  # nosec B608
            ),
            params,
        ).mappings().all()
    return {"items": [_serialize_row(r) for r in rows], "limit": limit, "offset": offset, "total": total}


def get_team_escalation(engine: Engine, *, principal: Principal, escalation_id: UUID) -> dict[str, Any]:
    with engine.connect() as conn:
        row = conn.execute(
            text(
                """
                SELECT e.*, r.sku, r.selected_action, r.status AS recommendation_status,
                       r.content_checksum, r.escalation_required, r.assumption_sensitive,
                       r.financial_status, r.explanation, r.evidence_snapshot
                FROM collaboration.team_escalation e
                JOIN commercial.recommendation r ON r.recommendation_id = e.recommendation_id
                WHERE e.escalation_id = :eid
                """
            ),
            {"eid": escalation_id},
        ).mappings().first()
        if row is None:
            raise CollabNotFound("team escalation not found")
        if not category_in_scope(principal, row["category"]):
            raise CollabForbidden(f"category {row['category']!r} is outside your authorized scope")
        sub = None
        if row["source_submission_id"]:
            srow = conn.execute(
                text("SELECT submission_id, author_id, title, description, submission_type, status, submitted_at FROM collaboration.submission WHERE submission_id = :sid"),
                {"sid": row["source_submission_id"]},
            ).mappings().first()
            sub = _serialize_row(srow) if srow else None
    out = _serialize_row(row)
    out["source_submission"] = sub
    return out


def decide_team_escalation(
    engine: Engine,
    *,
    principal: Principal,
    escalation_id: UUID,
    outcome: str,
    reason: str,
    shown_checksum: str,
    acknowledge_unvalidated_assumptions: bool = False,
) -> dict[str, Any]:
    with engine.begin() as conn:
        esc = conn.execute(
            text("SELECT * FROM collaboration.team_escalation WHERE escalation_id = :eid FOR UPDATE"),
            {"eid": escalation_id},
        ).mappings().first()
        if esc is None:
            raise CollabNotFound("team escalation not found")
        if not category_in_scope(principal, esc["category"]):
            raise CollabForbidden(f"category {esc['category']!r} is outside your authorized scope")
        if esc["status"] != "OPEN":
            raise CollabConflict(f"team escalation is already {esc['status']}", ["ESCALATION_CLOSED"])
        rec_id = UUID(str(esc["recommendation_id"]))

        # Execute decision integrity, checksum, authority, escalation update, notification,
        # and audit trail atomically inside ONE PostgreSQL transaction.
        receipt = commercial_decision_store.decide_recommendation(
            engine,
            recommendation_id=rec_id,
            outcome=outcome,
            actor_id=principal.actor_id,
            actor_role=principal.role,
            authorize_category=lambda cat: None if category_in_scope(principal, cat) else (_ for _ in ()).throw(CollabForbidden(f"category {cat!r} out of scope")),
            reason=reason,
            shown_checksum=shown_checksum,
            acknowledge_unvalidated_assumptions=acknowledge_unvalidated_assumptions,
            conn=conn,
            allow_open_escalation=True,
        )

        conn.execute(
            text(
                """
                UPDATE collaboration.team_escalation
                SET status = :outcome,
                    resolved_by = :by,
                    resolved_role = :role,
                    resolution_reason = :reason,
                    resolved_at = now()
                WHERE escalation_id = :eid
                """
            ),
            {
                "eid": escalation_id,
                "outcome": outcome,
                "by": principal.actor_id,
                "role": principal.role,
                "reason": reason.strip(),
            },
        )
        _notify(
            conn,
            recipient_role=None,
            recipient_actor_id=esc["submitting_manager_id"],
            category=esc["category"],
            event_type=f"TEAM_ESCALATION_{outcome}",
            target_type="team_escalation",
            target_id=str(escalation_id),
            title=f"Director {outcome.lower()} escalated recommendation",
            detail=f"Recommendation {rec_id} · {principal.actor_id}: {reason.strip()}",
        )
        audit.append(
            conn,
            principal.actor_id,
            f"TEAM_ESCALATION_{outcome}",
            f"team_escalation:{escalation_id}",
            {"recommendation_id": str(rec_id), "reason": reason.strip()},
        )
    return {**receipt, "escalation_id": str(escalation_id), "escalation_status": outcome}


def _notification_scope_clause(
    principal: Principal,
    params: dict[str, Any],
    *,
    alias: str = "",
) -> str | None:
    """Build recipient + category WHERE clause for workflow notifications.

    Returns None when the principal has an explicitly empty category scope (fail closed).
    """
    prefix = f"{alias}." if alias else ""
    clauses = [
        f"({prefix}recipient_actor_id = :aid OR ({prefix}recipient_actor_id IS NULL AND {prefix}recipient_role = :role))"
    ]
    params["aid"] = principal.actor_id
    params["role"] = principal.role
    if principal.allowed_categories is not None:
        if not principal.allowed_categories:
            return None
        clauses.append(f"({prefix}category IS NULL OR {prefix}category = ANY(:cats))")
        params["cats"] = sorted(principal.allowed_categories)
    return " AND ".join(clauses)


def list_workflow_notifications(
    engine: Engine,
    *,
    principal: Principal,
    limit: int = 50,
) -> dict[str, Any]:
    """Return ONLY notifications targeted at this actor or role within allowed categories.

    Read state semantics:
    - Direct-recipient rows (`recipient_actor_id IS NOT NULL`) use `notification.read_at`.
    - Role-broadcast rows (`recipient_actor_id IS NULL`) use ONLY this principal's row in
      `collaboration.notification_receipt` (missing receipt = unread; legacy shared
      `notification.read_at` is intentionally ignored).
    """
    params: dict[str, Any] = {"limit": limit}
    where = _notification_scope_clause(principal, params, alias="n")
    if where is None:
        return {"items": [], "limit": limit, "unread_count": 0, "total": 0}
    eff_read = "CASE WHEN n.recipient_actor_id IS NOT NULL THEN n.read_at ELSE r.read_at END"
    # Static SQL CASE/scope literals only; :aid, :role, :cats, :limit bound via params.
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                f"""
                SELECT
                    n.notification_id,
                    n.recipient_role,
                    n.recipient_actor_id,
                    n.category,
                    n.event_type,
                    n.target_type,
                    n.target_id,
                    n.title,
                    n.detail,
                    n.created_at,
                    {eff_read} AS read_at
                FROM collaboration.notification n
                LEFT JOIN collaboration.notification_receipt r
                  ON r.notification_id = n.notification_id
                 AND r.recipient_actor_id = :aid
                WHERE {where}
                ORDER BY n.created_at DESC, n.notification_id DESC
                LIMIT :limit
                """  # nosec B608
            ),
            params,
        ).mappings().all()
        counts = conn.execute(
            text(
                f"""
                SELECT
                    count(*) AS total,
                    count(*) FILTER (WHERE ({eff_read}) IS NULL) AS unread_count
                FROM collaboration.notification n
                LEFT JOIN collaboration.notification_receipt r
                  ON r.notification_id = n.notification_id
                 AND r.recipient_actor_id = :aid
                WHERE {where}
                """  # nosec B608
            ),
            params,
        ).mappings().one()
    return {
        "items": [_serialize_row(r) for r in rows],
        "limit": limit,
        "unread_count": int(counts["unread_count"] or 0),
        "total": int(counts["total"] or 0),
    }


def mark_workflow_notification_read(
    engine: Engine,
    *,
    principal: Principal,
    notification_id: UUID,
) -> dict[str, Any]:
    """Atomically and idempotently record read state for the authenticated principal.

    - Direct-recipient rows update `collaboration.notification.read_at` via COALESCE.
    - Role-broadcast rows upsert an independent per-actor row in
      `collaboration.notification_receipt` (never mutating shared `notification.read_at`
      or any other actor's receipt).

    Raises CollabNotFound (HTTP 404, anti-IDOR) when the notification does not exist
    or is outside the principal's recipient/role/category scope.
    """
    actor_id = (principal.actor_id or "").strip()
    if not actor_id:
        raise CollabForbidden("authenticated actor identity is required")

    params: dict[str, Any] = {"nid": notification_id}
    where = _notification_scope_clause(principal, params, alias="n")
    if where is None:
        raise CollabNotFound("notification not found")

    with engine.begin() as conn:
        # Static scope literals only; :nid, :aid, :role, :cats bound via params.
        target = conn.execute(
            text(
                f"""
                SELECT n.*
                FROM collaboration.notification n
                WHERE n.notification_id = :nid AND {where}
                """  # nosec B608
            ),
            params,
        ).mappings().first()
        if target is None:
            raise CollabNotFound("notification not found")

        if target["recipient_actor_id"] is not None:
            updated = conn.execute(
                text(
                    """
                    UPDATE collaboration.notification
                    SET read_at = COALESCE(read_at, now())
                    WHERE notification_id = :nid
                      AND recipient_actor_id = :aid
                    RETURNING *
                    """
                ),
                {"nid": notification_id, "aid": actor_id},
            ).mappings().first()
            if updated is None:
                raise CollabNotFound("notification not found")
            return _serialize_row(updated)

        # Role-broadcast notification: record an independent per-recipient receipt.
        conn.execute(
            text(
                """
                INSERT INTO collaboration.notification_receipt
                    (notification_id, recipient_actor_id, read_at)
                VALUES (:nid, :aid, now())
                ON CONFLICT (notification_id, recipient_actor_id) DO NOTHING
                """
            ),
            {"nid": notification_id, "aid": actor_id},
        )
        receipt = conn.execute(
            text(
                """
                SELECT read_at FROM collaboration.notification_receipt
                WHERE notification_id = :nid AND recipient_actor_id = :aid
                """
            ),
            {"nid": notification_id, "aid": actor_id},
        ).mappings().one()
        out = _serialize_row(target)
        out["read_at"] = receipt["read_at"].isoformat() if hasattr(receipt["read_at"], "isoformat") else receipt["read_at"]
        return out
