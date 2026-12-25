"""Registered Phase 2B event consumer for the Inventory Allocation Agent (Phase 2E-F, F08).

Loosely coupled: never imports other agents or `mockworld`.
Reacts to typed outbox events by loading PostgreSQL evidence, running the deterministic
allocation graph, and persisting recommendations idempotently.
"""
from sqlalchemy import Connection, text

from agents.inventory.data import load_allocation_evidence
from agents.inventory.graph import AGENT_VERSION, POLICY_VERSION, run_allocation_agent
from contracts.events import EventEnvelope
from infra import inventory_recommendation_store
from infra.events.subscriptions import register_subscription

INVENTORY_CONSUMER_ID = "inventory_allocation_agent.v1"
INVENTORY_SUBSCRIBED_EVENTS: tuple[str, ...] = (
    "competitive.recommendation.created.v1",
    "inventory.snapshot.created.v1",
    "inventory.receipt.recorded.v1",
    "inventory.reservation.changed.v1",
)


def register_inventory_subscriptions(conn: Connection) -> list[str]:
    ids: list[str] = []
    for event_type in INVENTORY_SUBSCRIBED_EVENTS:
        sid = register_subscription(
            conn,
            consumer_id=INVENTORY_CONSUMER_ID,
            event_type=event_type,
            schema_version="1.0.0",
            description="Inventory Allocation Agent event-driven trigger (F08)",
        )
        ids.append(str(sid))
    return ids


def handle_inventory_event(conn: Connection, envelope: EventEnvelope) -> str:
    """Consumer callback compatible with `infra.events.consumer.ConsumerFn`."""
    payload = envelope.payload
    sku = getattr(payload, "sku", None)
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

    origin_date = envelope.occurred_at.date()
    # Phase 3-R3 (R3-05): preserve authoritative business as_of_date from upstream competitive rec
    if envelope.event_type == "competitive.recommendation.created.v1":
        rec_id = getattr(payload, "recommendation_id", None)
        if rec_id is not None:
            auth_date = conn.execute(
                text("SELECT as_of_date FROM recs.recommendation WHERE id = :id"),
                {"id": rec_id},
            ).scalar()
            if auth_date is not None:
                origin_date = auth_date
    ev = load_allocation_evidence(
        conn,
        sku=sku,
        world_version=str(world_version),
        scenario_id=envelope.scenario_id,
        origin_date=origin_date,
    )
    if not ev.found:
        return f"INSUFFICIENT_EVIDENCE:{sku}:{envelope.event_id}"

    st = run_allocation_agent(
        sku=sku,
        world_version=str(world_version),
        scenario_id=envelope.scenario_id,
        origin_date=origin_date,
        donors=ev.donors,
        recipients=ev.recipients,
        case_pack_qty=ev.case_pack_qty,
        allowed_edges=ev.allowed_edges,
    )
    recs = st["recommendations"]
    inventory_recommendation_store.persist_agent_run(
        conn,
        run_id=st["run_id"],
        agent_version=AGENT_VERSION,
        world_version=str(world_version),
        scenario_id=envelope.scenario_id,
        origin_date=origin_date,
        status=st["status"],
        opportunity_count=len(ev.recipients),
        recommendation_count=len(recs),
        policy_version=POLICY_VERSION,
    )
    persisted_ids: list[str] = []
    for rec in recs:
        ikey = f"evt:{INVENTORY_CONSUMER_ID}:{envelope.event_id}:{rec.destination_location_id}:{rec.source_location_id or 'NONE'}"
        _, rid = inventory_recommendation_store.persist_recommendation(conn, rec, idempotency_key=ikey)
        persisted_ids.append(str(rid))
    return f"INV_RECS:{','.join(persisted_ids)}" if persisted_ids else f"NO_RECS:{envelope.event_id}"
