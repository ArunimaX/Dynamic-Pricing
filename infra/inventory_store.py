"""SQLAlchemy Core persistence layer for Phase 2A / 2A-A1 inventory tables.

Guarantees:
- Sorted per-SKU advisory locks matching `api/repo.decide()`, `agents/competitive/store.save()`,
  and `mockworld/load.load()` so concurrent writes serialize safely without deadlocks.
- Exact duplicate replays skip safely; **conflicting** replays raise `IdempotencyConflictError`
  across ALL operations (movements, reservations, shipments, ETA revisions, receipts,
  snapshots, and reconciliations), rolling back the entire transaction atomically.
- `insert_shipments()` writes an immutable initial `inventory.inbound_eta_revision` (`is_initial=True`)
  and validates creation replays against that immutable row rather than mutable summary state.
- `record_inbound_receipt()` never treats an unlinked movement as a valid receipt replay.
- `load_inventory_evidence()` supports strict `world_version` filtering and includes counterparty
  transfer movements affecting `location_id` so conservation stays exact after reload.
- Never imports `mockworld`.
"""
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import Connection, Engine, text

from contracts.events import (
    EventEnvelope,
    InventoryReceiptRecordedPayload,
    InventoryReservationChangedPayload,
    InventorySnapshotCreatedPayload,
)
from infra.events import publish_event

from contracts.inventory import (
    InboundEtaRevision,
    InboundReceiptLink,
    InboundShipment,
    InboundStatus,
    InventoryLocation,
    InventoryReconciliationResult,
    InventorySnapshot,
    ReservationStatus,
    StockMovement,
    StockReservation,
    TransferLane,
)
from engines.inventory import deterministic_uuid


class IdempotencyConflictError(RuntimeError):
    """Raised when an existing idempotency key is replayed with conflicting payload fields."""


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def lock_skus(conn: Connection, skus: Sequence[str]) -> None:
    """Acquire shared per-SKU advisory locks in sorted order."""
    for sku in sorted({str(s) for s in skus}):
        conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"national_price_sku:{sku}"},
        )


def upsert_locations(conn: Connection, locations: Sequence[InventoryLocation]) -> int:
    sql = text("""
        INSERT INTO inventory.location
          (location_id, name, location_type, region, store_id, is_active, source, world_version, scenario_id)
        VALUES
          (:location_id, :name, :location_type, :region, :store_id, :is_active, :source, :world_version, :scenario_id)
        ON CONFLICT (location_id) DO NOTHING
        RETURNING location_id
    """)
    inserted = 0
    for loc in locations:
        row = conn.execute(sql, {
            "location_id": loc.location_id,
            "name": loc.name,
            "location_type": str(loc.location_type),
            "region": loc.region,
            "store_id": loc.store_id,
            "is_active": loc.is_active,
            "source": loc.source,
            "world_version": loc.world_version,
            "scenario_id": loc.scenario_id,
        }).scalar()
        if row is not None:
            inserted += 1
    return inserted


def upsert_transfer_lanes(conn: Connection, lanes: Sequence[TransferLane]) -> int:
    sql = text("""
        INSERT INTO inventory.transfer_lane
          (lane_id, origin_location_id, destination_location_id, lead_time_days, max_capacity_units,
           case_pack_units, unit_transfer_cost, currency, is_active, is_assumption, assumption_note,
           source, world_version, scenario_id)
        VALUES
          (:lane_id, :origin_location_id, :destination_location_id, :lead_time_days, :max_capacity_units,
           :case_pack_units, :unit_transfer_cost, :currency, :is_active, :is_assumption, :assumption_note,
           :source, :world_version, :scenario_id)
        ON CONFLICT (lane_id) DO NOTHING
        RETURNING lane_id
    """)
    inserted = 0
    for lane in lanes:
        row = conn.execute(sql, {
            "lane_id": lane.lane_id,
            "origin_location_id": lane.origin_location_id,
            "destination_location_id": lane.destination_location_id,
            "lead_time_days": lane.lead_time_days,
            "max_capacity_units": lane.max_capacity_units,
            "case_pack_units": lane.case_pack_units,
            "unit_transfer_cost": lane.unit_transfer_cost,
            "currency": lane.currency,
            "is_active": lane.is_active,
            "is_assumption": lane.is_assumption,
            "assumption_note": lane.assumption_note,
            "source": lane.source,
            "world_version": lane.world_version,
            "scenario_id": lane.scenario_id,
        }).scalar()
        if row is not None:
            inserted += 1
    return inserted


def _verify_movement_matches(conn: Connection, m: StockMovement) -> None:
    existing = conn.execute(
        text("""
            SELECT sku, location_id, business_date, event_time, available_at, movement_type,
                   quantity, source_ref, evidence_origin, transfer_ref, reverses_movement_id,
                   source_system, world_version, scenario_id
            FROM inventory.stock_movement
            WHERE idempotency_key = :ik
        """),
        {"ik": m.idempotency_key},
    ).mappings().one()
    expected = {
        "sku": m.sku,
        "location_id": m.location_id,
        "business_date": m.business_date,
        "event_time": _utc(m.event_time),
        "available_at": _utc(m.available_at),
        "movement_type": str(m.movement_type),
        "quantity": m.quantity,
        "source_ref": m.source_ref,
        "evidence_origin": str(m.evidence_origin),
        "transfer_ref": m.transfer_ref,
        "reverses_movement_id": m.reverses_movement_id,
        "source_system": m.source_system,
        "world_version": m.world_version,
        "scenario_id": m.scenario_id,
    }
    actual = {
        **dict(existing),
        "event_time": _utc(existing["event_time"]),
        "available_at": _utc(existing["available_at"]),
    }
    if actual != expected:
        diffs = sorted(k for k in expected if actual[k] != expected[k])
        raise IdempotencyConflictError(
            f"conflicting replay for movement idempotency_key={m.idempotency_key!r} on field(s): {diffs}"
        )


