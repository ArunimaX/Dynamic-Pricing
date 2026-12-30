"""PostgreSQL persistence, transactional approvals & queries for Phase 2D Inventory Agent."""
from datetime import UTC, datetime
import json
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text

from contracts.events import (
    EventEnvelope,
    InventoryRecommendationCreatedPayload,
    InventoryRecommendationDecidedPayload,
)
from contracts.inventory_recommendations import InventoryRecommendation
from infra import audit
from infra.inventory_store import lock_skus
from infra.events.store import publish_event


class InventoryRecNotFound(LookupError):
    pass


class InventoryRecConflict(ValueError):
    pass


class InventoryRiskAckRequired(ValueError):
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
    opportunity_count: int,
    recommendation_count: int,
    policy_version: str,
) -> None:
    conn.execute(text("""
        INSERT INTO inventory.agent_run (
            run_id, agent_version, world_version, scenario_id, origin_date,
            status, opportunity_count, recommendation_count, policy_version
        ) VALUES (
            :rid, :av, :wv, :sc, :od, :st, :oc, :rc, :pv
        ) ON CONFLICT (run_id) DO NOTHING
    """), {
        "rid": run_id, "av": agent_version, "wv": world_version, "sc": scenario_id,
        "od": origin_date, "st": status, "oc": opportunity_count,
        "rc": recommendation_count, "pv": policy_version,
    })


