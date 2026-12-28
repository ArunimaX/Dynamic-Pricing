"""Registered Phase 2B event consumer for the Commercial Decision Agent (Phase 2E-F, F08).

Loosely coupled: never imports other agents or `mockworld`.
Never subscribes to its own `commercial.*` events (loop prevention).
"""
from uuid import UUID

from sqlalchemy import Connection, text

from agents.commercial.data import evidence_to_commercial_kwargs, load_commercial_evidence
from agents.commercial.graph import AGENT_VERSION, POLICY_VERSION, run_commercial_agent
from contracts.events import EventEnvelope
from infra import commercial_decision_store
from infra.events.subscriptions import register_subscription

COMMERCIAL_CONSUMER_ID = "commercial_decision_agent.v1"
COMMERCIAL_SUBSCRIBED_EVENTS: tuple[str, ...] = (
    "competitive.recommendation.created.v1",
    "inventory.recommendation.created.v1",
    "inventory.recommendation.decided.v1",
    "commodity.cost_estimated.v1",
    "commodity.recommendation.created.v1",
    "promotion.recommendation.created.v1",
    "promotion.recommendation.decided.v1",
)


def register_commercial_subscriptions(conn: Connection) -> list[str]:
    ids: list[str] = []
    for event_type in COMMERCIAL_SUBSCRIBED_EVENTS:
        sid = register_subscription(
            conn,
            consumer_id=COMMERCIAL_CONSUMER_ID,
            event_type=event_type,
            schema_version="1.0.0",
            description="Commercial Decision Agent event-driven consolidation trigger (F08)",
        )
        ids.append(str(sid))
    return ids


def handle_commercial_event(conn: Connection, envelope: EventEnvelope) -> str:
    """Consumer callback compatible with `infra.events.consumer.ConsumerFn`."""
    payload = envelope.payload
    sku = envelope.scope_key.split(":", 1)[0] if ":" in envelope.scope_key else None
    sku = getattr(payload, "sku", None) or sku
    if not sku:
        return f"SKIPPED_NO_SCOPE:{envelope.event_id}"

    world_version = envelope.world_version
    if not world_version:
        wvs = [
            str(r[0])
            for r in conn.execute(
                text("SELECT DISTINCT world_version FROM core.product WHERE sku = :sku ORDER BY world_version"),
                {"sku": sku},
            ).all()
        ]
        if len(wvs) == 1:
            world_version = wvs[0]
        elif len(wvs) > 1:
            return f"AMBIGUOUS_WORLD_VERSION:{sku}:{envelope.event_id}"
    if not world_version:
        return f"SKIPPED_NO_WORLD_VERSION:{envelope.event_id}"

    comp_ref: UUID | None = None
    inv_ref: UUID | None = None
    comm_ref: UUID | None = None
    comm_rec_ref: UUID | None = None
    promo_ref: UUID | None = None
    if envelope.event_type == "competitive.recommendation.created.v1":
        comp_ref = getattr(payload, "recommendation_id", None)
    elif envelope.event_type in ("inventory.recommendation.created.v1", "inventory.recommendation.decided.v1"):
        inv_ref = getattr(payload, "recommendation_id", None)
    elif envelope.event_type == "commodity.cost_estimated.v1":
        comm_ref = getattr(payload, "estimate_id", None)
    elif envelope.event_type == "commodity.recommendation.created.v1":
        comm_rec_ref = getattr(payload, "recommendation_id", None)
    elif envelope.event_type in ("promotion.recommendation.created.v1", "promotion.recommendation.decided.v1"):
        promo_ref = getattr(payload, "recommendation_id", None)

    origin_date = envelope.occurred_at.date()
    # Phase 3-R3 (R3-05): preserve authoritative business as_of_date from upstream specialist records
    if comp_ref is not None:
        auth_date = conn.execute(
            text("SELECT as_of_date FROM recs.recommendation WHERE id = :id"),
            {"id": comp_ref},
        ).scalar()
        if auth_date is not None:
            origin_date = auth_date
    elif inv_ref is not None:
        auth_date = conn.execute(
            text("SELECT origin_date FROM inventory.recommendation WHERE recommendation_id = :id"),
            {"id": inv_ref},
        ).scalar()
        if auth_date is not None:
            origin_date = auth_date
    elif comm_ref is not None:
        auth_date = conn.execute(
            text("SELECT as_of_date FROM commodity.cost_estimate WHERE estimate_id = :id"),
            {"id": comm_ref},
        ).scalar()
        if auth_date is not None:
            origin_date = auth_date
    elif comm_rec_ref is not None:
        auth_date = conn.execute(
            text("SELECT business_date FROM commodity.recommendation WHERE recommendation_id = :id"),
            {"id": comm_rec_ref},
        ).scalar()
        if auth_date is not None:
            origin_date = auth_date
    elif promo_ref is not None:
        auth_date = conn.execute(
            text("SELECT business_date FROM promotion.recommendation WHERE recommendation_id = :id"),
            {"id": promo_ref},
        ).scalar()
        if auth_date is not None:
            origin_date = auth_date
    # Serialize generation with approvals and inventory or cost revisions.
    from infra.inventory_store import lock_skus
    lock_skus(conn, [sku])
    ev = load_commercial_evidence(
        conn,
        sku=sku,
        world_version=str(world_version),
        scenario_id=envelope.scenario_id,
        origin_date=origin_date,
        competitive_ref_id=comp_ref,
        inventory_ref_id=inv_ref,
        commodity_ref_id=comm_ref,
        commodity_recommendation_ref_id=comm_rec_ref,
        promotion_ref_id=promo_ref,
    )
    if not ev.found or ev.category is None or ev.current_price is None or ev.match_price is None or ev.unit_cost is None or ev.available_inventory is None or ev.hold_demand is None:
        return f"INSUFFICIENT_EVIDENCE:{sku}:{envelope.event_id}"

    st = run_commercial_agent(**evidence_to_commercial_kwargs(ev))
    rec = st["recommendation"]
    commercial_decision_store.persist_agent_run(
        conn,
        run_id=st["run_id"],
        agent_version=AGENT_VERSION,
        world_version=rec.world_version,
        scenario_id=rec.scenario_id,
        origin_date=rec.origin_date,
        status=st["status"],
        recommendation_count=1,
        policy_version=POLICY_VERSION,
    )
    ikey = f"evt:{COMMERCIAL_CONSUMER_ID}:{envelope.event_id}:{rec.sku}:{rec.location_scope}"
    _, rid = commercial_decision_store.persist_recommendation(conn, rec, idempotency_key=ikey)
    commercial_decision_store.supersede_pending_recommendations(
        conn,
        world_version=rec.world_version,
        scenario_id=rec.scenario_id,
        sku=rec.sku,
        location_scope=rec.location_scope,
        exclude_recommendation_id=rid,
    )
    return f"COMM_REC:{rid}"