def append_movements(conn: Connection, movements: Sequence[StockMovement]) -> dict[str, int]:
    """Append movements idempotently inside the caller's transaction under per-SKU locks."""
    lock_skus(conn, [m.sku for m in movements])
    sql = text("""
        INSERT INTO inventory.stock_movement
          (movement_id, idempotency_key, sku, location_id, business_date, event_time, available_at,
           movement_type, quantity, source_ref, evidence_origin, transfer_ref, reverses_movement_id,
           note, source_system, world_version, scenario_id)
        VALUES
          (:movement_id, :idempotency_key, :sku, :location_id, :business_date, :event_time, :available_at,
           :movement_type, :quantity, :source_ref, :evidence_origin, :transfer_ref, :reverses_movement_id,
           :note, :source_system, :world_version, :scenario_id)
        ON CONFLICT (idempotency_key) DO NOTHING
        RETURNING movement_id
    """)
    inserted = 0
    skipped = 0
    for m in sorted(movements, key=lambda x: (x.sku, x.location_id, x.event_time, str(x.movement_id))):
        row = conn.execute(sql, {
            "movement_id": m.movement_id,
            "idempotency_key": m.idempotency_key,
            "sku": m.sku,
            "location_id": m.location_id,
            "business_date": m.business_date,
            "event_time": m.event_time,
            "available_at": m.available_at,
            "movement_type": str(m.movement_type),
            "quantity": m.quantity,
            "source_ref": m.source_ref,
            "evidence_origin": str(m.evidence_origin),
            "transfer_ref": m.transfer_ref,
            "reverses_movement_id": m.reverses_movement_id,
            "note": m.note,
            "source_system": m.source_system,
            "world_version": m.world_version,
            "scenario_id": m.scenario_id,
        }).scalar()
        if row is not None:
            inserted += 1
        else:
            _verify_movement_matches(conn, m)
            skipped += 1
    return {"inserted": inserted, "skipped": skipped}


def _verify_reservation_matches(conn: Connection, r: StockReservation) -> None:
    existing = conn.execute(
        text("""
            SELECT sku, location_id, quantity, created_at, available_at, expires_at,
                   purpose, source_ref, source_system, world_version, scenario_id
            FROM inventory.reservation
            WHERE idempotency_key = :ik
        """),
        {"ik": r.idempotency_key},
    ).mappings().one()
    expected = {
        "sku": r.sku,
        "location_id": r.location_id,
        "quantity": r.quantity,
        "created_at": _utc(r.created_at),
        "available_at": _utc(r.available_at),
        "expires_at": _utc(r.expires_at),
        "purpose": r.purpose,
        "source_ref": r.source_ref,
        "source_system": r.source_system,
        "world_version": r.world_version,
        "scenario_id": r.scenario_id,
    }
    actual = {
        **dict(existing),
        "created_at": _utc(existing["created_at"]),
        "available_at": _utc(existing["available_at"]),
        "expires_at": _utc(existing["expires_at"]),
    }
    if actual != expected:
        diffs = sorted(k for k in expected if actual[k] != expected[k])
        raise IdempotencyConflictError(
            f"conflicting replay for reservation idempotency_key={r.idempotency_key!r} on field(s): {diffs}"
        )


def insert_reservations(conn: Connection, reservations: Sequence[StockReservation]) -> dict[str, int]:
    """Insert reservations idempotently under per-SKU locks."""
    lock_skus(conn, [r.sku for r in reservations])
    sql = text("""
        INSERT INTO inventory.reservation
          (reservation_id, idempotency_key, sku, location_id, quantity, created_at, available_at,
           expires_at, released_at, released_available_at, consumed_at, consumed_available_at,
           purpose, source_ref, status, source_system, world_version, scenario_id)
        VALUES
          (:reservation_id, :idempotency_key, :sku, :location_id, :quantity, :created_at, :available_at,
           :expires_at, :released_at, :released_available_at, :consumed_at, :consumed_available_at,
           :purpose, :source_ref, :status, :source_system, :world_version, :scenario_id)
        ON CONFLICT (idempotency_key) DO NOTHING
        RETURNING reservation_id
    """)
    inserted = skipped = 0
    for r in reservations:
        row = conn.execute(sql, {
            "reservation_id": r.reservation_id,
            "idempotency_key": r.idempotency_key,
            "sku": r.sku,
            "location_id": r.location_id,
            "quantity": r.quantity,
            "created_at": r.created_at,
            "available_at": r.available_at,
            "expires_at": r.expires_at,
            "released_at": r.released_at,
            "released_available_at": r.released_available_at,
            "consumed_at": r.consumed_at,
            "consumed_available_at": r.consumed_available_at,
            "purpose": r.purpose,
            "source_ref": r.source_ref,
            "status": str(r.status),
            "source_system": r.source_system,
            "world_version": r.world_version,
            "scenario_id": r.scenario_id,
        }).scalar()
        if row is not None:
            publish_event(conn, EventEnvelope(
                event_id=uuid5(NAMESPACE_URL, f"uc4:inv:res:{r.reservation_id}:CREATE:{r.status}"),
                event_type="inventory.reservation.changed.v1",
                producer="service:inventory",
                aggregate_type="reservation",
                aggregate_id=str(r.reservation_id),
                occurred_at=r.created_at,
                available_at=r.available_at,
                correlation_id=r.reservation_id,
                idempotency_key=f"res:{r.reservation_id}:CREATE:{r.status}",
                world_version=r.world_version,
                scenario_id=r.scenario_id,
                scope_key=f"sku={r.sku}|loc={r.location_id}",
                payload=InventoryReservationChangedPayload(
                    reservation_id=r.reservation_id,
                    sku=r.sku,
                    location_id=r.location_id,
                    quantity=r.quantity,
                    previous_status=None,
                    new_status=str(r.status),  # type: ignore[arg-type]
                    source_ref=r.source_ref,
                ),
            ))
            inserted += 1
        else:
            _verify_reservation_matches(conn, r)
            skipped += 1
    return {"inserted": inserted, "skipped": skipped}