def persist_recommendation(
    conn: Connection,
    rec: InventoryRecommendation,
    *,
    idempotency_key: str,
    publish_outbox: bool = True,
) -> tuple[str, UUID]:
    """Persist inventory recommendation idempotently with atomic outbox event."""
    lock_skus(conn, [rec.sku])
    existing = conn.execute(text("""
        SELECT recommendation_id, world_version, scenario_id, sku, source_location_id,
               destination_location_id, origin_date, action_type, proposed_qty,
               residual_shortage_qty, stock_feasible, content_checksum, evidence_fingerprint
        FROM inventory.recommendation WHERE idempotency_key = :k
    """), {"k": idempotency_key}).mappings().first()
    if existing is not None:
        if (
            existing["world_version"] != rec.world_version
            or existing["scenario_id"] != rec.scenario_id
            or existing["sku"] != rec.sku
            or existing["source_location_id"] != rec.source_location_id
            or existing["destination_location_id"] != rec.destination_location_id
            or existing["origin_date"] != rec.origin_date
            or existing["action_type"] != rec.action_type.value
            or int(existing["proposed_qty"]) != rec.proposed_qty
            or int(existing["residual_shortage_qty"]) != rec.residual_shortage_qty
            or bool(existing["stock_feasible"]) != rec.stock_feasible
            or existing["content_checksum"] != rec.content_checksum
            or existing["evidence_fingerprint"] != rec.evidence_fingerprint
        ):
            raise InventoryRecConflict(
                f"idempotency_key {idempotency_key!r} already exists with conflicting recommendation"
            )
        return "EXACT_REPLAY", UUID(str(existing["recommendation_id"]))

    conn.execute(text("""
        INSERT INTO inventory.recommendation (
            recommendation_id, run_id, agent_id, agent_version, world_version,
            scenario_id, sku, source_location_id, destination_location_id,
            origin_date, action_type, proposed_qty, residual_shortage_qty,
            case_pack_qty, stock_feasible, risk_classification, financial_status,
            impact, status, execution_status, explanation, explanation_source,
            policy_version, calculation_version, evidence_fingerprint,
            content_checksum, requires_human_approval, estimation_flag,
            reason_codes, assumptions, idempotency_key, expires_at
        ) VALUES (
            :rid, :run_id, :aid, :aver, :wv, :sc, :sku, :src, :dst, :od,
            :act, :pqty, :rshort, :cp, :feas, :rcls, :fstat,
            CAST(:impact AS jsonb), :st, 'DISABLED_NO_STOCK_MOVED', :exp_txt, :exp_src,
            :pver, :cver, :efp, :chk, :rha, 'ESTIMATE', :codes, :assump, :ikey, :exp_at
        )
    """), {
        "rid": rec.recommendation_id, "run_id": rec.run_id, "aid": rec.agent_id,
        "aver": rec.agent_version, "wv": rec.world_version, "sc": rec.scenario_id,
        "sku": rec.sku, "src": rec.source_location_id, "dst": rec.destination_location_id,
        "od": rec.origin_date, "act": rec.action_type.value, "pqty": rec.proposed_qty,
        "rshort": rec.residual_shortage_qty, "cp": rec.case_pack_qty,
        "feas": rec.stock_feasible, "rcls": rec.risk_classification.value,
        "fstat": rec.impact.financial_status.value,
        "impact": json.dumps(rec.impact.model_dump(mode="json"), sort_keys=True),
        "st": rec.status.value, "exp_txt": rec.explanation, "exp_src": rec.explanation_source,
        "pver": rec.policy_version, "cver": rec.calculation_version,
        "efp": rec.evidence_fingerprint, "chk": rec.content_checksum,
        "rha": rec.requires_human_approval, "codes": list(rec.reason_codes),
        "assump": list(rec.assumptions), "ikey": idempotency_key, "exp_at": rec.expires_at,
    })

    audit.append(
        conn, actor=f"agent:{rec.agent_id}",
        action="INVENTORY_RECOMMENDATION_CREATED",
        subject=f"inventory_recommendation:{rec.recommendation_id}",
        payload={"sku": rec.sku, "action_type": rec.action_type.value, "proposed_qty": rec.proposed_qty},
    )

    if publish_outbox:
        now = datetime.now(UTC)
        publish_event(conn, EventEnvelope(
            event_id=uuid4(),
            event_type="inventory.recommendation.created.v1",
            producer=rec.agent_id,
            aggregate_type="inventory_recommendation",
            aggregate_id=str(rec.recommendation_id),
            aggregate_version=1,
            occurred_at=now,
            available_at=now,
            correlation_id=rec.run_id,
            idempotency_key=f"inv.rec.created:{idempotency_key}",
            world_version=rec.world_version,
            scenario_id=rec.scenario_id,
            scope_key=f"{rec.sku}:{rec.destination_location_id}",
            evidence_fingerprint=rec.evidence_fingerprint,
            payload=InventoryRecommendationCreatedPayload(
                recommendation_id=rec.recommendation_id,
                run_id=rec.run_id,
                sku=rec.sku,
                source_location_id=rec.source_location_id,
                destination_location_id=rec.destination_location_id,
                action_type=rec.action_type.value,
                proposed_qty=rec.proposed_qty,
                stock_feasible=rec.stock_feasible,
                financial_status=rec.impact.financial_status.value,
                evidence_fingerprint=rec.evidence_fingerprint,
                content_checksum=rec.content_checksum,
            ),
        ))
    return "CREATED", rec.recommendation_id


