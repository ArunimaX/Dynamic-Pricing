"""PostgreSQL persistence, transactional approvals & queries for Phase 2E Commercial Agent."""
from datetime import UTC, datetime
import json
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text

from contracts.commercial_decisions import CommercialRecommendation
from contracts.events import (
    CommercialEscalationRequiredPayload,
    CommercialRecommendationCreatedPayload,
    CommercialRecommendationDecidedPayload,
    EventEnvelope,
)
from infra import audit
from infra.events.store import publish_event


class CommercialRecNotFound(LookupError):
    pass


class CommercialRecConflict(ValueError):
    pass


class CommercialRiskAckRequired(ValueError):
    pass


class CommercialAuthorityError(PermissionError):
    pass


def persist_agent_run(
    conn: Connection,
    *,
    run_id: UUID,
    agent_version: str,
    world_version: str,
    scenario_id: str,
    origin_date: object,
    status: str,
    recommendation_count: int,
    policy_version: str,
) -> None:
    conn.execute(text("""
        INSERT INTO commercial.agent_run (
            run_id, agent_version, world_version, scenario_id, origin_date,
            status, recommendation_count, policy_version
        ) VALUES (
            :rid, :av, :wv, :sc, :od, :st, :rc, :pv
        ) ON CONFLICT (run_id) DO NOTHING
    """), {
        "rid": run_id, "av": agent_version, "wv": world_version, "sc": scenario_id,
        "od": origin_date, "st": status, "rc": recommendation_count, "pv": policy_version,
    })


def supersede_pending_recommendations(
    conn: Connection,
    *,
    world_version: str,
    scenario_id: str,
    sku: str,
    location_scope: str,
    exclude_recommendation_id: UUID,
) -> int:
    """Mark older PENDING commercial recommendations for the same scope as SUPERSEDED (F11)."""
    res = conn.execute(text("""
        UPDATE commercial.recommendation
        SET status = 'SUPERSEDED'
        WHERE world_version = :wv AND scenario_id = :sc
          AND sku = :sku AND location_scope = :loc
          AND status = 'PENDING'
          AND recommendation_id <> :excl
    """), {
        "wv": world_version, "sc": scenario_id, "sku": sku,
        "loc": location_scope, "excl": exclude_recommendation_id,
    })
    return int(res.rowcount or 0)