def transition_reservation(
    conn: Connection,
    reservation_id: UUID,
    new_status: ReservationStatus,
    *,
    event_at: datetime,
    available_at: datetime | None = None,
) -> None:
    """Transition an ACTIVE reservation to RELEASED, CONSUMED, or EXPIRED atomically with event."""
    if new_status not in (ReservationStatus.RELEASED, ReservationStatus.CONSUMED, ReservationStatus.EXPIRED):
        raise ValueError(f"cannot transition reservation to {new_status}")
    avail = available_at or event_at
    # Use the same lock order as approval: SKU first, then the mutable row.
    sku = conn.execute(text(
        "SELECT sku FROM inventory.reservation WHERE reservation_id = :rid"
    ), {"rid": reservation_id}).scalar_one_or_none()
    if sku is not None:
        lock_skus(conn, [sku])

    cur = conn.execute(
        text("""
            SELECT status, sku, location_id, quantity, source_ref, world_version, scenario_id
            FROM inventory.reservation
            WHERE reservation_id = :rid
            FOR UPDATE
        """),
        {"rid": reservation_id},
    ).mappings().first()
    if cur is None:
        raise LookupError(f"reservation {reservation_id} not found")
    prev_status = str(cur["status"])
    if prev_status == str(new_status):
        return

    if new_status == ReservationStatus.RELEASED:
        conn.execute(
            text("""
                UPDATE inventory.reservation
                SET status = 'RELEASED', released_at = :ev, released_available_at = :av
                WHERE reservation_id = :rid
            """),
            {"rid": reservation_id, "ev": event_at, "av": avail},
        )
    elif new_status == ReservationStatus.CONSUMED:
        conn.execute(
            text("""
                UPDATE inventory.reservation
                SET status = 'CONSUMED', consumed_at = :ev, consumed_available_at = :av
                WHERE reservation_id = :rid
            """),
            {"rid": reservation_id, "ev": event_at, "av": avail},
        )
    elif new_status == ReservationStatus.EXPIRED:
        conn.execute(
            text("UPDATE inventory.reservation SET status = 'EXPIRED' WHERE reservation_id = :rid"),
            {"rid": reservation_id},
        )

    publish_event(conn, EventEnvelope(
        event_id=uuid5(NAMESPACE_URL, f"uc4:inv:res:{reservation_id}:{prev_status}:{new_status}"),
        event_type="inventory.reservation.changed.v1",
        producer="service:inventory",
        aggregate_type="reservation",
        aggregate_id=str(reservation_id),
        occurred_at=event_at,
        available_at=avail,
        correlation_id=reservation_id,
        idempotency_key=f"res:{reservation_id}:{prev_status}:{new_status}",
        world_version=cur["world_version"],
        scenario_id=cur["scenario_id"],
        scope_key=f"sku={cur['sku']}|loc={cur['location_id']}",
        payload=InventoryReservationChangedPayload(
            reservation_id=reservation_id,
            sku=cur["sku"],
            location_id=cur["location_id"],
            quantity=int(cur["quantity"]),
            previous_status=prev_status,
            new_status=str(new_status),  # type: ignore[arg-type]
            source_ref=cur["source_ref"],
        ),
    ))


