"""Pure deterministic inventory accounting engine (Phase 2A / 2A-A1 / 2A-A2).

Zero database, network, LLM, or mockworld imports. All quantities are integers
(unit-based catalogue); monetary arithmetic uses exact `Decimal`.

Phase 2A-A2 invariants (`inv-engine@1.2.0`):
- **A2-01 Receipt-level bitemporal accounting:** received quantities for shipments with
  linked receipts are derived directly from individually eligible `stock_movement` rows
  (`event_time <= business_cutoff AND available_at <= knowledge_cutoff`, netting eligible
  reversals) — NEVER from a cumulative `received_qty` cached on an ETA revision.
- **A2-02 Quality-inclusive snapshot identity:** canonical structured `quality_issues`
  (`code`, `severity`, `ref`, `sku`, `location_id`) and receipt-link evidence are hashed
  into `evidence_fingerprint`, preventing `OK` vs `WARNING` / legacy-excluded collisions.
- **A2-05 Strict world isolation:** operational snapshots, reconciliations, and baseline
  reconstructions require an explicit non-empty `world_version` (rejecting `'unknown'`).
- Retains all Phase 2A-A1 guarantees: counterparty transfer evidence in fingerprints,
  chronological transfer prefix conservation, bitemporal shipment reconstruction from
  append-only revisions, point-in-time reservation normalization, and conservative
  confirmed inbound policy (`ASSUMPTION — provisional, interim review owner: Promothesh`).
"""
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from contracts.inventory import (
    DataQualityStatus,
    EvidenceOrigin,
    InboundEtaRevision,
    InboundReceiptLink,
    InboundShipment,
    InboundStatus,
    InventoryQualityIssue,
    InventoryReconciliationResult,
    InventorySnapshot,
    MovementType,
    ReconciliationStatus,
    StockMovement,
    StockReservation,
)

CALCULATION_VERSION = "inv-engine@1.3.0"
DEFAULT_HORIZONS_DAYS: tuple[int, ...] = (3, 7, 14)