def persist_recommendation(
    conn: Connection,
    rec: CommercialRecommendation,
    *,
    idempotency_key: str,
    publish_outbox: bool = True,
) -> tuple[str, UUID]:
    """Persist commercial recommendation idempotently with semantic conflict validation."""
    existing = conn.execute(text("""
        SELECT recommendation_id, world_version, scenario_id, sku, category,
               selected_action, stock_feasible, financial_status, escalation_required,
               content_checksum, evidence_fingerprint
        FROM commercial.recommendation WHERE idempotency_key = :k
    """), {"k": idempotency_key}).mappings().first()
    if existing is not None:
        if (
            existing["world_version"] != rec.world_version
            or existing["scenario_id"] != rec.scenario_id
            or existing["sku"] != rec.sku
            or existing["category"] != rec.category
            or existing["selected_action"] != rec.selected_action.value
            or bool(existing["stock_feasible"]) != rec.stock_feasible
            or existing["financial_status"] != rec.financial_status.value
            or bool(existing["escalation_required"]) != rec.escalation_required
            or existing["content_checksum"] != rec.content_checksum
            or existing["evidence_fingerprint"] != rec.evidence_fingerprint
        ):
            raise CommercialRecConflict(
                f"idempotency_key {idempotency_key!r} already exists with conflicting commercial recommendation"
            )
        return "EXACT_REPLAY", UUID(str(existing["recommendation_id"]))

    conn.execute(text("""
        INSERT INTO commercial.recommendation (
            recommendation_id, run_id, agent_id, agent_version, world_version,
            scenario_id, sku, category, location_scope, origin_date,
            selected_action, alternatives, revenue_impact_vs_hold,
            gross_margin_impact_vs_hold, net_contribution_low, net_contribution_high,
            stock_feasible, financial_status, risk_classification,
            assumption_sensitive, escalation_required, status, execution_status,
            explanation, explanation_source, competitive_ref_id, inventory_ref_id,
            policy_version, calculation_version, evidence_fingerprint,
            content_checksum, requires_human_approval, estimation_flag,
            reason_codes, assumptions, idempotency_key, expires_at
        ) VALUES (
            :rid, :run_id, :aid, :aver, :wv, :sc, :sku, :cat, :loc, :od,
            :act, CAST(:alts AS jsonb), :rev, :gm, :nlo, :nhi,
            :feas, :fstat, :rcls, :asens, :esc, :st, 'DISABLED_NO_COMMERCIAL_ACTION_EXECUTED',
            :exp_txt, :exp_src, :cref, :iref, :pver, :cver, :efp, :chk,
            :rha, 'ESTIMATE', :codes, :assump, :ikey, :exp_at
        )
    """), {
        "rid": rec.recommendation_id, "run_id": rec.run_id, "aid": rec.agent_id,
        "aver": rec.agent_version, "wv": rec.world_version, "sc": rec.scenario_id,
        "sku": rec.sku, "cat": rec.category, "loc": rec.location_scope, "od": rec.origin_date,
        "act": rec.selected_action.value,
        "alts": json.dumps([a.model_dump(mode="json") for a in rec.alternatives], sort_keys=True),
        "rev": rec.revenue_impact_vs_hold, "gm": rec.gross_margin_impact_vs_hold,
        "nlo": rec.net_contribution_low, "nhi": rec.net_contribution_high,
        "feas": rec.stock_feasible, "fstat": rec.financial_status.value,
        "rcls": rec.risk_classification.value, "asens": rec.assumption_sensitive,
        "esc": rec.escalation_required, "st": rec.status.value,
        "exp_txt": rec.explanation, "exp_src": rec.explanation_source,
        "cref": rec.competitive_ref_id, "iref": rec.inventory_ref_id,
        "pver": rec.policy_version, "cver": rec.calculation_version,
        "efp": rec.evidence_fingerprint, "chk": rec.content_checksum,
        "rha": rec.requires_human_approval, "codes": list(rec.reason_codes),
        "assump": list(rec.assumptions), "ikey": idempotency_key, "exp_at": rec.expires_at,
    })

    audit.append(
        conn, actor=f"agent:{rec.agent_id}",
        action="COMMERCIAL_RECOMMENDATION_CREATED",
        subject=f"commercial_recommendation:{rec.recommendation_id}",
        payload={"sku": rec.sku, "selected_action": rec.selected_action.value, "escalation_required": rec.escalation_required},
    )

    if publish_outbox:
        now = datetime.now(UTC)
        publish_event(conn, EventEnvelope(
            event_id=uuid4(),
            event_type="commercial.recommendation.created.v1",
            producer=rec.agent_id,
            aggregate_type="commercial_recommendation",
            aggregate_id=str(rec.recommendation_id),
            aggregate_version=1,
            occurred_at=now,
            available_at=now,
            correlation_id=rec.run_id,
            idempotency_key=f"comm.rec.created:{idempotency_key}",
            world_version=rec.world_version,
            scenario_id=rec.scenario_id,
            scope_key=f"{rec.sku}:{rec.location_scope}",
            evidence_fingerprint=rec.evidence_fingerprint,
            payload=CommercialRecommendationCreatedPayload(
                recommendation_id=rec.recommendation_id, run_id=rec.run_id,
                sku=rec.sku, category=rec.category, selected_action=rec.selected_action.value,
                stock_feasible=rec.stock_feasible, financial_status=rec.financial_status.value,
                escalation_required=rec.escalation_required,
                evidence_fingerprint=rec.evidence_fingerprint,
                content_checksum=rec.content_checksum,
            ),
        ))
        if rec.escalation_required:
            publish_event(conn, EventEnvelope(
                event_id=uuid4(),
                event_type="commercial.escalation_required.v1",
                producer=rec.agent_id,
                aggregate_type="commercial_escalation",
                aggregate_id=str(rec.recommendation_id),
                aggregate_version=1,
                occurred_at=now,
                available_at=now,
                correlation_id=rec.run_id,
                idempotency_key=f"comm.esc:{idempotency_key}",
                world_version=rec.world_version,
                scenario_id=rec.scenario_id,
                scope_key=f"{rec.sku}:{rec.location_scope}",
                evidence_fingerprint=rec.evidence_fingerprint,
                payload=CommercialEscalationRequiredPayload(
                    recommendation_id=rec.recommendation_id, sku=rec.sku,
                    category=rec.category, reason_codes=rec.reason_codes,
                ),
            ))
    return "CREATED", rec.recommendation_id