def append_eta_revision(conn: Connection, rev: InboundEtaRevision) -> bool:
    """Append an immutable ETA revision idempotently; raise on conflicting payload."""
    ship_sku = conn.execute(
        text("SELECT sku FROM inventory.inbound_shipment WHERE shipment_id = :sid"),
        {"sid": rev.shipment_id},
    ).scalar()
    if ship_sku is not None:
        lock_skus(conn, [str(ship_sku)])
    row = conn.execute(
        text("""
            INSERT INTO inventory.inbound_eta_revision
              (revision_id, shipment_id, expected_arrival, expected_qty, received_qty,
               status, effective_at, available_at, reason, source_ref, is_initial, revision_kind)
            VALUES
              (:revision_id, :shipment_id, :expected_arrival, :expected_qty, :received_qty,
               :status, :effective_at, :available_at, :reason, :source_ref, :is_initial, :revision_kind)
            ON CONFLICT (revision_id) DO NOTHING
            RETURNING revision_id
        """),
        {
            "revision_id": rev.revision_id,
            "shipment_id": rev.shipment_id,
            "expected_arrival": rev.expected_arrival,
            "expected_qty": rev.expected_qty,
            "received_qty": rev.received_qty,
            "status": str(rev.status),
            "effective_at": rev.effective_at,
            "available_at": rev.available_at,
            "reason": rev.reason,
            "source_ref": rev.source_ref,
            "is_initial": rev.is_initial,
            "revision_kind": rev.revision_kind,
        },
    ).scalar()
    if row is not None:
        return True
    existing = conn.execute(
        text("""
            SELECT shipment_id, expected_arrival, expected_qty, received_qty,
                   status, effective_at, available_at, reason, source_ref, is_initial, revision_kind
            FROM inventory.inbound_eta_revision
            WHERE revision_id = :rid
        """),
        {"rid": rev.revision_id},
    ).mappings().one()
    expected = {
        "shipment_id": rev.shipment_id,
        "expected_arrival": _utc(rev.expected_arrival),
        "expected_qty": rev.expected_qty,
        "received_qty": rev.received_qty,
        "status": str(rev.status),
        "effective_at": _utc(rev.effective_at),
        "available_at": _utc(rev.available_at),
        "reason": rev.reason,
        "source_ref": rev.source_ref,
        "is_initial": rev.is_initial,
        "revision_kind": rev.revision_kind,
    }
    actual = {
        **dict(existing),
        "expected_arrival": _utc(existing["expected_arrival"]),
        "effective_at": _utc(existing["effective_at"]),
        "available_at": _utc(existing["available_at"]),
    }
    if actual != expected:
        diffs = sorted(k for k in expected if actual[k] != expected[k])
        raise IdempotencyConflictError(
            f"conflicting replay for eta_revision revision_id={rev.revision_id} on field(s): {diffs}"
        )
    return False


def _verify_shipment_matches_initial(conn: Connection, s: InboundShipment) -> None:
    """Validate shipment creation replay against IMMUTABLE initial revision (never mutated summary row)."""
    sh = conn.execute(
        text("""
            SELECT shipment_id, sku, destination_location_id, origin_location_id, ordered_qty,
                   ordered_at, available_at, source_ref, source_system, world_version, scenario_id,
                   expected_qty, expected_arrival, status
            FROM inventory.inbound_shipment
            WHERE idempotency_key = :ik
        """),
        {"ik": s.idempotency_key},
    ).mappings().one()
    init_rev = conn.execute(
        text("""
            SELECT expected_qty, expected_arrival, status, received_qty
            FROM inventory.inbound_eta_revision
            WHERE shipment_id = :sid AND is_initial = true
        """),
        {"sid": sh["shipment_id"]},
    ).mappings().first()

    base_expected = {
        "shipment_id": s.shipment_id,
        "sku": s.sku,
        "destination_location_id": s.destination_location_id,
        "origin_location_id": s.origin_location_id,
        "ordered_qty": s.ordered_qty,
        "ordered_at": _utc(s.ordered_at),
        "available_at": _utc(s.available_at),
        "source_ref": s.source_ref,
        "source_system": s.source_system,
        "world_version": s.world_version,
        "scenario_id": s.scenario_id,
    }
    base_actual = {
        k: (_utc(sh[k]) if k in ("ordered_at", "available_at") else sh[k])
        for k in base_expected
    }
    if init_rev is not None:
        base_expected["expected_qty"] = s.expected_qty
        base_expected["expected_arrival"] = _utc(s.expected_arrival)
        base_expected["status"] = str(s.status)
        base_actual["expected_qty"] = init_rev["expected_qty"]
        base_actual["expected_arrival"] = _utc(init_rev["expected_arrival"])
        base_actual["status"] = init_rev["status"]
    else:
        base_expected["expected_qty"] = s.expected_qty
        base_expected["expected_arrival"] = _utc(s.expected_arrival)
        base_expected["status"] = str(s.status)
        base_actual["expected_qty"] = sh["expected_qty"]
        base_actual["expected_arrival"] = _utc(sh["expected_arrival"])
        base_actual["status"] = sh["status"]

    if base_actual != base_expected:
        diffs = sorted(k for k in base_expected if base_actual[k] != base_expected[k])
        raise IdempotencyConflictError(
            f"conflicting replay for shipment idempotency_key={s.idempotency_key!r} on field(s): {diffs}"
        )


