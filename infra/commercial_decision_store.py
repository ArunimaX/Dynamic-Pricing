"""PostgreSQL persistence, transactional approvals & queries for Phase 2E Commercial Agent."""
from datetime import UTC, datetime
import json
from collections.abc import Callable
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
from engines.commercial_decision import compute_comm_fp
from infra import audit
from infra.events.store import publish_event


class CommercialRecNotFound(LookupError):
    pass


class CommercialRecConflict(ValueError):
    def __init__(
        self,
        message: str,
        *,
        reason_codes: list[str] | None = None,
        requires_regeneration: bool = False,
    ) -> None:
        super().__init__(message)
        self.reason_codes = list(reason_codes or [])
        self.requires_regeneration = bool(requires_regeneration)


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
          AND (origin_date, created_at) <= (
              SELECT origin_date, created_at FROM commercial.recommendation
              WHERE recommendation_id = :excl AND status = 'PENDING'
          )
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
        SELECT *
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
            or existing["evidence_snapshot"] != json.loads(json.dumps(rec.evidence_snapshot, default=str))
            or existing["alternatives"] != [a.model_dump(mode="json") for a in rec.alternatives]
            or existing["risk_classification"] != rec.risk_classification.value
            or any(existing[k] != getattr(rec, k) for k in (
                "location_scope", "origin_date", "competitive_ref_id", "inventory_ref_id",
                "commodity_ref_id", "assumption_sensitive", "requires_human_approval",
                "policy_version", "calculation_version", "agent_id", "agent_version",
                "revenue_impact_vs_hold", "gross_margin_impact_vs_hold",
                "net_contribution_low", "net_contribution_high",
            ))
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
            explanation, explanation_source, competitive_ref_id, inventory_ref_id, commodity_ref_id,
            policy_version, calculation_version, evidence_fingerprint,
            content_checksum, requires_human_approval, estimation_flag,
            reason_codes, assumptions, evidence_snapshot, idempotency_key, expires_at
        ) VALUES (
            :rid, :run_id, :aid, :aver, :wv, :sc, :sku, :cat, :loc, :od,
            :act, CAST(:alts AS jsonb), :rev, :gm, :nlo, :nhi,
            :feas, :fstat, :rcls, :asens, :esc, :st, 'DISABLED_NO_COMMERCIAL_ACTION_EXECUTED',
            :exp_txt, :exp_src, :cref, :iref, :comm_ref, :pver, :cver, :efp, :chk,
            :rha, 'ESTIMATE', :codes, :assump, CAST(:ev_snap AS jsonb), :ikey, :exp_at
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
        "comm_ref": rec.commodity_ref_id,
        "pver": rec.policy_version, "cver": rec.calculation_version,
        "efp": rec.evidence_fingerprint, "chk": rec.content_checksum,
        "rha": rec.requires_human_approval, "codes": list(rec.reason_codes),
        "assump": list(rec.assumptions),
        "ev_snap": json.dumps(rec.evidence_snapshot or {}, sort_keys=True, default=str),
        "ikey": idempotency_key, "exp_at": rec.expires_at,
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


def has_team_escalation_table(conn: Connection) -> bool:
    """Return True only if migration 024 (`collaboration.team_escalation`) is applied."""
    return bool(conn.execute(text("SELECT to_regclass('collaboration.team_escalation') IS NOT NULL")).scalar())


def get_open_team_escalation_id(conn: Connection, recommendation_id: UUID) -> str | None:
    if not has_team_escalation_table(conn):
        return None
    eid = conn.execute(
        text(
            "SELECT escalation_id FROM collaboration.team_escalation "
            "WHERE recommendation_id = :rid AND status = 'OPEN' LIMIT 1"
        ),
        {"rid": recommendation_id},
    ).scalar()
    return str(eid) if eid is not None else None


def get_escalation_states(conn: Connection, rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Compute authoritative escalation reconciliation state for each recommendation row.

    NEVER fabricates a submitting manager, escalation reason, or timestamp.
    """
    if not rows:
        return {}
    has_table = has_team_escalation_table(conn)
    by_rec: dict[str, list[dict[str, Any]]] = {}
    if has_table:
        rec_ids = [UUID(str(r["recommendation_id"])) for r in rows]
        esc_rows = conn.execute(
            text(
                """
                SELECT escalation_id, recommendation_id, status, submitting_manager_id,
                       escalation_reason, created_at, resolved_at, resolved_by, resolution_reason
                FROM collaboration.team_escalation
                WHERE recommendation_id = ANY(:rids)
                ORDER BY (status = 'OPEN') DESC, created_at DESC
                """
            ),
            {"rids": rec_ids},
        ).mappings().all()
        for er in esc_rows:
            rid_str = str(er["recommendation_id"])
            by_rec.setdefault(rid_str, []).append({
                "escalation_id": str(er["escalation_id"]),
                "status": str(er["status"]),
                "submitting_manager_id": er["submitting_manager_id"],
                "escalation_reason": er["escalation_reason"],
                "created_at": er["created_at"].isoformat() if er["created_at"] else None,
                "resolved_at": er["resolved_at"].isoformat() if er["resolved_at"] else None,
                "resolved_by": er["resolved_by"],
                "resolution_reason": er["resolution_reason"],
            })

    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        rid_str = str(r["recommendation_id"])
        escs = by_rec.get(rid_str, [])
        open_esc = next((e for e in escs if e["status"] == "OPEN"), None)
        completed_esc = next((e for e in escs if e["status"] in ("APPROVED", "REJECTED")), None)
        if open_esc is not None:
            state = "OPEN_TEAM_REVIEW"
        elif completed_esc is not None:
            state = "COMPLETED_TEAM_REVIEW"
        elif bool(r.get("escalation_required")):
            state = "LEGACY_ESCALATION_REQUIRES_RECONCILIATION"
        else:
            state = "NONE"
        out[rid_str] = {
            "team_escalation_state": state,
            "open_team_escalation": open_esc,
            "completed_team_escalation": completed_esc,
            "team_review_schema_available": has_table,
        }
    return out


def decide_recommendation(
    engine: Engine | None,
    *,
    recommendation_id: UUID,
    outcome: str,
    actor_id: str,
    actor_role: str,
    authorize_category: Callable[[str | None], None] | None = None,
    reason: str,
    shown_checksum: str,
    acknowledge_unvalidated_assumptions: bool = False,
    conn: Connection | None = None,
    allow_open_escalation: bool = False,
) -> dict[str, Any]:
    if outcome not in ("APPROVED", "REJECTED"):
        raise ValueError(f"invalid outcome: {outcome}")
    if conn is not None:
        return _decide_recommendation_in_tx(
            conn,
            recommendation_id=recommendation_id,
            outcome=outcome,
            actor_id=actor_id,
            actor_role=actor_role,
            authorize_category=authorize_category,
            reason=reason,
            shown_checksum=shown_checksum,
            acknowledge_unvalidated_assumptions=acknowledge_unvalidated_assumptions,
            allow_open_escalation=allow_open_escalation,
        )
    if engine is None:
        raise ValueError("either engine or conn must be provided")
    with engine.begin() as tx_conn:
        return _decide_recommendation_in_tx(
            tx_conn,
            recommendation_id=recommendation_id,
            outcome=outcome,
            actor_id=actor_id,
            actor_role=actor_role,
            authorize_category=authorize_category,
            reason=reason,
            shown_checksum=shown_checksum,
            acknowledge_unvalidated_assumptions=acknowledge_unvalidated_assumptions,
            allow_open_escalation=allow_open_escalation,
        )


def _decide_recommendation_in_tx(
    conn: Connection,
    *,
    recommendation_id: UUID,
    outcome: str,
    actor_id: str,
    actor_role: str,
    authorize_category: Callable[[str | None], None] | None = None,
    reason: str,
    shown_checksum: str,
    acknowledge_unvalidated_assumptions: bool = False,
    allow_open_escalation: bool = False,
) -> dict[str, Any]:
    with conn.begin_nested():
        if not allow_open_escalation:
            open_eid = get_open_team_escalation_id(conn, recommendation_id)
            if open_eid is not None:
                raise CommercialRecConflict(
                    f"recommendation has an open Team Review escalation ({open_eid}); decide exclusively through /api/team-review/{open_eid}/approve or /reject",
                    reason_codes=["USE_TEAM_REVIEW_ENDPOINT"],
                    requires_regeneration=False,
                )
        # Acquire the writer lock before the recommendation row, matching generation order.
        if outcome == "APPROVED":
            sku = conn.execute(text(
                "SELECT sku FROM commercial.recommendation WHERE recommendation_id = :id"
            ), {"id": recommendation_id}).scalar_one_or_none()
            if sku is None:
                raise CommercialRecNotFound(f"commercial recommendation {recommendation_id} not found")
            conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                {"k": f"national_price_sku:{sku}"},
            )
        row = conn.execute(text(
            "SELECT * FROM commercial.recommendation WHERE recommendation_id = :id FOR UPDATE"
        ), {"id": recommendation_id}).mappings().first()
        if row is None:
            raise CommercialRecNotFound(f"commercial recommendation {recommendation_id} not found")
        if authorize_category is not None:
            # Bind category authority to the locked recommendation and product.
            category = conn.execute(text("""
                SELECT category FROM core.product
                WHERE sku = :sku AND world_version = :wv
            """), {"sku": row["sku"], "wv": row["world_version"]}).scalar_one_or_none()
            if category is None and row["world_version"] == "manual-intake":
                category = row["category"]
            authorize_category(category)
        if row["status"] != "PENDING":
            raise CommercialRecConflict(
                f"recommendation already in terminal state {row['status']}",
                reason_codes=[f"TERMINAL_STATUS_{row['status']}"],
                requires_regeneration=False,
            )
        now = datetime.now(UTC)
        if row["expires_at"] <= now:
            raise CommercialRecConflict(
                "recommendation has expired",
                reason_codes=["RECOMMENDATION_EXPIRED"],
                requires_regeneration=True,
            )
        if shown_checksum != row["content_checksum"]:
            raise CommercialRecConflict(
                "shown_checksum does not match current recommendation checksum",
                reason_codes=["CHECKSUM_MISMATCH"],
                requires_regeneration=True,
            )
        # Phase 3-R6: coordinate approval with concurrent forecast & ETA writers via shared per-SKU advisory lock
        if outcome == "APPROVED":
            stale_reasons: list[str] = []
            stale_details: list[str] = []

            from agents.commercial.data import business_cutoff

            biz_cutoff = business_cutoff(row["origin_date"])
            if row["competitive_ref_id"] is not None:
                c_row = conn.execute(
                    text("SELECT status, expires_at FROM recs.recommendation WHERE id = :id FOR SHARE"),
                    {"id": row["competitive_ref_id"]},
                ).mappings().first()
                c_st = c_row["status"] if c_row else None
                c_exp = c_row["expires_at"] if c_row else None
                if c_st not in ("PENDING", "APPROVED") or (c_exp is not None and c_exp <= biz_cutoff):
                    stale_reasons.append("STALE_COMPETITIVE_REF")
                    stale_details.append(f"competitive ref {row['competitive_ref_id']} status={c_st!r} expires_at={c_exp}")
            if row["inventory_ref_id"] is not None:
                i_row = conn.execute(
                    text("SELECT status, expires_at FROM inventory.recommendation WHERE recommendation_id = :id FOR SHARE"),
                    {"id": row["inventory_ref_id"]},
                ).mappings().first()
                i_st = i_row["status"] if i_row else None
                i_exp = i_row["expires_at"] if i_row else None
                if i_st not in ("PENDING", "APPROVED") or (i_exp is not None and i_exp <= now):
                    stale_reasons.append("STALE_INVENTORY_REF")
                    stale_details.append(f"inventory ref {row['inventory_ref_id']} status={i_st!r} expires_at={i_exp}")
            if row.get("commodity_ref_id") is not None:
                m_st = conn.execute(
                    text("SELECT cost_status FROM commodity.cost_estimate WHERE estimate_id = :id"),
                    {"id": row["commodity_ref_id"]},
                ).scalar()
                if m_st != "ESTIMATE":
                    stale_reasons.append("STALE_COMMODITY_REF")
                    stale_details.append(f"commodity cost estimate {row['commodity_ref_id']} cost_status={m_st!r}")

            ev_snap = row.get("evidence_snapshot") or {}
            if isinstance(ev_snap, str):
                ev_snap = json.loads(ev_snap)

            # Fail closed on migrated/empty evidence snapshot
            if not isinstance(ev_snap, dict) or not ev_snap:
                stale_reasons.append("MISSING_EVIDENCE_SNAPSHOT")
                stale_details.append("evidence_snapshot is empty; cannot verify freshness")
            else:
                from agents.commercial.data import load_commercial_evidence, resolve_eligible_forecast_window
                from policy import load_policy_snapshot

                # Do not trust a stored pair of identifiers without re-deriving it.
                fp = compute_comm_fp(ev_snap)
                if (fp != row["evidence_fingerprint"] or
                        compute_comm_fp({"ev_fp": fp, "action": row["selected_action"]}) != row["content_checksum"]):
                    stale_reasons.append("EVIDENCE_INTEGRITY_MISMATCH")
                    stale_details.append("stored decision and evidence identifiers disagree")
                if ev_snap.get("evidence_origin") not in ("POSTGRESQL", "DIRECT_CALL"):
                    stale_reasons.append("UNKNOWN_EVIDENCE_ORIGIN")
                    stale_details.append("unverifiable evidence origin")
                # Policy drift check
                rec_pol_sha = ev_snap.get("policy_file_sha256")
                if not isinstance(rec_pol_sha, str):
                    stale_reasons.append("STALE_POLICY_DIGEST")
                    stale_details.append("missing policy hash")
                else:
                    cur_pol_sha = load_policy_snapshot("commercial_decision.v1").sha256
                    if cur_pol_sha != rec_pol_sha:
                        stale_reasons.append("STALE_POLICY_DIGEST")
                        stale_details.append(f"policy sha256 changed {rec_pol_sha[:12]} -> {cur_pol_sha[:12]}")

                # Shared target-date forecast window resolver (same logic as generation!)
                recorded_fc_id = ev_snap.get("forecast_run_id")
                latest_fc_id, _fc_by_store, _fc_dates, _fc_dups = resolve_eligible_forecast_window(
                    conn,
                    world_version=row["world_version"],
                    scenario_id=row["scenario_id"],
                    sku=row["sku"],
                    origin_date=row["origin_date"],
                    location_scope=row["location_scope"],
                )
                latest_fc_str = str(latest_fc_id) if latest_fc_id is not None else None
                if latest_fc_str is not None and latest_fc_str != recorded_fc_id:
                    stale_reasons.append("STALE_FORECAST_RUN")
                    stale_details.append(f"forecast_run_id changed from {recorded_fc_id!r} to {latest_fc_str!r}")
                elif recorded_fc_id is not None and latest_fc_str is None:
                    stale_reasons.append("STALE_FORECAST_RUN")
                    stale_details.append(f"forecast_run_id {recorded_fc_id!r} is no longer eligible")

                # Revalidate tracked inbound shipment ETA revisions
                tracked_etas = ev_snap.get("tracked_eta_revisions") or {}
                if isinstance(tracked_etas, dict):
                    for ship_id_str, rec_rev_id in tracked_etas.items():
                        cur_rev_id = conn.execute(text("""
                            SELECT revision_id
                            FROM inventory.inbound_eta_revision
                            WHERE shipment_id = :sid AND revision_kind = 'PLANNING'
                              AND available_at <= :cutoff
                            ORDER BY available_at DESC, effective_at DESC, is_initial ASC, revision_id DESC
                            LIMIT 1
                        """), {"sid": UUID(str(ship_id_str)), "cutoff": biz_cutoff}).scalar()
                        cur_rev_str = str(cur_rev_id) if cur_rev_id is not None else None
                        if cur_rev_str != str(rec_rev_id):
                            stale_reasons.append("STALE_TRANSFER_ETA")
                            stale_details.append(f"shipment {ship_id_str} latest ETA revision {cur_rev_str!r} != {rec_rev_id!r}")

                # Revalidate transfer lane activity / lead time / cost / case pack / capacity
                tx_ev = ev_snap.get("transfer_evidence") or []
                if isinstance(tx_ev, list):
                    for item in tx_ev:
                        if not isinstance(item, dict) or item.get("kind") != "VALIDATED_TRANSFER_LINE":
                            continue
                        lane_id = item.get("lane_id")
                        if not lane_id:
                            continue
                        lane_row = conn.execute(text("""
                            SELECT is_active, lead_time_days, unit_transfer_cost, case_pack_units, max_capacity_units
                            FROM inventory.transfer_lane
                            WHERE lane_id = :lid
                        """), {"lid": lane_id}).mappings().first()
                        if lane_row is None or not bool(lane_row["is_active"]):
                            stale_reasons.append("STALE_TRANSFER_LANE")
                            stale_details.append(f"lane {lane_id} missing or inactive")
                        else:
                            rec_lt = item.get("lead_time_days")
                            cur_lt = int(lane_row["lead_time_days"]) if lane_row["lead_time_days"] is not None else None
                            rec_uc = item.get("unit_transfer_cost")
                            cur_uc = str(lane_row["unit_transfer_cost"]) if lane_row["unit_transfer_cost"] is not None else None
                            if (cur_lt != rec_lt or cur_uc != rec_uc
                                    or lane_row["case_pack_units"] != item.get("case_pack_units")
                                    or lane_row["max_capacity_units"] != item.get("max_capacity_units")):
                                stale_reasons.append("STALE_TRANSFER_LANE")
                                stale_details.append(f"lane {lane_id} parameters changed (lt={cur_lt}, cost={cur_uc})")

                # Full re-resolution for DB-backed PostgreSQL recommendations (catches first ETA,
                # price changes, commodity cost revisions, reservations, commitments, movements, etc.)
                recorded_promo_ref = ev_snap.get("promotion_ref_id")
                recorded_promo_src = ev_snap.get("promotion_source")
                promo_uuid: UUID | None = UUID(str(recorded_promo_ref)) if recorded_promo_ref else None
                if promo_uuid is not None:
                    p_row = conn.execute(text("""
                        SELECT status, action, content_checksum, evidence_fingerprint,
                               delta_vs_baseline, incremental_fixed_cost
                        FROM promotion.recommendation
                        WHERE recommendation_id = :pid FOR SHARE
                    """), {"pid": promo_uuid}).mappings().first()
                    if p_row is None or p_row["status"] not in ("PENDING", "APPROVED"):
                        stale_reasons.append("STALE_PROMOTION_REF")
                        stale_details.append(f"promotion ref {promo_uuid} missing or ineligible status")
                    elif isinstance(recorded_promo_src, dict):
                        if (
                            str(p_row["content_checksum"]) != str(recorded_promo_src.get("content_checksum"))
                            or str(p_row["evidence_fingerprint"]) != str(recorded_promo_src.get("evidence_fingerprint"))
                            or str(p_row["action"]) != str(recorded_promo_src.get("action"))
                            or str(p_row["delta_vs_baseline"]) != str(recorded_promo_src.get("delta_vs_baseline"))
                            or str(p_row["incremental_fixed_cost"]) != str(recorded_promo_src.get("incremental_fixed_cost"))
                        ):
                            stale_reasons.append("STALE_PROMOTION_REF")
                            stale_details.append(f"promotion ref {promo_uuid} economics or checksum changed")

                if ev_snap.get("evidence_origin") == "POSTGRESQL":
                    from datetime import date as _date
                    dl_raw = ev_snap.get("demand_deadline")
                    dl_val = _date.fromisoformat(dl_raw) if isinstance(dl_raw, str) else None
                    cur_ev = load_commercial_evidence(
                        conn,
                        sku=row["sku"],
                        world_version=row["world_version"],
                        scenario_id=row["scenario_id"],
                        origin_date=row["origin_date"],
                        location_scope=row["location_scope"],
                        competitive_ref_id=row["competitive_ref_id"],
                        inventory_ref_id=row["inventory_ref_id"],
                        # Resolve the latest eligible cost, including new inserts.
                        commodity_ref_id=None,
                        promotion_ref_id=promo_uuid,
                        demand_deadline=dl_val,
                    )
                    if not cur_ev.found:
                        stale_reasons.append("INCOMPLETE_CURRENT_EVIDENCE")
                        stale_details.append("current evidence is no longer complete")
                    if cur_ev.commodity_ref_id != row.get("commodity_ref_id"):
                        stale_reasons.append("STALE_COMMODITY_REF")
                        stale_details.append("latest eligible commodity estimate changed")
                    if cur_ev.inventory_ref_id != row.get("inventory_ref_id"):
                        stale_reasons.append("STALE_INVENTORY_REF")
                        stale_details.append("applicable inventory reference changed")
                    if str(cur_ev.unit_cost) != ev_snap.get("unit_cost") or cur_ev.category != row["category"]:
                        stale_reasons.append("STALE_PRODUCT")
                        stale_details.append("underlying cost or product category changed")
                    if str(cur_ev.match_price) != ev_snap.get("match_price"):
                        stale_reasons.append("STALE_COMPETITIVE_REF")
                        stale_details.append("competitive proposal changed")
                    if (cur_ev.forecast_coverage_by_store != ev_snap.get("forecast_coverage_by_store")
                            or cur_ev.demand_basis != ev_snap.get("demand_basis")
                            or cur_ev.forecast_missing_periods != ev_snap.get("forecast_missing_periods")):
                        stale_reasons.append("STALE_DEMAND_BASIS")
                        stale_details.append("forecast or fallback coverage changed")
                    if cur_ev.transfer_evidence != ev_snap.get("transfer_evidence"):
                        stale_reasons.append("STALE_TRANSFER_PLAN")
                        stale_details.append("transfer line identity, donor, terms or costs changed")
                    if str(cur_ev.current_price) != str(ev_snap.get("current_price")):
                        stale_reasons.append("STALE_OUR_PRICE")
                        stale_details.append(f"our_price changed {ev_snap.get('current_price')} -> {cur_ev.current_price}")
                    if cur_ev.location_stock != ev_snap.get("location_stock"):
                        stale_reasons.append("STALE_INVENTORY_STATE")
                        stale_details.append("authoritative location_stock (movements/reservations/commitments) changed")
                    if cur_ev.location_demand != ev_snap.get("location_demand"):
                        stale_reasons.append("STALE_FORECAST_RUN")
                        stale_details.append("resolved per-store demand changed")
                    cur_tx_norm = (
                        sorted([[str(s), str(d), int(q), bool(t)] for s, d, q, t in cur_ev.transfer_lines])
                        if cur_ev.transfer_lines is not None
                        else None
                    )
                    if cur_tx_norm != ev_snap.get("transfer_lines"):
                        stale_reasons.append("STALE_TRANSFER_PLAN")
                        stale_details.append("validated transfer lines changed")
                    if (cur_ev.tracked_eta_revisions or None) != (ev_snap.get("tracked_eta_revisions") or None):
                        stale_reasons.append("STALE_TRANSFER_ETA")
                        stale_details.append("tracked ETA revisions changed (including newly added shipment)")
                    if str(cur_ev.projected_unit_cost) != str(ev_snap.get("projected_unit_cost")):
                        stale_reasons.append("STALE_COMMODITY_REF")
                        stale_details.append(f"projected_unit_cost changed {ev_snap.get('projected_unit_cost')} -> {cur_ev.projected_unit_cost}")
                    if promo_uuid is not None and (
                        cur_ev.promotion_ref_id != promo_uuid
                        or cur_ev.promotion_source != recorded_promo_src
                    ):
                        stale_reasons.append("STALE_PROMOTION_REF")
                        stale_details.append(f"promotion evidence changed for {promo_uuid}")

            if stale_reasons:
                dedup_reasons = list(dict.fromkeys(stale_reasons))
                raise CommercialRecConflict(
                    f"authoritative evidence is stale ({'; '.join(stale_details)}); requires_regeneration=true",
                    reason_codes=dedup_reasons,
                    requires_regeneration=True,
                )
        # Phase 2E-F (F05) & Batch 4 (SEC-006): enforce director-only authority on ALL escalated
        # approvals AND rejections server-side.
        if row["escalation_required"] and actor_role != "category_director":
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
    allowed_categories: frozenset[str] | set[str] | None = None,
    limit: int = 100, offset: int = 0
) -> list[dict[str, Any]]:
    from infra.scoping import append_sql_category_clause

    clauses: list[str] = []
    params: dict[str, Any] = {"lim": limit, "off": offset}
    if not append_sql_category_clause(allowed_categories, clauses, params, column="category"):
        return []
    if status:
        clauses.append("status = :st"); params["st"] = status
    if sku:
        clauses.append("sku = :sku"); params["sku"] = sku
    if category:
        clauses.append("category = :cat"); params["cat"] = category
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    # Predicates assembled strictly from internal literals; all filter values bound via params.
    with engine.connect() as conn:
        rows = conn.execute(text(f"""
            SELECT * FROM commercial.recommendation {where}
            ORDER BY origin_date DESC, created_at DESC, recommendation_id
            LIMIT :lim OFFSET :off
        """), params).mappings().all()  # nosec B608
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


def list_escalations(
    engine: Engine,
    *,
    allowed_categories: frozenset[str] | set[str] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    from infra.scoping import append_sql_category_clause

    clauses = ["escalation_required = true"]
    params: dict[str, Any] = {"lim": limit, "off": offset}
    if not append_sql_category_clause(allowed_categories, clauses, params, column="category"):
        return []
    where = f"WHERE {' AND '.join(clauses)}"
    # Predicates assembled strictly from internal literals; all filter values bound via params.
    with engine.connect() as conn:
        rows = conn.execute(text(f"""
            SELECT * FROM commercial.recommendation
            {where}
            ORDER BY origin_date DESC, created_at DESC, recommendation_id
            LIMIT :lim OFFSET :off
        """), params).mappings().all()  # nosec B608
    return [dict(r) for r in rows]


def summary(
    engine: Engine,
    *,
    allowed_categories: frozenset[str] | set[str] | None = None,
) -> dict[str, Any]:
    """Compute exact, non-double-counted, category-scoped commercial summary counters.

    Authoritative escalation rule (Phase 7C-3):
    - `pending_escalations` / `awaiting_director` count ONLY persisted OPEN rows in
      `collaboration.team_escalation` (never `escalation_required=true` alone).
    - `legacy_escalations_needing_reconciliation` counts PENDING rows with
      `escalation_required=true` and NO persisted `collaboration.team_escalation` row.
    """
    from infra.scoping import append_sql_category_clause

    clauses: list[str] = []
    params: dict[str, Any] = {}
    in_scope = append_sql_category_clause(allowed_categories, clauses, params, column="r.category")

    with engine.connect() as conn:
        has_table = has_team_escalation_table(conn)
        if not in_scope:
            out: dict[str, Any] = {
                "by_status": {},
                "by_action": {},
                "total_recommendations": 0,
                "pending_escalations": 0,
                "awaiting_director": 0,
                "awaiting_manager": 0,
                "legacy_escalations_needing_reconciliation": 0,
                "team_review_schema_available": has_table,
                "execution_status": "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
                "data_classification": "ESTIMATE",
            }
            if allowed_categories is not None:
                out["scoped"] = True
            return out

        where_r = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        and_r = f"AND {' AND '.join(clauses)}" if clauses else ""
        # Category scope predicates come from validated internal clauses; all values bound via params.
        by_status = {
            r[0]: int(r[1])
            for r in conn.execute(
                text(f"SELECT r.status, COUNT(*) FROM commercial.recommendation r {where_r} GROUP BY r.status"),  # nosec B608
                params,
            ).all()
        }
        by_action = {
            r[0]: int(r[1])
            for r in conn.execute(
                text(f"SELECT r.selected_action, COUNT(*) FROM commercial.recommendation r {where_r} GROUP BY r.selected_action"),  # nosec B608
                params,
            ).all()
        }
        total_recs = sum(by_status.values())
        if has_table:
            open_escalations = int(
                conn.execute(
                    text(
                        f"""
                        SELECT COUNT(*) FROM collaboration.team_escalation e
                        JOIN commercial.recommendation r ON r.recommendation_id = e.recommendation_id
                        WHERE e.status = 'OPEN' {and_r}
                        """  # nosec B608
                    ),
                    params,
                ).scalar_one()
            )
            legacy_reconcile = int(
                conn.execute(
                    text(
                        f"""
                        SELECT COUNT(*) FROM commercial.recommendation r
                        WHERE r.status = 'PENDING'
                          AND r.escalation_required = true
                          AND NOT EXISTS (
                              SELECT 1 FROM collaboration.team_escalation e
                              WHERE e.recommendation_id = r.recommendation_id
                          )
                          {and_r}
                        """  # nosec B608
                    ),
                    params,
                ).scalar_one()
            )
            awaiting_manager = int(
                conn.execute(
                    text(
                        f"""
                        SELECT COUNT(*) FROM commercial.recommendation r
                        WHERE r.status = 'PENDING'
                          AND r.escalation_required = false
                          AND NOT EXISTS (
                              SELECT 1 FROM collaboration.team_escalation e
                              WHERE e.recommendation_id = r.recommendation_id AND e.status = 'OPEN'
                          )
                          {and_r}
                        """  # nosec B608
                    ),
                    params,
                ).scalar_one()
            )
        else:
            open_escalations = 0
            legacy_reconcile = int(
                conn.execute(
                    text(
                        f"SELECT COUNT(*) FROM commercial.recommendation r WHERE r.status = 'PENDING' AND r.escalation_required = true {and_r}"  # nosec B608
                    ),
                    params,
                ).scalar_one()
            )
            awaiting_manager = int(
                conn.execute(
                    text(
                        f"SELECT COUNT(*) FROM commercial.recommendation r WHERE r.status = 'PENDING' AND r.escalation_required = false {and_r}"  # nosec B608
                    ),
                    params,
                ).scalar_one()
            )
    out = {
        "by_status": by_status,
        "by_action": by_action,
        "total_recommendations": total_recs,
        "pending_escalations": open_escalations,
        "awaiting_director": open_escalations,
        "awaiting_manager": awaiting_manager,
        "legacy_escalations_needing_reconciliation": legacy_reconcile,
        "team_review_schema_available": has_table,
        "execution_status": "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
        "data_classification": "ESTIMATE",
    }
    if allowed_categories is not None:
        out["scoped"] = True
    return out