def resolve_donor_available_qty(
    conn: Connection,
    *,
    world_version: str,
    scenario_id: str,
    sku: str,
    source_location_id: str,
    origin_date: object,
) -> int:
    """Resolve authoritative donor availability server-side (Phase 2E-F, F04).

    Precedence:
    1. Append-only `inventory.stock_movement` ledger balance (for warehouses/DCs or ledger-backed stores)
    2. Latest `facts.stock_snapshot` on or before `origin_date`
    Subtracts active `inventory.reservation` quantities.
    Raises `InventoryRecConflict` when no authoritative stock evidence exists (fail closed).
    """
    cutoff = datetime.combine(origin_date, datetime.max.time(), tzinfo=UTC)
    mv_row = conn.execute(text("""
        SELECT COUNT(*)::int AS cnt, COALESCE(SUM(quantity), 0)::int AS bal
        FROM inventory.stock_movement
        WHERE world_version = :wv AND scenario_id = :sc
          AND sku = :sku AND location_id = :src
          AND business_date <= :od AND available_at <= :cutoff
    """), {
        "wv": world_version, "sc": scenario_id,
        "sku": sku, "src": source_location_id, "od": origin_date, "cutoff": cutoff,
    }).mappings().one()

    if int(mv_row["cnt"]) > 0:
        physical = int(mv_row["bal"])
    else:
        snap_qty = conn.execute(text("""
            SELECT on_hand FROM facts.stock_snapshot
            WHERE sku = :sku AND store_id = :src
              AND world_version = :wv AND snapshot_date <= :od
            ORDER BY snapshot_date DESC LIMIT 1
        """), {
            "sku": sku, "src": source_location_id,
            "wv": world_version, "od": origin_date,
        }).scalar()
        if snap_qty is None:
            raise InventoryRecConflict(
                f"missing authoritative stock evidence for donor {source_location_id}"
            )
        physical = int(snap_qty)

    reserved = int(conn.execute(text("""
        SELECT COALESCE(SUM(quantity), 0)
        FROM inventory.reservation
        WHERE world_version = :wv AND scenario_id = :sc
          AND sku = :sku AND location_id = :src
          AND available_at <= :cutoff
          AND (expires_at IS NULL OR expires_at > :cutoff)
          AND (released_available_at IS NULL OR released_available_at > :cutoff)
          AND (consumed_available_at IS NULL OR consumed_available_at > :cutoff)
    """), {
        "wv": world_version, "sc": scenario_id,
        "sku": sku, "src": source_location_id, "cutoff": cutoff,
    }).scalar_one())

    return max(0, physical - reserved)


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
    donor_available_qty: int | None = None,
) -> dict[str, Any]:
    """Record exactly one human decision transactionally (NO stock movement ever executes).

    When `outcome == 'APPROVED'` and `source_location_id` is set with `proposed_qty > 0`,
    acquires a deterministic PostgreSQL transaction-scoped advisory lock on the donor
    `(world_version, scenario_id, sku, source_location_id)` and persists an active
    `inventory.planning_commitment` row. If `donor_available_qty` is provided and
    `already_committed + proposed_qty > donor_available_qty`, raises `InventoryRecConflict`.
    """
    if outcome not in ("APPROVED", "REJECTED"):
        raise ValueError(f"invalid outcome: {outcome}")
    now = datetime.now(UTC)
    with engine.begin() as conn:
        sku = conn.execute(text(
            "SELECT sku FROM inventory.recommendation WHERE recommendation_id = :id"
        ), {"id": recommendation_id}).scalar_one_or_none()
        if sku is not None:
            lock_skus(conn, [sku])
        row = conn.execute(text("""
            SELECT * FROM inventory.recommendation WHERE recommendation_id = :id FOR UPDATE
        """), {"id": recommendation_id}).mappings().first()
        if row is None:
            raise InventoryRecNotFound(f"inventory recommendation {recommendation_id} not found")
        if authorize_category is not None:
            # Bind category authority to the locked recommendation and product.
            category = conn.execute(text("""
                SELECT category FROM core.product
                WHERE sku = :sku AND world_version = :wv
            """), {"sku": row["sku"], "wv": row["world_version"]}).scalar_one_or_none()
            authorize_category(category)
        if row["status"] != "PENDING":
            raise InventoryRecConflict(f"recommendation already in terminal state {row['status']}")
        if row["expires_at"] < now:
            conn.execute(text(
                "UPDATE inventory.recommendation SET status = 'EXPIRED' WHERE recommendation_id = :id"
            ), {"id": recommendation_id})
            raise InventoryRecConflict("recommendation has expired")
        if shown_checksum != row["content_checksum"]:
            raise InventoryRecConflict("shown_checksum does not match current recommendation checksum")
        if outcome == "APPROVED" and row["financial_status"] == "INSUFFICIENT_FINANCIAL_EVIDENCE" and not acknowledge_unvalidated_assumptions:
            raise InventoryRiskAckRequired(
                "approving recommendation with INSUFFICIENT_FINANCIAL_EVIDENCE requires risk acknowledgement"
            )

        commitment_id: UUID | None = None
        if outcome == "APPROVED" and row["source_location_id"] and int(row["proposed_qty"]) > 0:
            lock_key = f"inv_donor:{row['world_version']}:{row['scenario_id']}:{row['sku']}:{row['source_location_id']}"
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": lock_key})
            committed = int(conn.execute(text("""
                SELECT COALESCE(SUM(committed_qty), 0)
                FROM inventory.planning_commitment
                WHERE world_version = :wv AND scenario_id = :sc
                  AND sku = :sku AND source_location_id = :src
                  AND status = 'ACTIVE'
            """), {
                "wv": row["world_version"], "sc": row["scenario_id"],
                "sku": row["sku"], "src": row["source_location_id"],
            }).scalar_one())
            proposed = int(row["proposed_qty"])
            # Phase 2E-F (F04): resolve authoritative donor availability server-side (ledger/snapshot - active reservations)
            resolved_avail = donor_available_qty
            if resolved_avail is None:
                resolved_avail = resolve_donor_available_qty(
                    conn,
                    world_version=row["world_version"],
                    scenario_id=row["scenario_id"],
                    sku=row["sku"],
                    source_location_id=row["source_location_id"],
                    origin_date=row["origin_date"],
                )
            if committed + proposed > resolved_avail:
                raise InventoryRecConflict(
                    f"donor {row['source_location_id']} oversubscribed: "
                    f"committed={committed} + proposed={proposed} > available={resolved_avail}"
                )
            commitment_id = uuid4()
            conn.execute(text("""
                INSERT INTO inventory.planning_commitment (
                    commitment_id, recommendation_id, world_version, scenario_id,
                    sku, source_location_id, destination_location_id, committed_qty, status
                ) VALUES (
                    :cid, :rid, :wv, :sc, :sku, :src, :dst, :qty, 'ACTIVE'
                )
            """), {
                "cid": commitment_id, "rid": recommendation_id,
                "wv": row["world_version"], "sc": row["scenario_id"],
                "sku": row["sku"], "src": row["source_location_id"],
                "dst": row["destination_location_id"], "qty": proposed,
            })

        approval_id = uuid4()
        conn.execute(text("""
            INSERT INTO inventory.approval (
                approval_id, recommendation_id, actor_id, actor_role, outcome,
                reason, shown_checksum, risk_acknowledged, execution_status, decided_at
            ) VALUES (
                :aid, :rid, :actor, :role, :out, :reason, :chk, :ack, 'DISABLED_NO_STOCK_MOVED', :now
            )
        """), {
            "aid": approval_id, "rid": recommendation_id, "actor": actor_id,
            "role": actor_role, "out": outcome, "reason": reason,
            "chk": shown_checksum, "ack": acknowledge_unvalidated_assumptions, "now": now,
        })
        conn.execute(text(
            "UPDATE inventory.recommendation SET status = :st WHERE recommendation_id = :id"
        ), {"st": outcome, "id": recommendation_id})

        audit.append(
            conn, actor=actor_id,
            action=f"INVENTORY_RECOMMENDATION_{outcome}",
            subject=f"inventory_recommendation:{recommendation_id}",
            payload={"approval_id": str(approval_id), "reason": reason, "execution_status": "DISABLED_NO_STOCK_MOVED"},
        )
        publish_event(conn, EventEnvelope(
            event_id=uuid4(),
            event_type="inventory.recommendation.decided.v1",
            producer="inventory-approval-api",
            aggregate_type="inventory_recommendation",
            aggregate_id=str(recommendation_id),
            aggregate_version=2,
            occurred_at=now,
            available_at=now,
            correlation_id=UUID(str(row["run_id"])),
            idempotency_key=f"inv.rec.decided:{recommendation_id}:{outcome}",
            world_version=row["world_version"],
            scenario_id=row["scenario_id"],
            scope_key=f"{row['sku']}:{row['destination_location_id']}",
            evidence_fingerprint=row["evidence_fingerprint"],
            payload=InventoryRecommendationDecidedPayload(
                recommendation_id=recommendation_id,
                approval_id=approval_id,
                outcome=outcome,  # type: ignore[arg-type]
                actor_id=actor_id,
                execution_status="DISABLED_NO_STOCK_MOVED",
            ),
        ))
    return {
        "approval_id": str(approval_id),
        "recommendation_id": str(recommendation_id),
        "planning_commitment_id": str(commitment_id) if commitment_id else None,
        "outcome": outcome,
        "execution_status": "DISABLED_NO_STOCK_MOVED",
    }