def insert_shipments(conn: Connection, shipments: Sequence[InboundShipment]) -> dict[str, int]:
    """Insert shipments along with their immutable initial ETA revision (`is_initial=True`)."""
    lock_skus(conn, [s.sku for s in shipments])
    sql = text("""
        INSERT INTO inventory.inbound_shipment
          (shipment_id, idempotency_key, sku, destination_location_id, origin_location_id,
           ordered_qty, expected_qty, received_qty, ordered_at, expected_arrival, actual_arrival,
           available_at, status, source_ref, source_system, world_version, scenario_id)
        VALUES
          (:shipment_id, :idempotency_key, :sku, :destination_location_id, :origin_location_id,
           :ordered_qty, :expected_qty, :received_qty, :ordered_at, :expected_arrival, :actual_arrival,
           :available_at, :status, :source_ref, :source_system, :world_version, :scenario_id)
        ON CONFLICT (idempotency_key) DO NOTHING
        RETURNING shipment_id
    """)
    inserted = skipped = 0
    for s in shipments:
        row = conn.execute(sql, {
            "shipment_id": s.shipment_id,
            "idempotency_key": s.idempotency_key,
            "sku": s.sku,
            "destination_location_id": s.destination_location_id,
            "origin_location_id": s.origin_location_id,
            "ordered_qty": s.ordered_qty,
            "expected_qty": s.expected_qty,
            "received_qty": s.received_qty,
            "ordered_at": s.ordered_at,
            "expected_arrival": s.expected_arrival,
            "actual_arrival": s.actual_arrival,
            "available_at": s.available_at,
            "status": str(s.status),
            "source_ref": s.source_ref,
            "source_system": s.source_system,
            "world_version": s.world_version,
            "scenario_id": s.scenario_id,
        }).scalar()
        if row is not None:
            append_eta_revision(
                conn,
                InboundEtaRevision(
                    revision_id=deterministic_uuid("etarev-init", s.shipment_id, s.idempotency_key),
                    shipment_id=s.shipment_id,
                    expected_arrival=s.expected_arrival,
                    expected_qty=s.expected_qty,
                    received_qty=s.received_qty,
                    status=s.status,
                    effective_at=s.ordered_at,
                    available_at=s.available_at,
                    reason="initial immutable shipment state",
                    source_ref=s.source_ref,
                    is_initial=True,
                    revision_kind="PLANNING",
                ),
            )
            inserted += 1
        else:
            _verify_shipment_matches_initial(conn, s)
            skipped += 1
    return {"inserted": inserted, "skipped": skipped}


def record_inbound_receipt(
    conn: Connection,
    *,
    shipment_id: UUID,
    movement: StockMovement,
    eta_revision_id: UUID,
) -> int:
    """Atomically append receipt movement, link it to shipment (no double-count),
    update shipment received_qty/status, and append a point-in-time ETA revision.

    An existing stock movement without a matching `inbound_receipt_link` raises
    `IdempotencyConflictError` instead of being treated as a valid replay.
    """
    lock_skus(conn, [movement.sku])
    sh = conn.execute(
        text("SELECT * FROM inventory.inbound_shipment WHERE shipment_id = :id FOR UPDATE"),
        {"id": shipment_id},
    ).mappings().first()
    if sh is None:
        raise LookupError(f"shipment {shipment_id} not found")

    res = append_movements(conn, [movement])
    if res["inserted"] == 0:
        link = conn.execute(
            text("""
                SELECT l.shipment_id, l.movement_id, l.received_qty, l.eta_revision_id
                FROM inventory.inbound_receipt_link l
                JOIN inventory.stock_movement m ON m.movement_id = l.movement_id
                WHERE m.idempotency_key = :ik
            """),
            {"ik": movement.idempotency_key},
        ).mappings().first()
        if link is None:
            raise IdempotencyConflictError(
                f"movement {movement.idempotency_key!r} already exists without a valid inbound_receipt_link"
            )
        if (
            link["shipment_id"] != shipment_id
            or int(link["received_qty"]) != movement.quantity
            or (link["eta_revision_id"] is not None and link["eta_revision_id"] != eta_revision_id)
        ):
            raise IdempotencyConflictError(
                f"receipt movement {movement.idempotency_key!r} conflicts with existing link "
                f"(shipment={link['shipment_id']}, qty={link['received_qty']}, eta_rev={link['eta_revision_id']})"
            )
        return int(sh["received_qty"])

    # Read authoritative planning ETA/expected_qty (never overwrite from stale mutable shipment row!)
    plan_row = conn.execute(
        text("""
            SELECT expected_arrival, expected_qty
            FROM inventory.inbound_eta_revision
            WHERE shipment_id = :sid AND revision_kind = 'PLANNING'
            ORDER BY available_at DESC, effective_at DESC, is_initial ASC, revision_id DESC
            LIMIT 1
        """),
        {"sid": shipment_id},
    ).mappings().first()
    plan_eta = plan_row["expected_arrival"] if plan_row is not None else sh["expected_arrival"]
    plan_exp_qty = int(plan_row["expected_qty"]) if plan_row is not None else int(sh["expected_qty"])

    new_total_preview = int(conn.execute(
        text("SELECT COALESCE(SUM(received_qty), 0) FROM inventory.inbound_receipt_link WHERE shipment_id = :sid"),
        {"sid": shipment_id},
    ).scalar() or 0) + movement.quantity
    new_status = InboundStatus.RECEIVED if new_total_preview >= plan_exp_qty else InboundStatus.PARTIALLY_RECEIVED
    actual_arr = movement.event_time if new_status == InboundStatus.RECEIVED else sh["actual_arrival"]

    # Insert revision FIRST with revision_kind='RECEIPT' so FK is satisfied and planning state stays isolated
    append_eta_revision(
        conn,
        InboundEtaRevision(
            revision_id=eta_revision_id,
            shipment_id=shipment_id,
            expected_arrival=plan_eta,
            expected_qty=plan_exp_qty,
            received_qty=new_total_preview,
            status=new_status,
            effective_at=movement.event_time,
            available_at=movement.available_at,
            reason=f"receipt linked: {movement.source_ref}",
            source_ref=movement.source_ref,
            is_initial=False,
            revision_kind="RECEIPT",
        ),
    )
    conn.execute(
        text("""
            INSERT INTO inventory.inbound_receipt_link (shipment_id, movement_id, received_qty, eta_revision_id)
            VALUES (:sid, :mid, :qty, :rid)
        """),
        {"sid": shipment_id, "mid": movement.movement_id, "qty": movement.quantity, "rid": eta_revision_id},
    )
    new_total = int(conn.execute(
        text("SELECT COALESCE(SUM(received_qty), 0) FROM inventory.inbound_receipt_link WHERE shipment_id = :sid"),
        {"sid": shipment_id},
    ).scalar() or 0)
    conn.execute(
        text("""
            UPDATE inventory.inbound_shipment
            SET received_qty = :total, status = :status, actual_arrival = :arr
            WHERE shipment_id = :sid
        """),
        {"sid": shipment_id, "total": new_total, "status": str(new_status), "arr": actual_arr},
    )
    publish_event(conn, EventEnvelope(
        event_id=uuid5(NAMESPACE_URL, f"uc4:inv:rcpt:{movement.movement_id}"),
        event_type="inventory.receipt.recorded.v1",
        producer="service:inventory",
        aggregate_type="shipment",
        aggregate_id=str(shipment_id),
        occurred_at=movement.event_time,
        available_at=movement.available_at,
        correlation_id=shipment_id,
        idempotency_key=f"rcpt:{movement.movement_id}",
        world_version=movement.world_version,
        scenario_id=movement.scenario_id,
        scope_key=f"sku={movement.sku}|loc={movement.location_id}",
        payload=InventoryReceiptRecordedPayload(
            shipment_id=shipment_id,
            movement_id=movement.movement_id,
            eta_revision_id=eta_revision_id,
            sku=movement.sku,
            destination_location_id=movement.location_id,
            received_qty=movement.quantity,
            source_ref=movement.source_ref,
        ),
    ))
    return new_total


