"""Registered Phase 2B event consumer for the Commercial Decision Agent (Phase 2E-F, F08).

Loosely coupled: never imports other agents or `mockworld`.
Never subscribes to its own `commercial.*` events (loop prevention).
"""
from uuid import UUID

from sqlalchemy import Connection, text

from agents.commercial.data import load_commercial_evidence
from agents.commercial.graph import AGENT_VERSION, POLICY_VERSION, run_commercial_agent
from contracts.events import EventEnvelope
from infra import commercial_decision_store
from infra.events.subscriptions import register_subscription

COMMERCIAL_CONSUMER_ID = "commercial_decision_agent.v1"
COMMERCIAL_SUBSCRIBED_EVENTS: tuple[str, ...] = (
    "competitive.recommendation.created.v1",
    "inventory.recommendation.created.v1",
    "inventory.recommendation.decided.v1",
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
        world_version = conn.execute(
            text("SELECT world_version FROM core.product WHERE sku = :sku LIMIT 1"),
            {"sku": sku},
        ).scalar()
    if not world_version:
        return f"SKIPPED_NO_WORLD_VERSION:{envelope.event_id}"

    comp_ref: UUID | None = None
    inv_ref: UUID | None = None
    if envelope.event_type == "competitive.recommendation.created.v1":
        comp_ref = getattr(payload, "recommendation_id", None)
    elif envelope.event_type in ("inventory.recommendation.created.v1", "inventory.recommendation.decided.v1"):
        inv_ref = getattr(payload, "recommendation_id", None)

    origin_date = envelope.occurred_at.date()
    ev = load_commercial_evidence(
        conn,
        sku=sku,
        world_version=str(world_version),
        scenario_id=envelope.scenario_id,
        origin_date=origin_date,
        competitive_ref_id=comp_ref,
        inventory_ref_id=inv_ref,
    )
    if not ev.found or ev.category is None or ev.current_price is None or ev.match_price is None or ev.unit_cost is None or ev.available_inventory is None:
        return f"INSUFFICIENT_EVIDENCE:{sku}:{envelope.event_id}"

    st = run_commercial_agent(
        sku=ev.sku,
        category=ev.category,
        world_version=ev.world_version,
        scenario_id=ev.scenario_id,
        location_scope=ev.location_scope,
        origin_date=ev.origin_date,
        current_price=ev.current_price,
        match_price=ev.match_price,
        unit_cost=ev.unit_cost,
        hold_demand=ev.hold_demand or 0,
        match_demand=ev.match_demand or 0,
        available_inventory=ev.available_inventory,
        transfer_qty=ev.transfer_qty,
        transfer_cost_low=ev.transfer_cost_low,
        transfer_cost_high=ev.transfer_cost_high,
        competitive_ref_id=ev.competitive_ref_id,
        inventory_ref_id=ev.inventory_ref_id,
    )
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