def decide_recommendation(
    engine: Engine,
    *,
    recommendation_id: UUID,
    outcome: str,
    actor_id: str,
    actor_role: str,
    reason: str,
    shown_checksum: str,
    acknowledge_unvalidated_assumptions: bool = False,
) -> dict[str, Any]:
    if outcome not in ("APPROVED", "REJECTED"):
        raise ValueError(f"invalid outcome: {outcome}")
    now = datetime.now(UTC)
    with engine.begin() as conn:
        row = conn.execute(text(
            "SELECT * FROM commercial.recommendation WHERE recommendation_id = :id FOR UPDATE"
        ), {"id": recommendation_id}).mappings().first()
        if row is None:
            raise CommercialRecNotFound(f"commercial recommendation {recommendation_id} not found")
        if row["status"] != "PENDING":
            raise CommercialRecConflict(f"recommendation already in terminal state {row['status']}")
        if row["expires_at"] < now:
            raise CommercialRecConflict("recommendation has expired")
        if shown_checksum != row["content_checksum"]:
            raise CommercialRecConflict("shown_checksum does not match current recommendation checksum")
        # Phase 2E-F (F05): enforce director-only authority on escalated approvals server-side
        if outcome == "APPROVED" and row["escalation_required"] and actor_role != "category_director":
            raise CommercialAuthorityError(
                f"escalated recommendation requires category_director role (got {actor_role!r})"
            )
        if (
            outcome == "APPROVED"
            and (row["assumption_sensitive"] or row["financial_status"] == "INSUFFICIENT_FINANCIAL_EVIDENCE")
            and not acknowledge_unvalidated_assumptions
        ):
            raise CommercialRiskAckRequired(
                "approving assumption-sensitive or financially incomplete recommendation requires risk acknowledgement"
            )

        approval_id = uuid4()
        conn.execute(text("""
            INSERT INTO commercial.approval (
                approval_id, recommendation_id, actor_id, actor_role, outcome,
                reason, shown_checksum, risk_acknowledged, execution_status, decided_at
            ) VALUES (
                :aid, :rid, :actor, :role, :out, :reason, :chk, :ack,
                'DISABLED_NO_COMMERCIAL_ACTION_EXECUTED', :now
            )
        """), {
            "aid": approval_id, "rid": recommendation_id, "actor": actor_id,
            "role": actor_role, "out": outcome, "reason": reason,
            "chk": shown_checksum, "ack": acknowledge_unvalidated_assumptions, "now": now,
        })
        conn.execute(text(
            "UPDATE commercial.recommendation SET status = :st WHERE recommendation_id = :id"
        ), {"st": outcome, "id": recommendation_id})

        audit.append(
            conn, actor=actor_id,
            action=f"COMMERCIAL_RECOMMENDATION_{outcome}",
            subject=f"commercial_recommendation:{recommendation_id}",
            payload={"approval_id": str(approval_id), "reason": reason, "execution_status": "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED"},
        )
        publish_event(conn, EventEnvelope(
            event_id=uuid4(),
            event_type="commercial.recommendation.decided.v1",
            producer="commercial-approval-api",
            aggregate_type="commercial_recommendation",
            aggregate_id=str(recommendation_id),
            aggregate_version=2,
            occurred_at=now,
            available_at=now,
            correlation_id=UUID(str(row["run_id"])),
            idempotency_key=f"comm.rec.decided:{recommendation_id}:{outcome}",
            world_version=row["world_version"],
            scenario_id=row["scenario_id"],
            scope_key=f"{row['sku']}:{row['location_scope']}",
            evidence_fingerprint=row["evidence_fingerprint"],
            payload=CommercialRecommendationDecidedPayload(
                recommendation_id=recommendation_id, approval_id=approval_id,
                outcome=outcome, actor_id=actor_id,  # type: ignore[arg-type]
                execution_status="DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
            ),
        ))
    return {
        "approval_id": str(approval_id),
        "recommendation_id": str(recommendation_id),
        "outcome": outcome,
        "execution_status": "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
    }


def list_recommendations(
    engine: Engine, *, status: str | None = None, sku: str | None = None, category: str | None = None,
    limit: int = 100, offset: int = 0
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: dict[str, Any] = {"lim": limit, "off": offset}
    if status:
        clauses.append("status = :st"); params["st"] = status
    if sku:
        clauses.append("sku = :sku"); params["sku"] = sku
    if category:
        clauses.append("category = :cat"); params["cat"] = category
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with engine.connect() as conn:
        rows = conn.execute(text(f"""
            SELECT * FROM commercial.recommendation {where}
            ORDER BY origin_date DESC, created_at DESC, recommendation_id
            LIMIT :lim OFFSET :off
        """), params).mappings().all()
    return [dict(r) for r in rows]


def get_recommendation(engine: Engine, recommendation_id: UUID) -> dict[str, Any] | None:
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT * FROM commercial.recommendation WHERE recommendation_id = :id"
        ), {"id": recommendation_id}).mappings().first()
    return dict(row) if row else None


def list_agent_runs(engine: Engine, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT * FROM commercial.agent_run
            ORDER BY origin_date DESC, created_at DESC, run_id
            LIMIT :lim OFFSET :off
        """), {"lim": limit, "off": offset}).mappings().all()
    return [dict(r) for r in rows]


def list_escalations(engine: Engine, *, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT * FROM commercial.recommendation
            WHERE escalation_required = true
            ORDER BY origin_date DESC, created_at DESC, recommendation_id
            LIMIT :lim OFFSET :off
        """), {"lim": limit, "off": offset}).mappings().all()
    return [dict(r) for r in rows]


def summary(engine: Engine) -> dict[str, Any]:
    with engine.connect() as conn:
        by_status = {r[0]: int(r[1]) for r in conn.execute(text("SELECT status, COUNT(*) FROM commercial.recommendation GROUP BY status")).all()}
        by_action = {r[0]: int(r[1]) for r in conn.execute(text("SELECT selected_action, COUNT(*) FROM commercial.recommendation GROUP BY selected_action")).all()}
        escalations = int(conn.execute(text("SELECT COUNT(*) FROM commercial.recommendation WHERE escalation_required = true AND status = 'PENDING'")).scalar_one())
    return {
        "by_status": by_status,
        "by_action": by_action,
        "pending_escalations": escalations,
        "execution_status": "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
        "data_classification": "ESTIMATE",
    }