def persist_snapshot(conn: Connection, snap: InventorySnapshot) -> bool:
    """Persist an immutable snapshot idempotently; verify ALL canonical fields on conflict."""
    issues_json = json.dumps([i.model_dump(mode="json") for i in snap.quality_issues], sort_keys=True)
    inbound_json = json.dumps(snap.confirmed_inbound_by_horizon, sort_keys=True)
    row = conn.execute(
        text("""
            INSERT INTO inventory.snapshot
              (snapshot_id, sku, location_id, scenario_id, business_cutoff, knowledge_cutoff,
               physical_stock, reserved_stock, unavailable_stock, safety_stock,
               in_transit_out_qty, in_transit_in_qty, raw_atp, usable_atp, commercially_available,
               confirmed_inbound_by_horizon, data_quality_status, quality_issues,
               evidence_fingerprint, calculation_version, source_system, world_version)
            VALUES
              (:snapshot_id, :sku, :location_id, :scenario_id, :business_cutoff, :knowledge_cutoff,
               :physical_stock, :reserved_stock, :unavailable_stock, :safety_stock,
               :in_transit_out_qty, :in_transit_in_qty, :raw_atp, :usable_atp, :commercially_available,
               CAST(:inbound AS jsonb), :dq_status, CAST(:issues AS jsonb),
               :fp, :calc_ver, :source_system, :world_version)
            ON CONFLICT (sku, location_id, scenario_id, business_cutoff, knowledge_cutoff,
                         evidence_fingerprint, calculation_version)
            DO NOTHING
            RETURNING snapshot_id
        """),
        {
            "snapshot_id": snap.snapshot_id,
            "sku": snap.sku,
            "location_id": snap.location_id,
            "scenario_id": snap.scenario_id,
            "business_cutoff": snap.business_cutoff,
            "knowledge_cutoff": snap.knowledge_cutoff,
            "physical_stock": snap.physical_stock,
            "reserved_stock": snap.reserved_stock,
            "unavailable_stock": snap.unavailable_stock,
            "safety_stock": snap.safety_stock,
            "in_transit_out_qty": snap.in_transit_out_qty,
            "in_transit_in_qty": snap.in_transit_in_qty,
            "raw_atp": snap.raw_atp,
            "usable_atp": snap.usable_atp,
            "commercially_available": snap.commercially_available,
            "inbound": inbound_json,
            "dq_status": str(snap.data_quality_status),
            "issues": issues_json,
            "fp": snap.evidence_fingerprint,
            "calc_ver": snap.calculation_version,
            "source_system": snap.source_system,
            "world_version": snap.world_version,
        },
    ).scalar()
    if row is not None:
        publish_event(conn, EventEnvelope(
            event_id=uuid5(NAMESPACE_URL, f"uc4:inv:snap:{snap.snapshot_id}"),
            event_type="inventory.snapshot.created.v1",
            producer="engine:inventory",
            aggregate_type="inventory_snapshot",
            aggregate_id=f"{snap.sku}@{snap.location_id}",
            occurred_at=snap.business_cutoff,
            available_at=snap.knowledge_cutoff,
            correlation_id=uuid5(NAMESPACE_URL, f"uc4:inv:snap-corr:{snap.snapshot_id}"),
            idempotency_key=f"snap:{snap.snapshot_id}",
            world_version=snap.world_version,
            scenario_id=snap.scenario_id,
            scope_key=f"sku={snap.sku}|loc={snap.location_id}",
            evidence_fingerprint=snap.evidence_fingerprint,
            payload=InventorySnapshotCreatedPayload(
                snapshot_id=str(snap.snapshot_id),
                sku=snap.sku,
                location_id=snap.location_id,
                physical_stock=snap.physical_stock,
                reserved_stock=snap.reserved_stock,
                commercially_available=snap.commercially_available,
                dq_status=str(snap.data_quality_status),  # type: ignore[arg-type]
                calculation_version=snap.calculation_version,
                evidence_fingerprint=snap.evidence_fingerprint,
            ),
        ))
        return True
    existing = conn.execute(
        text("""
            SELECT snapshot_id, physical_stock, reserved_stock, unavailable_stock, safety_stock,
                   in_transit_out_qty, in_transit_in_qty, raw_atp, usable_atp, commercially_available,
                   confirmed_inbound_by_horizon, data_quality_status, quality_issues,
                   source_system, world_version, calculation_version, evidence_fingerprint
            FROM inventory.snapshot
            WHERE sku = :sku AND location_id = :loc AND scenario_id = :sc
              AND business_cutoff = :bc AND knowledge_cutoff = :kc
              AND evidence_fingerprint = :fp AND calculation_version = :cv
        """),
        {
            "sku": snap.sku, "loc": snap.location_id, "sc": snap.scenario_id,
            "bc": snap.business_cutoff, "kc": snap.knowledge_cutoff,
            "fp": snap.evidence_fingerprint, "cv": snap.calculation_version,
        },
    ).mappings().one()
    expected = {
        "snapshot_id": snap.snapshot_id,
        "physical_stock": snap.physical_stock,
        "reserved_stock": snap.reserved_stock,
        "unavailable_stock": snap.unavailable_stock,
        "safety_stock": snap.safety_stock,
        "in_transit_out_qty": snap.in_transit_out_qty,
        "in_transit_in_qty": snap.in_transit_in_qty,
        "raw_atp": snap.raw_atp,
        "usable_atp": snap.usable_atp,
        "commercially_available": snap.commercially_available,
        "confirmed_inbound_by_horizon": json.loads(inbound_json),
        "data_quality_status": str(snap.data_quality_status),
        "quality_issues": json.loads(issues_json),
        "source_system": snap.source_system,
        "world_version": snap.world_version,
        "calculation_version": snap.calculation_version,
        "evidence_fingerprint": snap.evidence_fingerprint,
    }
    actual = dict(existing)
    if actual != expected:
        diffs = sorted(k for k in expected if actual[k] != expected[k])
        raise IdempotencyConflictError(
            f"conflicting snapshot values for fingerprint={snap.evidence_fingerprint!r} on field(s): {diffs}"
        )
    return False


