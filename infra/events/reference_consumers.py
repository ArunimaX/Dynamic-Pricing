"""Deterministic internal reference consumers for Phase 2B end-to-end verification.

These are infrastructure reference projections ONLY — never autonomous pricing or
inventory allocation agents, never modify business tables, and never execute actions.
"""
from uuid import uuid4

from sqlalchemy import Connection, text

from contracts.events import (
    CompetitiveRecommendationCreatedPayload,
    EventEnvelope,
    InventoryReceiptRecordedPayload,
    InventoryReservationChangedPayload,
    InventorySnapshotCreatedPayload,
)
from infra.events.consumer import ConsumerFn, PermanentConsumerError
from infra.events.subscriptions import register_subscription

COMMERCIAL_PROJECTION_CONSUMER = "commercial.recommendation_projection.v1"
INVENTORY_PROJECTION_CONSUMER = "inventory.evidence_projection.v1"


def project_recommendation(conn: Connection, envelope: EventEnvelope) -> str:
    p = envelope.payload
    if not isinstance(p, CompetitiveRecommendationCreatedPayload):
        raise PermanentConsumerError(f"unexpected payload type {type(p).__name__}")
    pid = uuid4()
    conn.execute(text("""
        INSERT INTO events.recommendation_projection (
            projection_id, event_id, consumer_id, recommendation_id,
            sku, recommended_option, evidence_fingerprint, content_checksum
        ) VALUES (
            :pid, :eid, :cid, :rid,
            :sku, :opt, :ev_fp, :chk
        )
        ON CONFLICT (event_id) DO NOTHING
    """), {
        "pid": pid,
        "eid": envelope.event_id,
        "cid": COMMERCIAL_PROJECTION_CONSUMER,
        "rid": p.recommendation_id,
        "sku": p.sku,
        "opt": p.action,
        "ev_fp": p.recommendation_evidence_fingerprint,
        "chk": p.content_checksum,
    })
    return f"rec_proj:{envelope.event_id}"


def project_inventory_evidence(conn: Connection, envelope: EventEnvelope) -> str:
    p = envelope.payload
    if isinstance(p, InventorySnapshotCreatedPayload):
        source_id, sku, loc = p.snapshot_id, p.sku, p.location_id
    elif isinstance(p, InventoryReceiptRecordedPayload):
        source_id, sku, loc = str(p.movement_id), p.sku, p.destination_location_id
    elif isinstance(p, InventoryReservationChangedPayload):
        source_id, sku, loc = str(p.reservation_id), p.sku, p.location_id
    else:
        raise PermanentConsumerError(f"unexpected inventory payload type {type(p).__name__}")

    pid = uuid4()
    conn.execute(text("""
        INSERT INTO events.inventory_evidence_projection (
            projection_id, event_id, consumer_id, event_type, source_entity_id,
            sku, location_id, world_version, scenario_id, occurred_at, available_at
        ) VALUES (
            :pid, :eid, :cid, :et, :sid,
            :sku, :loc, :wv, :sc, :occ, :av
        )
        ON CONFLICT (event_id) DO NOTHING
    """), {
        "pid": pid,
        "eid": envelope.event_id,
        "cid": INVENTORY_PROJECTION_CONSUMER,
        "et": envelope.event_type,
        "sid": source_id,
        "sku": sku,
        "loc": loc,
        "wv": envelope.world_version,
        "sc": envelope.scenario_id,
        "occ": envelope.occurred_at,
        "av": envelope.available_at,
    })
    return f"inv_proj:{envelope.event_id}"


REFERENCE_HANDLERS: dict[str, ConsumerFn] = {
    COMMERCIAL_PROJECTION_CONSUMER: project_recommendation,
    INVENTORY_PROJECTION_CONSUMER: project_inventory_evidence,
}


def register_reference_subscriptions(conn: Connection) -> None:
    """Explicit opt-in bootstrap for reference consumers (never called automatically on prod DBs)."""
    register_subscription(
        conn,
        consumer_id=COMMERCIAL_PROJECTION_CONSUMER,
        event_type="competitive.recommendation.created.v1",
        description="Reference read-model projection for competitive recommendations",
    )
    for et in (
        "inventory.snapshot.created.v1",
        "inventory.receipt.recorded.v1",
        "inventory.reservation.changed.v1",
    ):
        register_subscription(
            conn,
            consumer_id=INVENTORY_PROJECTION_CONSUMER,
            event_type=et,
            description=f"Reference read-model projection for {et}",
        )
