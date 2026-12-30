"""PostgreSQL persistence, transactional approvals & queries for Phase 3 Commodity Agent."""
from datetime import UTC, datetime
import json
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text

from contracts.commodity_recommendations import CommodityRecommendation
from contracts.events import (
    CommodityMarginRiskPayload,
    CommodityRecommendationCreatedPayload,
    CommodityRecommendationDecidedPayload,
    EventEnvelope,
)
from infra import audit
from infra.events.store import publish_event


class CommodityRecNotFound(LookupError):
    pass


class CommodityRecConflict(ValueError):
    pass


class CommodityRiskAckRequired(ValueError):
    pass


class CommodityAuthorityError(PermissionError):
    pass


def persist_agent_run(
    conn: Connection,
    *,
    run_id: UUID,
    agent_version: str,
    world_version: str,
    scenario_id: str,
    business_date: object,
    status: str,
    recommendation_count: int,
    policy_version: str,
) -> None:
    conn.execute(text("""
        INSERT INTO commodity.agent_run (
            run_id, agent_version, world_version, scenario_id, business_date,
            status, recommendation_count, policy_version
        ) VALUES (
            :rid, :av, :wv, :sc, :bd, :st, :rc, :pv
        ) ON CONFLICT (run_id) DO NOTHING
    """), {
        "rid": run_id, "av": agent_version, "wv": world_version, "sc": scenario_id,
        "bd": business_date, "st": status, "rc": recommendation_count, "pv": policy_version,
    })