def persist_reconciliations(conn: Connection, rows: Sequence[InventoryReconciliationResult]) -> dict[str, int]:
    """Persist reconciliations idempotently; raise `IdempotencyConflictError` on conflicting replay."""
    sql = text("""
        INSERT INTO inventory.reconciliation
          (reconciliation_id, sku, location_id, scenario_id, business_date, knowledge_cutoff,
           expected_stock, observed_stock, difference, status, reason, evidence_fingerprint, world_version)
        VALUES
          (:reconciliation_id, :sku, :location_id, :scenario_id, :business_date, :knowledge_cutoff,
           :expected_stock, :observed_stock, :difference, :status, :reason, :evidence_fingerprint, :world_version)
        ON CONFLICT (sku, location_id, scenario_id, business_date, knowledge_cutoff, evidence_fingerprint)
        DO NOTHING
        RETURNING reconciliation_id
    """)
    inserted = skipped = 0
    for r in rows:
        out = conn.execute(sql, {
            "reconciliation_id": r.reconciliation_id,
            "sku": r.sku,
            "location_id": r.location_id,
            "scenario_id": r.scenario_id,
            "business_date": r.business_date,
            "knowledge_cutoff": r.knowledge_cutoff,
            "expected_stock": r.expected_stock,
            "observed_stock": r.observed_stock,
            "difference": r.difference,
            "status": str(r.status),
            "reason": r.reason,
            "evidence_fingerprint": r.evidence_fingerprint,
            "world_version": r.world_version,
        }).scalar()
        if out is not None:
            inserted += 1
        else:
            existing = conn.execute(
                text("""
                    SELECT reconciliation_id, expected_stock, observed_stock, difference,
                           status, reason, world_version
                    FROM inventory.reconciliation
                    WHERE sku = :sku AND location_id = :loc AND scenario_id = :sc
                      AND business_date = :bd AND knowledge_cutoff = :kc
                      AND evidence_fingerprint = :fp
                """),
                {
                    "sku": r.sku, "loc": r.location_id, "sc": r.scenario_id,
                    "bd": r.business_date, "kc": r.knowledge_cutoff, "fp": r.evidence_fingerprint,
                },
            ).mappings().one()
            expected = {
                "reconciliation_id": r.reconciliation_id,
                "expected_stock": r.expected_stock,
                "observed_stock": r.observed_stock,
                "difference": r.difference,
                "status": str(r.status),
                "reason": r.reason,
                "world_version": r.world_version,
            }
            actual = dict(existing)
            if actual != expected:
                diffs = sorted(k for k in expected if actual[k] != expected[k])
                raise IdempotencyConflictError(
                    f"conflicting reconciliation replay for fingerprint={r.evidence_fingerprint!r} on field(s): {diffs}"
                )
            skipped += 1
    return {"inserted": inserted, "skipped": skipped}