def summary(
    engine: Engine,
    *,
    allowed_categories: frozenset[str] | set[str] | None = None,
) -> dict[str, Any]:
    from infra.scoping import append_sql_sku_category_clause

    ir_clauses: list[str] = []
    ir_params: dict[str, Any] = {}
    pc_clauses = ["pc.status = 'ACTIVE'"]
    pc_params: dict[str, Any] = {}
    in_scope = append_sql_sku_category_clause(
        allowed_categories, ir_clauses, ir_params, sku_expr="ir.sku"
    )
    append_sql_sku_category_clause(
        allowed_categories, pc_clauses, pc_params, sku_expr="pc.sku"
    )
    if not in_scope:
        out: dict[str, Any] = {
            "by_status": {},
            "by_action_type": {},
            "active_committed_units": 0,
            "execution_status": "DISABLED_NO_STOCK_MOVED",
            "data_classification": "ESTIMATE",
        }
        if allowed_categories is not None:
            out["scoped"] = True
        return out

    ir_where = f"WHERE {' AND '.join(ir_clauses)}" if ir_clauses else ""
    pc_where = f"WHERE {' AND '.join(pc_clauses)}"
    with engine.connect() as conn:
        # Predicates assembled strictly from validated internal clauses; all values bound via params.
        by_status = {
            r[0]: int(r[1])
            for r in conn.execute(
                text(f"SELECT ir.status, COUNT(*) FROM inventory.recommendation ir {ir_where} GROUP BY ir.status"),  # nosec B608
                ir_params,
            ).all()
        }
        by_action = {
            r[0]: int(r[1])
            for r in conn.execute(
                text(f"SELECT ir.action_type, COUNT(*) FROM inventory.recommendation ir {ir_where} GROUP BY ir.action_type"),  # nosec B608
                ir_params,
            ).all()
        }
        active_committed = int(
            conn.execute(
                text(f"SELECT COALESCE(SUM(pc.committed_qty), 0) FROM inventory.planning_commitment pc {pc_where}"),  # nosec B608
                pc_params,
            ).scalar_one()
        )
    out = {
        "by_status": by_status,
        "by_action_type": by_action,
        "active_committed_units": active_committed,
        "execution_status": "DISABLED_NO_STOCK_MOVED",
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
    allowed_categories: frozenset[str] | set[str] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    from infra.scoping import append_sql_sku_category_clause

    clauses: list[str] = []
    params: dict[str, Any] = {"lim": limit, "off": offset}
    if not append_sql_sku_category_clause(
        allowed_categories, clauses, params, sku_expr="inventory.recommendation.sku"
    ):
        return []
    if status:
        clauses.append("status = :st"); params["st"] = status
    if sku:
        clauses.append("sku = :sku"); params["sku"] = sku
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    # Predicates assembled strictly from validated internal clauses; all values bound via params.
    with engine.connect() as conn:
        rows = conn.execute(text(f"""
            SELECT * FROM inventory.recommendation {where}
            ORDER BY origin_date DESC, created_at DESC, recommendation_id
            LIMIT :lim OFFSET :off
        """), params).mappings().all()  # nosec B608
    return [dict(r) for r in rows]


def get_recommendation(engine: Engine, recommendation_id: UUID) -> dict[str, Any] | None:
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT * FROM inventory.recommendation WHERE recommendation_id = :id"
        ), {"id": recommendation_id}).mappings().first()
    return dict(row) if row else None


def list_agent_runs(engine: Engine, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT * FROM inventory.agent_run
            ORDER BY origin_date DESC, created_at DESC, run_id
            LIMIT :lim OFFSET :off
        """), {"lim": limit, "off": offset}).mappings().all()
    return [dict(r) for r in rows]