def persist_recommendation(
    conn: Connection,
    rec: CommodityRecommendation,
    *,
    idempotency_key: str,
    publish_outbox: bool = True,
) -> tuple[str, UUID]:
    existing = conn.execute(text("""
        SELECT recommendation_id, content_checksum, evidence_fingerprint, recommended_action
        FROM commodity.recommendation WHERE idempotency_key = :k
    """), {"k": idempotency_key}).mappings().first()
    if existing is not None:
        if (
            existing["content_checksum"] != rec.content_checksum
            or existing["evidence_fingerprint"] != rec.evidence_fingerprint
            or existing["recommended_action"] != rec.recommended_action.value
        ):
            raise CommodityRecConflict(
                f"idempotency_key {idempotency_key!r} already exists with conflicting commodity recommendation"
            )
        return "EXACT_REPLAY", UUID(str(existing["recommendation_id"]))

    conn.execute(text("""
        INSERT INTO commodity.recommendation (
            recommendation_id, agent_run_id, agent_id, agent_version,
            commodity_id, sku, world_version, scenario_id, business_date,
            knowledge_cutoff, source_quote_ids, fx_quote_id,
            exposure_version, contract_version, policy_version, calculation_version,
            forecast_reference, current_unit_cost, estimated_future_unit_cost,
            potential_unit_saving, estimated_volume, estimated_total_saving,
            effective_date, estimated_margin_impact, uncertainty,
            recommended_action, alternative_actions, risk_classification, status,
            execution_status, explanation, explanation_source, evidence_quality,
            reason_codes, assumptions, assumption_sensitive, escalation_required,
            requires_human_approval, estimation_flag, evidence_fingerprint,
            content_checksum, idempotency_key, expires_at
        ) VALUES (
            :rid, :run_id, :aid, :aver, :cid, :sku, :wv, :sc, :bd, :kc,
            :qids, :fxid, :ever, :cver, :pver, :calcver, :fref,
            :cur_c, :fut_c, :u_sav, :vol, :t_sav, :eff_d, :m_imp, :unc,
            :act, CAST(:alts AS jsonb), :rcls, :st,
            'DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED', :exp_txt, :exp_src, :eq,
            :codes, :assump, :asens, :esc, :rha, 'ESTIMATE', :efp, :chk, :ikey, :exp_at
        )
    """), {
        "rid": rec.recommendation_id, "run_id": rec.agent_run_id,
        "aid": rec.agent_id, "aver": rec.agent_version,
        "cid": rec.commodity_id, "sku": rec.sku,
        "wv": rec.world_version, "sc": rec.scenario_id,
        "bd": rec.business_date, "kc": rec.knowledge_cutoff,
        "qids": list(rec.source_quote_ids), "fxid": rec.fx_quote_id,
        "ever": rec.exposure_version, "cver": rec.contract_version,
        "pver": rec.policy_version, "calcver": rec.calculation_version,
        "fref": rec.forecast_reference,
        "cur_c": rec.current_unit_cost, "fut_c": rec.estimated_future_unit_cost,
        "u_sav": rec.potential_unit_saving, "vol": rec.estimated_volume,
        "t_sav": rec.estimated_total_saving, "eff_d": rec.effective_date,
        "m_imp": rec.estimated_margin_impact, "unc": rec.uncertainty,
        "act": rec.recommended_action.value,
        "alts": json.dumps([a.model_dump(mode="json") for a in rec.alternative_actions], sort_keys=True),
        "rcls": rec.risk_classification.value, "st": rec.status.value,
        "exp_txt": rec.explanation, "exp_src": rec.explanation_source,
        "eq": rec.evidence_quality, "codes": list(rec.reason_codes),
        "assump": list(rec.assumptions), "asens": rec.assumption_sensitive,
        "esc": rec.escalation_required, "rha": rec.requires_human_approval,
        "efp": rec.evidence_fingerprint, "chk": rec.content_checksum,
        "ikey": idempotency_key, "exp_at": rec.expires_at,
    })

    audit.append(
        conn, actor=f"agent:{rec.agent_id}",
        action="COMMODITY_RECOMMENDATION_CREATED",
        subject=f"commodity_recommendation:{rec.recommendation_id}",
        payload={"sku": rec.sku, "commodity_id": rec.commodity_id, "action": rec.recommended_action.value},
    )

    if publish_outbox:
        now = datetime.now(UTC)
        occ = datetime(rec.business_date.year, rec.business_date.month, rec.business_date.day, tzinfo=UTC)
        publish_event(conn, EventEnvelope(
            event_id=uuid4(),
            event_type="commodity.recommendation.created.v1",
            producer=rec.agent_id,
            aggregate_type="commodity_recommendation",
            aggregate_id=str(rec.recommendation_id),
            aggregate_version=1,
            occurred_at=occ,
            available_at=now,
            correlation_id=rec.agent_run_id,
            idempotency_key=f"comm.intel.created:{idempotency_key}",
            world_version=rec.world_version,
            scenario_id=rec.scenario_id,
            scope_key=f"{rec.sku}:{rec.commodity_id}",
            evidence_fingerprint=rec.evidence_fingerprint,
            payload=CommodityRecommendationCreatedPayload(
                recommendation_id=rec.recommendation_id,
                agent_run_id=rec.agent_run_id,
                commodity_id=rec.commodity_id,
                sku=rec.sku,
                recommended_action=rec.recommended_action.value,
                escalation_required=rec.escalation_required,
                evidence_fingerprint=rec.evidence_fingerprint,
                content_checksum=rec.content_checksum,
            ),
        ))
        if rec.recommended_action.value in ("COST_INCREASE_RISK", "MARGIN_COMPRESSION_RISK"):
            publish_event(conn, EventEnvelope(
                event_id=uuid4(),
                event_type="commodity.margin_risk.detected.v1",
                producer=rec.agent_id,
                aggregate_type="commodity_margin_risk",
                aggregate_id=str(rec.recommendation_id),
                aggregate_version=1,
                occurred_at=occ,
                available_at=now,
                correlation_id=rec.agent_run_id,
                idempotency_key=f"comm.intel.risk:{idempotency_key}",
                world_version=rec.world_version,
                scenario_id=rec.scenario_id,
                scope_key=f"{rec.sku}:{rec.commodity_id}",
                evidence_fingerprint=rec.evidence_fingerprint,
                payload=CommodityMarginRiskPayload(
                    recommendation_id=rec.recommendation_id,
                    commodity_id=rec.commodity_id,
                    sku=rec.sku,
                    risk_classification=rec.risk_classification.value,
                    reason_codes=rec.reason_codes,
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
    authorize_category: Callable[[str | None], None] | None = None,
    reason: str,
    shown_checksum: str,
    acknowledge_unvalidated_assumptions: bool = False,
) -> dict[str, Any]:
    if outcome not in ("APPROVED", "REJECTED"):
        raise ValueError(f"invalid outcome: {outcome}")
    now = datetime.now(UTC)
    with engine.begin() as conn:
        row = conn.execute(text(
            "SELECT * FROM commodity.recommendation WHERE recommendation_id = :id FOR UPDATE"
        ), {"id": recommendation_id}).mappings().first()
        if row is None:
            raise CommodityRecNotFound(f"commodity recommendation {recommendation_id} not found")
        if authorize_category is not None:
            # Bind category authority to the locked recommendation and product.
            category = conn.execute(text("""
                SELECT category FROM core.product
                WHERE sku = :sku AND world_version = :wv
            """), {"sku": row["sku"], "wv": row["world_version"]}).scalar_one_or_none()
            authorize_category(category)
        if row["status"] != "PENDING":
            raise CommodityRecConflict(f"recommendation already in terminal state {row['status']}")
        if row["expires_at"] <= now:
            conn.execute(text(
                "UPDATE commodity.recommendation SET status = 'EXPIRED' WHERE recommendation_id = :id"
            ), {"id": recommendation_id})
            raise CommodityRecConflict("recommendation has expired")
        if shown_checksum != row["content_checksum"]:
            raise CommodityRecConflict("shown_checksum does not match current recommendation checksum")
        if row["escalation_required"] and actor_role != "category_director":
            raise CommodityAuthorityError(
                f"escalated commodity recommendation requires category_director role (got {actor_role!r})"
            )
        if (
            outcome == "APPROVED"
            and (row["assumption_sensitive"] or row["evidence_quality"] == "INSUFFICIENT")
            and not acknowledge_unvalidated_assumptions
        ):
            raise CommodityRiskAckRequired(
                "approving assumption-sensitive or insufficient-evidence recommendation requires risk acknowledgement"
            )

        approval_id = uuid4()
        conn.execute(text("""
            INSERT INTO commodity.approval (
                approval_id, recommendation_id, actor_id, actor_role, outcome,
                reason, shown_checksum, risk_acknowledged, execution_status, decided_at
            ) VALUES (
                :aid, :rid, :actor, :role, :out, :reason, :chk, :ack,
                'DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED', :now
            )
        """), {
            "aid": approval_id, "rid": recommendation_id, "actor": actor_id,
            "role": actor_role, "out": outcome, "reason": reason,
            "chk": shown_checksum, "ack": acknowledge_unvalidated_assumptions, "now": now,
        })
        conn.execute(text(
            "UPDATE commodity.recommendation SET status = :st WHERE recommendation_id = :id"
        ), {"st": outcome, "id": recommendation_id})

        audit.append(
            conn, actor=actor_id,
            action=f"COMMODITY_RECOMMENDATION_{outcome}",
            subject=f"commodity_recommendation:{recommendation_id}",
            payload={"approval_id": str(approval_id), "reason": reason, "execution_status": "DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED"},
        )
        occ = datetime(row["business_date"].year, row["business_date"].month, row["business_date"].day, tzinfo=UTC)
        publish_event(conn, EventEnvelope(
            event_id=uuid4(),
            event_type="commodity.recommendation.decided.v1",
            producer="commodity-approval-api",
            aggregate_type="commodity_recommendation",
            aggregate_id=str(recommendation_id),
            aggregate_version=2,
            occurred_at=occ,
            available_at=now,
            correlation_id=UUID(str(row["agent_run_id"])),
            idempotency_key=f"comm.intel.decided:{recommendation_id}:{outcome}",
            world_version=row["world_version"],
            scenario_id=row["scenario_id"],
            scope_key=f"{row['sku']}:{row['commodity_id']}",
            evidence_fingerprint=row["evidence_fingerprint"],
            payload=CommodityRecommendationDecidedPayload(
                recommendation_id=recommendation_id, approval_id=approval_id,
                outcome=outcome, actor_id=actor_id,  # type: ignore[arg-type]
                execution_status="DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED",
            ),
        ))
    return {
        "approval_id": str(approval_id),
        "recommendation_id": str(recommendation_id),
        "outcome": outcome,
        "execution_status": "DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED",
    }


def summary(
    engine: Engine,
    *,
    allowed_categories: frozenset[str] | set[str] | None = None,
) -> dict[str, Any]:
    from infra.scoping import append_sql_commodity_category_clause, append_sql_sku_category_clause

    cr_clauses: list[str] = []
    cr_params: dict[str, Any] = {}
    ci_clauses: list[str] = []
    ci_params: dict[str, Any] = {}
    mq_clauses = ["mq.status = 'QUARANTINED'"]
    mq_params: dict[str, Any] = {}

    in_scope = append_sql_sku_category_clause(
        allowed_categories, cr_clauses, cr_params, sku_expr="cr.sku"
    )
    append_sql_commodity_category_clause(
        allowed_categories, ci_clauses, ci_params, commodity_expr="ci.commodity_id"
    )
    append_sql_commodity_category_clause(
        allowed_categories, mq_clauses, mq_params, commodity_expr="mq.commodity_id"
    )
    if not in_scope:
        out: dict[str, Any] = {
            "by_status": {},
            "by_action": {},
            "pending_escalations": 0,
            "instrument_count": 0,
            "quarantined_quotes": 0,
            "execution_status": "DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED",
            "data_classification": "ESTIMATE",
        }
        if allowed_categories is not None:
            out["scoped"] = True
        return out

    cr_where = f"WHERE {' AND '.join(cr_clauses)}" if cr_clauses else ""
    cr_and = f"AND {' AND '.join(cr_clauses)}" if cr_clauses else ""
    ci_where = f"WHERE {' AND '.join(ci_clauses)}" if ci_clauses else ""
    mq_where = f"WHERE {' AND '.join(mq_clauses)}"
    with engine.connect() as conn:
        # Predicates assembled strictly from validated internal clauses; all values bound via params.
        by_status = {
            r[0]: int(r[1])
            for r in conn.execute(
                text(f"SELECT cr.status, COUNT(*) FROM commodity.recommendation cr {cr_where} GROUP BY cr.status"),  # nosec B608
                cr_params,
            ).all()
        }
        by_action = {
            r[0]: int(r[1])
            for r in conn.execute(
                text(f"SELECT cr.recommended_action, COUNT(*) FROM commodity.recommendation cr {cr_where} GROUP BY cr.recommended_action"),  # nosec B608
                cr_params,
            ).all()
        }
        esc = int(
            conn.execute(
                text(f"SELECT COUNT(*) FROM commodity.recommendation cr WHERE cr.escalation_required = true AND cr.status = 'PENDING' {cr_and}"),  # nosec B608
                cr_params,
            ).scalar_one()
        )
        inst_cnt = int(
            conn.execute(
                text(f"SELECT COUNT(*) FROM commodity.instrument ci {ci_where}"),  # nosec B608
                ci_params,
            ).scalar_one()
        )
        q_cnt = int(
            conn.execute(
                text(f"SELECT COUNT(*) FROM commodity.market_quote mq {mq_where}"),  # nosec B608
                mq_params,
            ).scalar_one()
        )
    out = {
        "by_status": by_status,
        "by_action": by_action,
        "pending_escalations": esc,
        "instrument_count": inst_cnt,
        "quarantined_quotes": q_cnt,
        "execution_status": "DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED",
        "data_classification": "ESTIMATE",
    }
    if allowed_categories is not None:
        out["scoped"] = True
    return out


def list_recommendations(
    engine: Engine,
    *,
    status: str | None = None,
    sku: str | None = None,
    commodity_id: str | None = None,
    evidence_quality: str | None = None,
    allowed_categories: frozenset[str] | set[str] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    from infra.scoping import append_sql_sku_category_clause

    clauses: list[str] = []
    params: dict[str, Any] = {"lim": limit, "off": offset}
    if not append_sql_sku_category_clause(
        allowed_categories, clauses, params, sku_expr="commodity.recommendation.sku"
    ):
        return []
    if status:
        clauses.append("status = :st"); params["st"] = status
    if sku:
        clauses.append("sku = :sku"); params["sku"] = sku
    if commodity_id:
        clauses.append("commodity_id = :cid"); params["cid"] = commodity_id
    if evidence_quality:
        clauses.append("evidence_quality = :eq"); params["eq"] = evidence_quality
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    # Predicates assembled strictly from validated internal clauses; all values bound via params.
    with engine.connect() as conn:
        rows = conn.execute(text(f"""
            SELECT * FROM commodity.recommendation {where}
            ORDER BY business_date DESC, created_at DESC, recommendation_id
            LIMIT :lim OFFSET :off
        """), params).mappings().all()  # nosec B608
    return [dict(r) for r in rows]


def get_recommendation(engine: Engine, recommendation_id: UUID) -> dict[str, Any] | None:
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT * FROM commodity.recommendation WHERE recommendation_id = :id"
        ), {"id": recommendation_id}).mappings().first()
    return dict(row) if row else None


def list_agent_runs(engine: Engine, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT * FROM commodity.agent_run
            ORDER BY business_date DESC, created_at DESC, run_id
            LIMIT :lim OFFSET :off
        """), {"lim": limit, "off": offset}).mappings().all()
    return [dict(r) for r in rows]


def list_escalations(
    engine: Engine,
    *,
    allowed_categories: frozenset[str] | set[str] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    from infra.scoping import append_sql_sku_category_clause

    clauses = ["escalation_required = true"]
    params: dict[str, Any] = {"lim": limit, "off": offset}
    if not append_sql_sku_category_clause(
        allowed_categories, clauses, params, sku_expr="commodity.recommendation.sku"
    ):
        return []
    where = f"WHERE {' AND '.join(clauses)}"
    # Predicates assembled strictly from validated internal clauses; all values bound via params.
    with engine.connect() as conn:
        rows = conn.execute(text(f"""
            SELECT * FROM commodity.recommendation
            {where}
            ORDER BY business_date DESC, created_at DESC, recommendation_id
            LIMIT :lim OFFSET :off
        """), params).mappings().all()  # nosec B608
    return [dict(r) for r in rows]