def load_inventory_evidence(
    engine: Engine,
    *,
    scenario_id: str,
    sku: str,
    location_id: str | None = None,
    world_version: str | None = None,
) -> dict[str, list[Any]]:
    """Read typed inventory contracts from PostgreSQL for future agents (no mockworld import).

    When `location_id` is supplied, also includes counterparty transfer movements (+ reversals)
    for transfers touching `location_id` within the same `(scenario_id, sku, world_version)` so
    transfer conservation and snapshot fingerprints are identical after DB reload.
    """
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
        wv_filter = "AND world_version = :wv" if world_version is not None else ""
        wv_filter_m = "AND m.world_version = :wv" if world_version is not None else ""
        params: dict[str, Any] = {"sc": scenario_id, "sku": sku}
        if world_version is not None:
            params["wv"] = world_version
        if location_id:
            params["loc"] = location_id

        # Optional filter toggles (wv_filter/wv_filter_m) are internal static literals; values bound.
        if location_id:
            mv_rows = conn.execute(
                text(f"""
                    WITH loc_refs AS (
                        SELECT DISTINCT COALESCE(m.transfer_ref, o.transfer_ref) AS tref
                        FROM inventory.stock_movement m
                        LEFT JOIN inventory.stock_movement o ON o.movement_id = m.reverses_movement_id
                        WHERE m.scenario_id = :sc AND m.sku = :sku {wv_filter_m}
                          AND m.location_id = :loc
                          AND COALESCE(m.transfer_ref, o.transfer_ref) IS NOT NULL
                    )
                    SELECT m.movement_id, m.idempotency_key, m.sku, m.location_id, m.business_date,
                           m.event_time, m.available_at, m.movement_type, m.quantity, m.source_ref,
                           m.evidence_origin, m.transfer_ref, m.reverses_movement_id, m.note,
                           m.source_system, m.world_version, m.scenario_id
                    FROM inventory.stock_movement m
                    LEFT JOIN inventory.stock_movement o ON o.movement_id = m.reverses_movement_id
                    WHERE m.scenario_id = :sc AND m.sku = :sku {wv_filter_m}
                      AND (
                          m.location_id = :loc
                          OR COALESCE(m.transfer_ref, o.transfer_ref) IN (SELECT tref FROM loc_refs)
                      )
                    ORDER BY m.event_time, m.idempotency_key
                """),  # nosec B608
                params,
            ).mappings().all()
        else:
            mv_rows = conn.execute(
                text(f"""
                    SELECT movement_id, idempotency_key, sku, location_id, business_date, event_time,
                           available_at, movement_type, quantity, source_ref, evidence_origin,
                           transfer_ref, reverses_movement_id, note, source_system, world_version, scenario_id
                    FROM inventory.stock_movement
                    WHERE scenario_id = :sc AND sku = :sku {wv_filter}
                    ORDER BY event_time, idempotency_key
                """),  # nosec B608
                params,
            ).mappings().all()

        loc_filter = "AND location_id = :loc" if location_id else ""
        res_rows = conn.execute(
            text(f"""
                SELECT reservation_id, idempotency_key, sku, location_id, quantity, created_at,
                       available_at, expires_at, released_at, released_available_at, consumed_at,
                       consumed_available_at, purpose, source_ref, status, source_system,
                       world_version, scenario_id
                FROM inventory.reservation
                WHERE scenario_id = :sc AND sku = :sku {wv_filter} {loc_filter}
                ORDER BY created_at, idempotency_key
            """),  # nosec B608
            params,
        ).mappings().all()

        dest_filter = "AND destination_location_id = :loc" if location_id else ""
        sh_rows = conn.execute(
            text(f"""
                SELECT shipment_id, idempotency_key, sku, destination_location_id, origin_location_id,
                       ordered_qty, expected_qty, received_qty, ordered_at, expected_arrival,
                       actual_arrival, available_at, status, source_ref, source_system,
                       world_version, scenario_id
                FROM inventory.inbound_shipment
                WHERE scenario_id = :sc AND sku = :sku {wv_filter} {dest_filter}
                ORDER BY ordered_at, idempotency_key
            """),  # nosec B608
            params,
        ).mappings().all()
        sh_ids = [r["shipment_id"] for r in sh_rows]
        rev_rows: list[Any] = []
        link_rows: list[Any] = []
        if sh_ids:
            rev_rows = conn.execute(
                text("""
                    SELECT revision_id, shipment_id, expected_arrival, expected_qty, received_qty,
                           status, effective_at, available_at, reason, source_ref, is_initial, revision_kind
                    FROM inventory.inbound_eta_revision
                    WHERE shipment_id = ANY(:sids)
                    ORDER BY available_at, effective_at, is_initial DESC, revision_id
                """),
                {"sids": sh_ids},
            ).mappings().all()
            link_rows = conn.execute(
                text("""
                    SELECT shipment_id, movement_id, received_qty, eta_revision_id
                    FROM inventory.inbound_receipt_link
                    WHERE shipment_id = ANY(:sids)
                    ORDER BY shipment_id, movement_id
                """),
                {"sids": sh_ids},
            ).mappings().all()

    return {
        "movements": [StockMovement(**dict(r)) for r in mv_rows],
        "reservations": [StockReservation(**dict(r)) for r in res_rows],
        "shipments": [InboundShipment(**dict(r)) for r in sh_rows],
        "eta_revisions": [InboundEtaRevision(**dict(r)) for r in rev_rows],
        "receipt_links": [InboundReceiptLink(**dict(r)) for r in link_rows],
    }