# PROVISIONAL ASSUMPTION — external business validation required (interim owner: Promothesh):
# Only formally confirmed/in-transit/partially-received shipments count as confirmed future supply.
CONFIRMED_INBOUND_STATUSES: frozenset[InboundStatus] = frozenset({
    InboundStatus.CONFIRMED,
    InboundStatus.IN_TRANSIT,
    InboundStatus.PARTIALLY_RECEIVED,
})


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _canonical_sha256(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _require_world_version(world_version: str | None) -> str:
    wv = (world_version or "").strip()
    if not wv or wv.lower() == "unknown":
        raise ValueError(
            "explicit non-empty world_version (not 'unknown') is required for operational snapshot calculations"
        )
    return wv


def deterministic_uuid(*parts: object) -> UUID:
    return uuid5(NAMESPACE_URL, "uc4-inv:" + "|".join(str(p) for p in parts))


def transfer_cost(quantity: int, unit_transfer_cost: Decimal) -> Decimal:
    """Exact Decimal transfer cost for non-negative integer unit quantity."""
    if quantity < 0:
        raise ValueError("quantity must be >= 0")
    if not unit_transfer_cost.is_finite() or unit_transfer_cost < 0:
        raise ValueError("unit_transfer_cost must be finite and >= 0")
    return (Decimal(quantity) * unit_transfer_cost).quantize(Decimal("0.01"))


@dataclass(frozen=True)
class LedgerBreakdown:
    opening_stock: int
    supplier_receipts: int
    transfers_in: int
    returns: int
    sales: int
    transfers_out: int
    waste: int
    shrinkage: int
    adjustments: int
    reversals_net: int
    closing_stock: int
    movement_count: int
    reversal_count: int


@dataclass(frozen=True)
class AtpResult:
    on_hand: int
    active_reservations: int
    unavailable_stock: int
    safety_stock: int
    raw_atp: int
    usable_atp: int
    commercially_available: int
    overcommitted: bool
    negative_on_hand: bool


@dataclass(frozen=True)
class TransferBalance:
    transfer_ref: str
    sku: str
    scenario_id: str
    dispatched_qty: int
    received_qty: int
    in_transit_qty: int
    conserved: bool
    min_in_transit_qty: int = 0
    violation_time: datetime | None = None
    world_version: str | None = None


@dataclass(frozen=True)
class TransferFeasibility:
    current_commercially_available: int
    demand_hold: int
    demand_match: int
    required_incremental: int
    donor_spare: int
    case_pack_units: int
    max_transferable: int
    remaining_shortage: int
    feasible: bool


def filter_movements_as_of(
    movements: Sequence[StockMovement],
    *,
    sku: str,
    location_id: str,
    scenario_id: str,
    business_cutoff: datetime,
    knowledge_cutoff: datetime,
    world_version: str | None = None,
) -> tuple[StockMovement, ...]:
    """Return movements strictly known and effective at the cutoffs, deterministically ordered."""
    bc, kc = _utc(business_cutoff), _utc(knowledge_cutoff)
    selected = [
        m for m in movements
        if m.sku == sku
        and m.location_id == location_id
        and m.scenario_id == scenario_id
        and (world_version is None or m.world_version == world_version)
        and _utc(m.event_time) <= bc
        and _utc(m.available_at) <= kc
    ]
    selected.sort(key=lambda m: (_utc(m.event_time), m.idempotency_key))
    return tuple(selected)


def _select_counterparty_transfer_movements(
    movements: Sequence[StockMovement],
    *,
    sku: str,
    location_id: str,
    scenario_id: str,
    world_version: str,
    business_cutoff: datetime,
    knowledge_cutoff: datetime,
) -> tuple[StockMovement, ...]:
    """Return all eligible movements across all locations belonging to transfers that affect `location_id`."""
    bc, kc = _utc(business_cutoff), _utc(knowledge_cutoff)
    eligible = [
        m for m in movements
        if m.sku == sku
        and m.scenario_id == scenario_id
        and m.world_version == world_version
        and _utc(m.event_time) <= bc
        and _utc(m.available_at) <= kc
    ]
    by_id = {m.movement_id: m for m in eligible}

    def _effective_ref(m: StockMovement) -> str | None:
        if m.transfer_ref:
            return m.transfer_ref
        if m.movement_type == MovementType.REVERSAL and m.reverses_movement_id in by_id:
            return by_id[m.reverses_movement_id].transfer_ref
        return None

    affecting_refs = {
        ref for m in eligible
        if m.location_id == location_id and (ref := _effective_ref(m)) is not None
    }
    if not affecting_refs:
        return ()
    scoped = [m for m in eligible if _effective_ref(m) in affecting_refs]
    scoped.sort(key=lambda m: (_utc(m.event_time), m.idempotency_key))
    return tuple(scoped)


def compute_closing_stock(movements: Sequence[StockMovement]) -> LedgerBreakdown:
    """Apply the exact inventory accounting identity with duplicate-reversal and scope guards."""
    seen_ids: set[UUID] = set()
    seen_idem: set[str] = set()
    reversed_targets: set[UUID] = set()
    for m in movements:
        if m.movement_id in seen_ids:
            raise ValueError(f"duplicate movement_id {m.movement_id}")
        if m.idempotency_key in seen_idem:
            raise ValueError(f"duplicate idempotency_key {m.idempotency_key!r}")
        seen_ids.add(m.movement_id)
        seen_idem.add(m.idempotency_key)
        if m.movement_type == MovementType.REVERSAL:
            assert m.reverses_movement_id is not None
            if m.reverses_movement_id in reversed_targets:
                raise ValueError(f"duplicate reversal of movement {m.reverses_movement_id}")
            reversed_targets.add(m.reverses_movement_id)

    by_id = {m.movement_id: m for m in movements}
    for m in movements:
        if m.movement_type == MovementType.REVERSAL:
            assert m.reverses_movement_id is not None
            orig = by_id.get(m.reverses_movement_id)
            if orig is not None:
                if orig.movement_type == MovementType.REVERSAL:
                    raise ValueError("cannot reverse a REVERSAL movement")
                if (
                    orig.sku != m.sku
                    or orig.location_id != m.location_id
                    or orig.scenario_id != m.scenario_id
                    or orig.world_version != m.world_version
                ):
                    raise ValueError(
                        f"reversal {m.movement_id} scope/world mismatch against original {orig.movement_id}"
                    )
                if _utc(m.event_time) < _utc(orig.event_time):
                    raise ValueError(
                        f"reversal {m.movement_id} event_time precedes original {orig.movement_id}"
                    )
                if m.quantity != -orig.quantity:
                    raise ValueError(
                        f"reversal {m.movement_id} qty {m.quantity} does not negate original {orig.quantity}"
                    )

    opening = receipts = transfers_in = returns = 0
    sales = transfers_out = waste = shrinkage = 0
    adjustments = reversals_net = reversal_count = 0

    for m in movements:
        mt, q = m.movement_type, m.quantity
        if mt == MovementType.OPENING_BALANCE:
            opening += q
        elif mt == MovementType.SUPPLIER_RECEIPT:
            receipts += q
        elif mt == MovementType.TRANSFER_IN:
            transfers_in += q
        elif mt == MovementType.RETURN:
            returns += q
        elif mt == MovementType.SALE:
            sales += q          # negative
        elif mt == MovementType.TRANSFER_OUT:
            transfers_out += q  # negative
        elif mt == MovementType.WASTE:
            waste += q          # negative
        elif mt == MovementType.SHRINKAGE:
            shrinkage += q      # negative
        elif mt == MovementType.ADJUSTMENT:
            adjustments += q
        elif mt == MovementType.REVERSAL:
            reversals_net += q
            reversal_count += 1

    closing = (
        opening + receipts + transfers_in + returns
        + sales + transfers_out + waste + shrinkage
        + adjustments + reversals_net
    )
    return LedgerBreakdown(
        opening_stock=opening,
        supplier_receipts=receipts,
        transfers_in=transfers_in,
        returns=returns,
        sales=sales,
        transfers_out=transfers_out,
        waste=waste,
        shrinkage=shrinkage,
        adjustments=adjustments,
        reversals_net=reversals_net,
        closing_stock=closing,
        movement_count=len(movements),
        reversal_count=reversal_count,
    )


def _reservation_effective_state(
    r: StockReservation,
    business_cutoff: datetime,
    knowledge_cutoff: datetime,
) -> tuple[str, dict[str, Any]] | None:
    """Normalize a single reservation strictly as of (business_cutoff, knowledge_cutoff)."""
    bc, kc = _utc(business_cutoff), _utc(knowledge_cutoff)
    if _utc(r.created_at) > bc or _utc(r.available_at) > kc:
        return None
    released_eligible = (
        r.released_at is not None
        and r.released_available_at is not None
        and _utc(r.released_at) <= bc
        and _utc(r.released_available_at) <= kc
    )
    consumed_eligible = (
        r.consumed_at is not None
        and r.consumed_available_at is not None
        and _utc(r.consumed_at) <= bc
        and _utc(r.consumed_available_at) <= kc
    )
    expired_eligible = r.expires_at is not None and _utc(r.expires_at) <= bc

    if released_eligible:
        eff_status = "RELEASED"
    elif consumed_eligible:
        eff_status = "CONSUMED"
    elif expired_eligible:
        eff_status = "EXPIRED"
    else:
        eff_status = "ACTIVE"

    norm = {
        "idempotency_key": r.idempotency_key,
        "quantity": r.quantity,
        "created_at": _utc(r.created_at).isoformat(),
        "available_at": _utc(r.available_at).isoformat(),
        "expires_at": _utc(r.expires_at).isoformat() if r.expires_at else None,
        "released_at": _utc(r.released_at).isoformat() if released_eligible and r.released_at else None,
        "released_available_at": (
            _utc(r.released_available_at).isoformat() if released_eligible and r.released_available_at else None
        ),
        "consumed_at": _utc(r.consumed_at).isoformat() if consumed_eligible and r.consumed_at else None,
        "consumed_available_at": (
            _utc(r.consumed_available_at).isoformat() if consumed_eligible and r.consumed_available_at else None
        ),
        "effective_status": eff_status,
        "purpose": r.purpose,
        "world_version": r.world_version,
    }
    return eff_status, norm


def active_reserved_qty(
    reservations: Sequence[StockReservation],
    *,
    sku: str,
    location_id: str,
    scenario_id: str,
    business_cutoff: datetime,
    knowledge_cutoff: datetime,
    world_version: str | None = None,
) -> tuple[int, tuple[StockReservation, ...]]:
    """Sum active reservations strictly as of (business_cutoff, knowledge_cutoff)."""
    relevant: list[StockReservation] = []
    total = 0
    for r in sorted(reservations, key=lambda x: (_utc(x.created_at), x.idempotency_key)):
        if r.sku != sku or r.location_id != location_id or r.scenario_id != scenario_id:
            continue
        if world_version is not None and r.world_version != world_version:
            continue
        st = _reservation_effective_state(r, business_cutoff, knowledge_cutoff)
        if st is None or st[0] != "ACTIVE":
            continue
        relevant.append(r)
        total += r.quantity
    return total, tuple(relevant)


def compute_atp(
    *,
    on_hand: int,
    active_reservations: int,
    unavailable_stock: int,
    safety_stock: int = 0,
) -> AtpResult:
    """Compute ATP without hiding negative physical inventory or overcommitment."""
    if active_reservations < 0:
        raise ValueError("active_reservations must be >= 0")
    if unavailable_stock < 0:
        raise ValueError("unavailable_stock must be >= 0")
    if safety_stock < 0:
        raise ValueError("safety_stock must be >= 0")
    raw_atp = on_hand - active_reservations - unavailable_stock
    usable_atp = max(0, raw_atp)
    commercially_available = max(0, usable_atp - safety_stock)
    return AtpResult(
        on_hand=on_hand,
        active_reservations=active_reservations,
        unavailable_stock=unavailable_stock,
        safety_stock=safety_stock,
        raw_atp=raw_atp,
        usable_atp=usable_atp,
        commercially_available=commercially_available,
        overcommitted=raw_atp < 0,
        negative_on_hand=on_hand < 0,
    )


def _eligible_linked_received_qty(
    shipment: InboundShipment,
    receipt_links: Sequence[InboundReceiptLink],
    movements: Sequence[StockMovement],
    *,
    business_cutoff: datetime,
    knowledge_cutoff: datetime,
) -> int:
    """Sum individually eligible receipt movements (+ eligible reversals) for one shipment."""
    bc, kc = _utc(business_cutoff), _utc(knowledge_cutoff)
    linked_mv_ids = {lk.movement_id for lk in receipt_links if lk.shipment_id == shipment.shipment_id}
    if not linked_mv_ids:
        return 0
    eligible_mvs = [
        m for m in movements
        if m.sku == shipment.sku
        and m.location_id == shipment.destination_location_id
        and m.scenario_id == shipment.scenario_id
        and m.world_version == shipment.world_version
        and _utc(m.event_time) <= bc
        and _utc(m.available_at) <= kc
    ]
    total = 0
    for m in eligible_mvs:
        if m.movement_id in linked_mv_ids and m.movement_type in (
            MovementType.SUPPLIER_RECEIPT, MovementType.TRANSFER_IN
        ):
            total += m.quantity
        elif m.movement_type == MovementType.REVERSAL and m.reverses_movement_id in linked_mv_ids:
            total += m.quantity  # negative for reversal of receipt
    return max(0, total)


def effective_shipment_state_as_of(
    shipment: InboundShipment,
    eta_revisions: Sequence[InboundEtaRevision],
    *,
    business_cutoff: datetime,
    knowledge_cutoff: datetime,
    receipt_links: Sequence[InboundReceiptLink] = (),
    movements: Sequence[StockMovement] = (),
) -> tuple[InboundStatus, datetime, int, int] | None:
    """Return (status, expected_arrival, expected_qty, received_qty) strictly from authoritative history.

    BV-01 planning & receipt separation:
    - Authoritative planning state (`expected_arrival`, `expected_qty`, `DELAYED`, `CANCELLED`,
      confirmation status) comes ONLY from eligible `revision_kind == 'PLANNING'` revisions
      that are NOT referenced by `receipt_links.eta_revision_id`.
    - Receipt-generated revisions never overwrite planning ETA, expected quantity, delay,
      or cancellation state.
    - When `receipt_links` contains links for this shipment, `received_qty` is derived ONLY
      from individually eligible linked receipt movements (netting eligible reversals).

    BV-02 legacy quarantine:
    - If a shipment has NO authoritative `PLANNING` revision (e.g., receipt-only legacy history),
      return `None` so callers emit `LEGACY_SHIPMENT_NO_INITIAL_REVISION` instead of inventing
      planning state from a receipt revision.
    """
    bc, kc = _utc(business_cutoff), _utc(knowledge_cutoff)
    if _utc(shipment.ordered_at) > bc or _utc(shipment.available_at) > kc:
        return None
    all_revs_for_shipment = [rv for rv in eta_revisions if rv.shipment_id == shipment.shipment_id]
    receipt_rev_ids = {lk.eta_revision_id for lk in receipt_links if lk.eta_revision_id is not None}
    has_links = any(lk.shipment_id == shipment.shipment_id for lk in receipt_links)

    if all_revs_for_shipment:
        has_null_eta_link = any(
            lk.shipment_id == shipment.shipment_id and lk.eta_revision_id is None
            for lk in receipt_links
        )
        planning_revs = [
            rv for rv in all_revs_for_shipment
            if rv.revision_kind == "PLANNING" and rv.revision_id not in receipt_rev_ids
        ]
        # M1-02: If a shipment has legacy receipt links missing eta_revision_id AND no
        # authoritative initial planning revision (is_initial=True), non-initial rows that
        # defaulted to revision_kind='PLANNING' cannot be trusted as planning authority.
        has_initial_plan = any(rv.is_initial for rv in planning_revs)
        if has_null_eta_link and not has_initial_plan:
            return None
        # BV-02: if revisions exist but NONE are authoritative planning revisions, refuse to guess!
        if not planning_revs:
            return None
        eligible_plan = [
            rv for rv in planning_revs
            if _utc(rv.effective_at) <= bc and _utc(rv.available_at) <= kc
        ]
        if not eligible_plan:
            return None
        eligible_plan.sort(
            key=lambda rv: (_utc(rv.available_at), _utc(rv.effective_at), not rv.is_initial, str(rv.revision_id))
        )
        plan = eligible_plan[-1]
        if has_links:
            rec_qty = _eligible_linked_received_qty(
                shipment, receipt_links, movements, business_cutoff=bc, knowledge_cutoff=kc
            )
        else:
            # No receipt links present: use eligible non-negative received_qty from authoritative planning row
            rec_qty = plan.received_qty

        if plan.status == InboundStatus.CANCELLED:
            eff_status = InboundStatus.CANCELLED
        elif plan.status == InboundStatus.DELAYED:
            eff_status = InboundStatus.DELAYED
        elif rec_qty >= plan.expected_qty and plan.expected_qty > 0:
            eff_status = InboundStatus.RECEIVED
        elif rec_qty > 0:
            eff_status = InboundStatus.PARTIALLY_RECEIVED
        else:
            eff_status = plan.status
        return (eff_status, _utc(plan.expected_arrival), plan.expected_qty, rec_qty)

    # Legacy shipment without any historical revision rows:
    if shipment.received_qty > 0 or shipment.status in (InboundStatus.PARTIALLY_RECEIVED, InboundStatus.RECEIVED):
        return None
    return (shipment.status, _utc(shipment.expected_arrival), shipment.expected_qty, 0)


def project_inbound_by_horizon(
    shipments: Sequence[InboundShipment],
    eta_revisions: Sequence[InboundEtaRevision],
    *,
    sku: str,
    location_id: str,
    scenario_id: str,
    business_cutoff: datetime,
    knowledge_cutoff: datetime,
    horizons_days: Sequence[int] = DEFAULT_HORIZONS_DAYS,
    world_version: str | None = None,
    receipt_links: Sequence[InboundReceiptLink] = (),
    movements: Sequence[StockMovement] = (),
) -> tuple[dict[str, int], list[InventoryQualityIssue]]:
    """Project confirmed inbound separately from physical ATP."""
    bc = _utc(business_cutoff)
    kc = _utc(knowledge_cutoff)
    horizons = sorted({int(h) for h in horizons_days})
    if any(h <= 0 for h in horizons):
        raise ValueError("horizons_days must contain positive integers")
    totals: dict[str, int] = {f"{h}d": 0 for h in horizons}
    issues: list[InventoryQualityIssue] = []

    for sh in sorted(shipments, key=lambda s: s.idempotency_key):
        if sh.sku != sku or sh.destination_location_id != location_id or sh.scenario_id != scenario_id:
            continue
        if world_version is not None and sh.world_version != world_version:
            continue
        if _utc(sh.ordered_at) > bc or _utc(sh.available_at) > kc:
            continue

        all_revs = [rv for rv in eta_revisions if rv.shipment_id == sh.shipment_id]
        state = effective_shipment_state_as_of(
            sh,
            eta_revisions,
            business_cutoff=bc,
            knowledge_cutoff=kc,
            receipt_links=receipt_links,
            movements=movements,
        )
        if state is None:
            receipt_rev_ids = {lk.eta_revision_id for lk in receipt_links if lk.eta_revision_id is not None}
            has_null_eta_link = any(
                lk.shipment_id == sh.shipment_id and lk.eta_revision_id is None
                for lk in receipt_links
            )
            planning_revs = [
                rv for rv in all_revs
                if rv.revision_kind == "PLANNING" and rv.revision_id not in receipt_rev_ids
            ]
            if not all_revs and (sh.received_qty > 0 or sh.status in (InboundStatus.PARTIALLY_RECEIVED, InboundStatus.RECEIVED)):
                issues.append(InventoryQualityIssue(
                    code="LEGACY_SHIPMENT_NO_INITIAL_REVISION",
                    severity="WARNING",
                    message=f"legacy shipment {sh.source_ref} lacks initial ETA history; excluded to prevent future leakage",
                    sku=sku,
                    location_id=location_id,
                    ref=sh.source_ref,
                ))
            elif has_null_eta_link and not any(rv.is_initial for rv in planning_revs):
                issues.append(InventoryQualityIssue(
                    code="LEGACY_AMBIGUOUS_RECEIPT_PROVENANCE",
                    severity="WARNING",
                    message=(
                        f"legacy shipment {sh.source_ref} has receipt link(s) missing eta_revision_id "
                        "and no authoritative initial planning revision; projected inbound excluded"
                    ),
                    sku=sku,
                    location_id=location_id,
                    ref=sh.source_ref,
                ))
            elif all_revs and not planning_revs:
                issues.append(InventoryQualityIssue(
                    code="LEGACY_SHIPMENT_NO_INITIAL_REVISION",
                    severity="WARNING",
                    message=f"legacy shipment {sh.source_ref} has receipt revisions only (no authoritative planning revision); excluded",
                    sku=sku,
                    location_id=location_id,
                    ref=sh.source_ref,
                ))
            elif planning_revs and not any(rv.is_initial for rv in planning_revs):
                issues.append(InventoryQualityIssue(
                    code="LEGACY_SHIPMENT_NO_INITIAL_REVISION",
                    severity="WARNING",
                    message=f"legacy shipment {sh.source_ref} has non-initial revisions only; excluded at cutoff",
                    sku=sku,
                    location_id=location_id,
                    ref=sh.source_ref,
                ))
            continue

        status, eta, exp_qty, rec_qty = state
        if status == InboundStatus.CANCELLED:
            issues.append(InventoryQualityIssue(
                code="INBOUND_CANCELLED",
                severity="INFO",
                message=f"shipment {sh.source_ref} is CANCELLED and excluded from horizon supply",
                sku=sku,
                location_id=location_id,
                ref=sh.source_ref,
            ))
            continue
        if status == InboundStatus.RECEIVED:
            continue
        if status == InboundStatus.ORDERED:
            issues.append(InventoryQualityIssue(
                code="INBOUND_UNCONFIRMED_ORDERED",
                severity="INFO",
                message=f"shipment {sh.source_ref} is ORDERED (unconfirmed) and excluded from confirmed supply",
                sku=sku,
                location_id=location_id,
                ref=sh.source_ref,
            ))
            continue
        if status == InboundStatus.DELAYED:
            issues.append(InventoryQualityIssue(
                code="INBOUND_DELAYED",
                severity="WARNING",
                message=f"shipment {sh.source_ref} is DELAYED (ETA {eta.isoformat()}) and excluded from committed supply",
                sku=sku,
                location_id=location_id,
                ref=sh.source_ref,
            ))
            continue
        if status not in CONFIRMED_INBOUND_STATUSES:
            issues.append(InventoryQualityIssue(
                code="INBOUND_EXCLUDED_STATUS",
                severity="WARNING",
                message=f"shipment {sh.source_ref} status {status} excluded from confirmed supply",
                sku=sku,
                location_id=location_id,
                ref=sh.source_ref,
            ))
            continue

        remaining = max(0, exp_qty - rec_qty)
        if remaining == 0:
            continue
        if eta <= bc:
            issues.append(InventoryQualityIssue(
                code="INBOUND_OVERDUE",
                severity="WARNING",
                message=f"shipment {sh.source_ref} is overdue (ETA {eta.isoformat()} <= cutoff {bc.isoformat()})",
                sku=sku,
                location_id=location_id,
                ref=sh.source_ref,
            ))
            continue
        for h in horizons:
            if bc < eta <= bc + timedelta(days=h):
                totals[f"{h}d"] += remaining
    return totals, issues


def compute_transfer_conservation(
    movements: Sequence[StockMovement],
    *,
    sku: str,
    scenario_id: str,
    business_cutoff: datetime,
    knowledge_cutoff: datetime,
    world_version: str | None = None,
) -> list[TransferBalance]:
    """Verify chronological transfer prefix conservation across all locations."""
    bc, kc = _utc(business_cutoff), _utc(knowledge_cutoff)
    relevant = [
        m for m in movements
        if m.sku == sku
        and m.scenario_id == scenario_id
        and (world_version is None or m.world_version == world_version)
        and _utc(m.event_time) <= bc
        and _utc(m.available_at) <= kc
    ]
    by_id = {m.movement_id: m for m in relevant}

    def _transfer_event(m: StockMovement) -> tuple[str, int, int, int] | None:
        if m.movement_type == MovementType.TRANSFER_OUT and m.transfer_ref:
            return (m.transfer_ref, 0, -m.quantity, 0)
        if m.movement_type == MovementType.TRANSFER_IN and m.transfer_ref:
            return (m.transfer_ref, 2, 0, m.quantity)
        if m.movement_type == MovementType.REVERSAL and m.reverses_movement_id in by_id:
            orig = by_id[m.reverses_movement_id]
            if orig.movement_type == MovementType.TRANSFER_IN and orig.transfer_ref:
                return (orig.transfer_ref, 1, 0, m.quantity)
            if orig.movement_type == MovementType.TRANSFER_OUT and orig.transfer_ref:
                return (orig.transfer_ref, 3, -m.quantity, 0)
        return None

    by_ref: dict[str, list[tuple[datetime, int, str, int, int]]] = {}
    for m in relevant:
        ev = _transfer_event(m)
        if ev is not None:
            ref, prio, d_delta, r_delta = ev
            by_ref.setdefault(ref, []).append((_utc(m.event_time), prio, m.idempotency_key, d_delta, r_delta))

    out: list[TransferBalance] = []
    for ref in sorted(by_ref):
        events = sorted(by_ref[ref], key=lambda x: (x[0], x[1], x[2]))
        d_qty = 0
        r_qty = 0
        min_in_transit = 0
        violation_time: datetime | None = None
        for ev_time, _, _, d_delta, r_delta in events:
            d_qty += d_delta
            r_qty += r_delta
            running = d_qty - r_qty
            if running < min_in_transit:
                min_in_transit = running
            if running < 0 and violation_time is None:
                violation_time = ev_time
        in_transit = d_qty - r_qty
        out.append(TransferBalance(
            transfer_ref=ref,
            sku=sku,
            scenario_id=scenario_id,
            dispatched_qty=d_qty,
            received_qty=r_qty,
            in_transit_qty=in_transit,
            conserved=(violation_time is None and in_transit >= 0),
            min_in_transit_qty=min_in_transit,
            violation_time=violation_time,
            world_version=world_version,
        ))
    return out


def compute_evidence_fingerprint(
    *,
    sku: str,
    location_id: str,
    scenario_id: str,
    business_cutoff: datetime,
    knowledge_cutoff: datetime,
    unavailable_stock: int,
    safety_stock: int,
    movements: Sequence[StockMovement],
    reservations: Sequence[StockReservation],
    shipments: Sequence[InboundShipment],
    eta_revisions: Sequence[InboundEtaRevision],
    counterparty_movements: Sequence[StockMovement] = (),
    receipt_links: Sequence[InboundReceiptLink] = (),
    quality_issues: Sequence[InventoryQualityIssue] = (),
    horizons_days: Sequence[int] = DEFAULT_HORIZONS_DAYS,
    calculation_version: str = CALCULATION_VERSION,
    world_version: str | None = None,
) -> str:
    """Canonical SHA-256 of scoped inventory evidence including structured quality states."""
    bc, kc = _utc(business_cutoff), _utc(knowledge_cutoff)

    def _norm_mv(m: StockMovement) -> dict[str, Any]:
        return {
            "idempotency_key": m.idempotency_key,
            "location_id": m.location_id,
            "business_date": m.business_date.isoformat(),
            "event_time": _utc(m.event_time).isoformat(),
            "available_at": _utc(m.available_at).isoformat(),
            "movement_type": str(m.movement_type),
            "quantity": m.quantity,
            "source_ref": m.source_ref,
            "evidence_origin": str(m.evidence_origin),
            "transfer_ref": m.transfer_ref,
            "reverses_movement_id": str(m.reverses_movement_id) if m.reverses_movement_id else None,
            "world_version": m.world_version,
        }

    mv_norm = sorted(
        (_norm_mv(m) for m in movements),
        key=lambda x: (x["event_time"], x["idempotency_key"]),
    )
    cp_norm = sorted(
        (_norm_mv(m) for m in counterparty_movements if m.location_id != location_id),
        key=lambda x: (x["location_id"], x["event_time"], x["idempotency_key"]),
    )

    res_norm_list: list[dict[str, Any]] = []
    for r in reservations:
        if r.sku != sku or r.location_id != location_id or r.scenario_id != scenario_id:
            continue
        if world_version is not None and r.world_version != world_version:
            continue
        st = _reservation_effective_state(r, bc, kc)
        if st is not None and st[0] == "ACTIVE":
            res_norm_list.append(st[1])
    res_norm = sorted(res_norm_list, key=lambda x: (x["created_at"], x["idempotency_key"]))

    sh_norm = sorted(
        (
            {
                "idempotency_key": s.idempotency_key,
                "world_version": s.world_version,
                "state": {
                    "status": str(st[0]),
                    "expected_arrival": st[1].isoformat(),
                    "expected_qty": st[2],
                    "received_qty": st[3],
                },
            }
            for s in shipments
            if s.sku == sku
            and s.destination_location_id == location_id
            and s.scenario_id == scenario_id
            and (world_version is None or s.world_version == world_version)
            and (st := effective_shipment_state_as_of(
                s,
                eta_revisions,
                business_cutoff=bc,
                knowledge_cutoff=kc,
                receipt_links=receipt_links,
                movements=movements,
            )) is not None
        ),
        key=lambda x: x["idempotency_key"],
    )

    # A2-02: canonical structured quality evidence (excludes volatile message prose)
    q_norm = sorted(
        {
            (i.code, i.severity, i.sku or "", i.location_id or "", i.ref or "")
            for i in quality_issues
        }
    )

    return _canonical_sha256({
        "calculation_version": calculation_version,
        "world_version": world_version,
        "sku": sku,
        "location_id": location_id,
        "scenario_id": scenario_id,
        "business_cutoff": bc.isoformat(),
        "knowledge_cutoff": kc.isoformat(),
        "unavailable_stock": int(unavailable_stock),
        "safety_stock": int(safety_stock),
        "horizons_days": sorted({int(h) for h in horizons_days}),
        "movements": mv_norm,
        "counterparty_transfer_movements": cp_norm,
        "reservations": res_norm,
        "shipments": sh_norm,
        "quality_states": [
            {"code": c, "severity": s, "sku": sk, "location_id": loc, "ref": ref}
            for c, s, sk, loc, ref in q_norm
        ],
    })


def build_snapshot(
    *,
    sku: str,
    location_id: str,
    scenario_id: str,
    business_cutoff: datetime,
    knowledge_cutoff: datetime,
    movements: Sequence[StockMovement],
    world_version: str,
    reservations: Sequence[StockReservation] = (),
    shipments: Sequence[InboundShipment] = (),
    eta_revisions: Sequence[InboundEtaRevision] = (),
    receipt_links: Sequence[InboundReceiptLink] = (),
    unavailable_stock: int = 0,
    safety_stock: int = 0,
    horizons_days: Sequence[int] = DEFAULT_HORIZONS_DAYS,
    source_system: str = "inv-engine",
    calculation_version: str = CALCULATION_VERSION,
) -> InventorySnapshot:
    """Build a reproducible, immutable point-in-time InventorySnapshot."""
    wv = _require_world_version(world_version)
    bc, kc = _utc(business_cutoff), _utc(knowledge_cutoff)

    scoped_mv = filter_movements_as_of(
        movements,
        sku=sku,
        location_id=location_id,
        scenario_id=scenario_id,
        business_cutoff=bc,
        knowledge_cutoff=kc,
        world_version=wv,
    )
    cp_mv = _select_counterparty_transfer_movements(
        movements,
        sku=sku,
        location_id=location_id,
        scenario_id=scenario_id,
        world_version=wv,
        business_cutoff=bc,
        knowledge_cutoff=kc,
    )
    ledger = compute_closing_stock(scoped_mv)
    reserved, active_res = active_reserved_qty(
        reservations,
        sku=sku,
        location_id=location_id,
        scenario_id=scenario_id,
        business_cutoff=bc,
        knowledge_cutoff=kc,
        world_version=wv,
    )
    atp = compute_atp(
        on_hand=ledger.closing_stock,
        active_reservations=reserved,
        unavailable_stock=unavailable_stock,
        safety_stock=safety_stock,
    )
    inbound_by_h, issues = project_inbound_by_horizon(
        shipments,
        eta_revisions,
        sku=sku,
        location_id=location_id,
        scenario_id=scenario_id,
        business_cutoff=bc,
        knowledge_cutoff=kc,
        horizons_days=horizons_days,
        world_version=wv,
        receipt_links=receipt_links,
        movements=scoped_mv,
    )

    t_balances = compute_transfer_conservation(
        cp_mv,
        sku=sku,
        scenario_id=scenario_id,
        business_cutoff=bc,
        knowledge_cutoff=kc,
        world_version=wv,
    )
    in_transit_out = 0
    in_transit_in = 0
    out_refs = {
        m.transfer_ref for m in scoped_mv
        if m.movement_type == MovementType.TRANSFER_OUT and m.transfer_ref
    }
    for tb in t_balances:
        if not tb.conserved:
            vt = tb.violation_time.isoformat() if tb.violation_time else "unknown"
            issues.append(InventoryQualityIssue(
                code="TRANSFER_CONSERVATION_VIOLATION",
                severity="ERROR",
                message=(
                    f"transfer {tb.transfer_ref} violated conservation at {vt} "
                    f"(min_in_transit={tb.min_in_transit_qty}, final_in_transit={tb.in_transit_qty})"
                ),
                sku=sku,
                location_id=location_id,
                ref=tb.transfer_ref,
            ))
        elif tb.transfer_ref in out_refs:
            in_transit_out += tb.in_transit_qty

    for sh in shipments:
        if (
            sh.sku == sku
            and sh.destination_location_id == location_id
            and sh.scenario_id == scenario_id
            and sh.world_version == wv
        ):
            st = effective_shipment_state_as_of(
                sh,
                eta_revisions,
                business_cutoff=bc,
                knowledge_cutoff=kc,
                receipt_links=receipt_links,
                movements=scoped_mv,
            )
            if st is not None and st[0] == InboundStatus.IN_TRANSIT:
                in_transit_in += max(0, st[2] - st[3])

    if atp.negative_on_hand:
        issues.append(InventoryQualityIssue(
            code="NEGATIVE_PHYSICAL_STOCK",
            severity="ERROR",
            message=f"physical closing stock is negative ({atp.on_hand})",
            sku=sku,
            location_id=location_id,
        ))
    if atp.overcommitted:
        issues.append(InventoryQualityIssue(
            code="OVERCOMMITTED_ATP",
            severity="WARNING",
            message=f"raw ATP is negative ({atp.raw_atp}): reservations + unavailable exceed physical stock",
            sku=sku,
            location_id=location_id,
        ))
    if ledger.reversal_count > 0:
        issues.append(InventoryQualityIssue(
            code="REVERSALS_PRESENT",
            severity="INFO",
            message=f"{ledger.reversal_count} compensating reversal movement(s) applied",
            sku=sku,
            location_id=location_id,
        ))

    if any(i.severity == "ERROR" for i in issues):
        dq_status = DataQualityStatus.RECONCILIATION_ERROR
    elif any(i.severity == "WARNING" for i in issues):
        dq_status = DataQualityStatus.WARNING
    else:
        dq_status = DataQualityStatus.OK

    fp = compute_evidence_fingerprint(
        sku=sku,
        location_id=location_id,
        scenario_id=scenario_id,
        business_cutoff=bc,
        knowledge_cutoff=kc,
        unavailable_stock=unavailable_stock,
        safety_stock=safety_stock,
        movements=scoped_mv,
        counterparty_movements=cp_mv,
        reservations=active_res,
        shipments=shipments,
        eta_revisions=eta_revisions,
        receipt_links=receipt_links,
        quality_issues=issues,
        horizons_days=horizons_days,
        calculation_version=calculation_version,
        world_version=wv,
    )
    snap_id = deterministic_uuid(
        "snap", wv, sku, location_id, scenario_id, bc.isoformat(), kc.isoformat(), fp, calculation_version,
    )
    return InventorySnapshot(
        snapshot_id=snap_id,
        sku=sku,
        location_id=location_id,
        scenario_id=scenario_id,
        business_cutoff=bc,
        knowledge_cutoff=kc,
        physical_stock=atp.on_hand,
        reserved_stock=atp.active_reservations,
        unavailable_stock=atp.unavailable_stock,
        safety_stock=atp.safety_stock,
        in_transit_out_qty=in_transit_out,
        in_transit_in_qty=in_transit_in,
        raw_atp=atp.raw_atp,
        usable_atp=atp.usable_atp,
        commercially_available=atp.commercially_available,
        confirmed_inbound_by_horizon=inbound_by_h,
        data_quality_status=dq_status,
        quality_issues=issues,
        evidence_fingerprint=fp,
        calculation_version=calculation_version,
        source_system=source_system,
        world_version=wv,
    )


def reconcile_stock_balance(
    *,
    sku: str,
    location_id: str,
    scenario_id: str,
    business_date: date,
    knowledge_cutoff: datetime,
    expected_stock: int,
    observed_stock: int | None,
    world_version: str,
    unknown_opening: bool = False,
) -> InventoryReconciliationResult:
    """Emit a typed reconciliation record; never silently manufactures adjustments."""
    wv = _require_world_version(world_version)
    kc = _utc(knowledge_cutoff)
    if observed_stock is None:
        obs = expected_stock
        diff = 0
        status = ReconciliationStatus.MISSING_OBSERVATION
        reason = "observed stock snapshot missing for business_date"
    elif unknown_opening:
        obs = observed_stock
        diff = observed_stock - expected_stock
        status = ReconciliationStatus.UNKNOWN_OPENING
        reason = "opening balance inferred from first observed closing stock + sales; PO timing unknown"
    elif observed_stock == expected_stock:
        obs = observed_stock
        diff = 0
        status = ReconciliationStatus.MATCHED
        reason = "ledger balance matches observed stock snapshot"
    else:
        obs = observed_stock
        diff = observed_stock - expected_stock
        status = ReconciliationStatus.DISCREPANCY
        reason = f"unexplained difference of {diff} units (observed {obs} vs expected {expected_stock})"

    fp = _canonical_sha256({
        "world_version": wv,
        "sku": sku,
        "location_id": location_id,
        "scenario_id": scenario_id,
        "business_date": business_date.isoformat(),
        "knowledge_cutoff": kc.isoformat(),
        "expected_stock": expected_stock,
        "observed_stock": observed_stock,
        "status": str(status),
    })
    rec_id = deterministic_uuid("recon", wv, sku, location_id, scenario_id, business_date.isoformat(), fp)
    return InventoryReconciliationResult(
        reconciliation_id=rec_id,
        sku=sku,
        location_id=location_id,
        scenario_id=scenario_id,
        business_date=business_date,
        knowledge_cutoff=kc,
        expected_stock=expected_stock,
        observed_stock=obs,
        difference=diff,
        status=status,
        reason=reason,
        evidence_fingerprint=fp,
        world_version=wv,
    )


def evaluate_transfer_feasibility(
    *,
    current_commercially_available: int,
    demand_hold: int,
    demand_match: int,
    donor_spare: int,
    case_pack_units: int,
) -> TransferFeasibility:
    """Deterministic case-pack donor transfer feasibility arithmetic (Phase 2A fixture helper)."""
    if case_pack_units <= 0:
        raise ValueError("case_pack_units must be > 0")
    if donor_spare < 0:
        raise ValueError("donor_spare must be >= 0")
    required = max(0, demand_match - current_commercially_available)
    max_transfer = (donor_spare // case_pack_units) * case_pack_units
    shortage = max(0, required - max_transfer)
    return TransferFeasibility(
        current_commercially_available=current_commercially_available,
        demand_hold=demand_hold,
        demand_match=demand_match,
        required_incremental=required,
        donor_spare=donor_spare,
        case_pack_units=case_pack_units,
        max_transferable=max_transfer,
        remaining_shortage=shortage,
        feasible=shortage == 0,
    )


@dataclass(frozen=True)
class ReconstructionOutput:
    movements: tuple[StockMovement, ...]
    reconciliations: tuple[InventoryReconciliationResult, ...]
    stats: dict[str, int]


def reconstruct_baseline_series(
    *,
    stock_rows: Sequence[Mapping[str, Any]],
    sales_rows: Sequence[Mapping[str, Any]],
    world_version: str,
    scenario_id: str = "baseline",
    source_system: str = "baseline-reconstructor",
) -> ReconstructionOutput:
    """Reconstruct mathematically identifiable movements from stock_snapshot + sales_daily."""
    wv = _require_world_version(world_version)
    sales_map: dict[tuple[str, str, date], int] = {}
    for r in sales_rows:
        d = r["sales_date"] if isinstance(r["sales_date"], date) else date.fromisoformat(str(r["sales_date"]))
        key = (str(r["sku"]), str(r["store_id"]), d)
        sales_map[key] = int(r["units"])

    by_series: dict[tuple[str, str], list[tuple[date, int]]] = {}
    for r in stock_rows:
        d = r["snapshot_date"] if isinstance(r["snapshot_date"], date) else date.fromisoformat(str(r["snapshot_date"]))
        key = (str(r["sku"]), str(r["store_id"]))
        by_series.setdefault(key, []).append((d, int(r["on_hand"])))

    movements: list[StockMovement] = []
    reconciliations: list[InventoryReconciliationResult] = []

    positive_receipts = 0
    negative_diffs = 0
    zero_stock_days = 0
    total_inferred_receipt_units = 0
    total_sales_units = 0
    transitions = 0

    for (sku, store_id) in sorted(by_series):
        series = sorted(by_series[(sku, store_id)], key=lambda x: x[0])
        prev_on_hand: int | None = None
        running = 0
        for idx, (d, observed_on_hand) in enumerate(series):
            if observed_on_hand == 0:
                zero_stock_days += 1
            units_sold = sales_map.get((sku, store_id, d), 0)
            total_sales_units += units_sold
            sod = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=UTC)
            eod = datetime(d.year, d.month, d.day, 23, 59, 0, tzinfo=UTC)
            rcpt_t = datetime(d.year, d.month, d.day, 6, 0, 0, tzinfo=UTC)
            sale_t = datetime(d.year, d.month, d.day, 20, 0, 0, tzinfo=UTC)

            if idx == 0:
                implied_opening = observed_on_hand + units_sold
                ik = f"{scenario_id}:opening:{sku}:{store_id}:{d.isoformat()}"
                movements.append(StockMovement(
                    movement_id=deterministic_uuid("mv", ik),
                    idempotency_key=ik,
                    sku=sku,
                    location_id=store_id,
                    business_date=d,
                    event_time=sod,
                    available_at=eod,
                    movement_type=MovementType.OPENING_BALANCE,
                    quantity=implied_opening,
                    source_ref=f"facts.stock_snapshot:{sku}:{store_id}:{d.isoformat()}",
                    evidence_origin=EvidenceOrigin.INFERRED,
                    note="implied opening = closing_on_hand + units_sold; prior PO/arrival unknown",
                    source_system=source_system,
                    world_version=wv,
                    scenario_id=scenario_id,
                ))
                running += implied_opening
            else:
                transitions += 1
                assert prev_on_hand is not None
                inferred_receipt = observed_on_hand - prev_on_hand + units_sold
                if inferred_receipt > 0:
                    positive_receipts += 1
                    total_inferred_receipt_units += inferred_receipt
                    ik = f"{scenario_id}:inferred_rcpt:{sku}:{store_id}:{d.isoformat()}"
                    movements.append(StockMovement(
                        movement_id=deterministic_uuid("mv", ik),
                        idempotency_key=ik,
                        sku=sku,
                        location_id=store_id,
                        business_date=d,
                        event_time=rcpt_t,
                        available_at=eod,
                        movement_type=MovementType.SUPPLIER_RECEIPT,
                        quantity=inferred_receipt,
                        source_ref=f"inferred_delta:{sku}:{store_id}:{d.isoformat()}",
                        evidence_origin=EvidenceOrigin.INFERRED,
                        note="inferred receipt = closing - prev_closing + units_sold; PO/supplier/arrival time unknown",
                        source_system=source_system,
                        world_version=wv,
                        scenario_id=scenario_id,
                    ))
                    running += inferred_receipt
                elif inferred_receipt < 0:
                    negative_diffs += 1

            if units_sold > 0:
                ik = f"{scenario_id}:sale:{sku}:{store_id}:{d.isoformat()}"
                movements.append(StockMovement(
                    movement_id=deterministic_uuid("mv", ik),
                    idempotency_key=ik,
                    sku=sku,
                    location_id=store_id,
                    business_date=d,
                    event_time=sale_t,
                    available_at=eod,
                    movement_type=MovementType.SALE,
                    quantity=-units_sold,
                    source_ref=f"facts.sales_daily:{sku}:{store_id}:{d.isoformat()}",
                    evidence_origin=EvidenceOrigin.OBSERVED,
                    source_system=source_system,
                    world_version=wv,
                    scenario_id=scenario_id,
                ))
                running -= units_sold

            reconciliations.append(reconcile_stock_balance(
                sku=sku,
                location_id=store_id,
                scenario_id=scenario_id,
                business_date=d,
                knowledge_cutoff=eod,
                expected_stock=running,
                observed_stock=observed_on_hand,
                world_version=wv,
                unknown_opening=(idx == 0),
            ))
            prev_on_hand = observed_on_hand

    stats = {
        "sku_store_series": len(by_series),
        "stock_observations": len(stock_rows),
        "transitions": transitions,
        "positive_inferred_receipts": positive_receipts,
        "negative_unexplained_differences": negative_diffs,
        "zero_closing_stock_days": zero_stock_days,
        "total_inferred_receipt_units": total_inferred_receipt_units,
        "total_sales_units": total_sales_units,
        "movements_generated": len(movements),
        "reconciliations_generated": len(reconciliations),
        "discrepancies": sum(1 for r in reconciliations if r.status == ReconciliationStatus.DISCREPANCY),
    }
    return ReconstructionOutput(
        movements=tuple(movements),
        reconciliations=tuple(reconciliations),
        stats=stats,
    )
