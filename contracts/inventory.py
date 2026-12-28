"""Typed Pydantic v2 contracts for Phase 2A Inventory Foundation.

All future inventory agents consume these contracts directly from the database
without ever importing `mockworld`. Every model is immutable (`frozen=True`) and
forbids undeclared fields (`extra="forbid"`).
"""
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from contracts.models import _Strict

INVENTORY_SCHEMA_VERSION = "1.0.0"


class LocationType(StrEnum):
    STORE = "STORE"
    WAREHOUSE = "WAREHOUSE"
    DISTRIBUTION_CENTRE = "DISTRIBUTION_CENTRE"


class MovementType(StrEnum):
    OPENING_BALANCE = "OPENING_BALANCE"
    SUPPLIER_RECEIPT = "SUPPLIER_RECEIPT"
    SALE = "SALE"
    TRANSFER_OUT = "TRANSFER_OUT"
    TRANSFER_IN = "TRANSFER_IN"
    RETURN = "RETURN"
    WASTE = "WASTE"
    SHRINKAGE = "SHRINKAGE"
    ADJUSTMENT = "ADJUSTMENT"
    REVERSAL = "REVERSAL"


class EvidenceOrigin(StrEnum):
    OBSERVED = "OBSERVED"
    INFERRED = "INFERRED"
    SCENARIO_FIXTURE = "SCENARIO_FIXTURE"


class ReservationStatus(StrEnum):
    ACTIVE = "ACTIVE"
    EXPIRED = "EXPIRED"
    RELEASED = "RELEASED"
    CONSUMED = "CONSUMED"


class InboundStatus(StrEnum):
    ORDERED = "ORDERED"
    CONFIRMED = "CONFIRMED"
    IN_TRANSIT = "IN_TRANSIT"
    DELAYED = "DELAYED"
    PARTIALLY_RECEIVED = "PARTIALLY_RECEIVED"
    RECEIVED = "RECEIVED"
    CANCELLED = "CANCELLED"


class DataQualityStatus(StrEnum):
    OK = "OK"
    WARNING = "WARNING"
    QUARANTINED = "QUARANTINED"
    RECONCILIATION_ERROR = "RECONCILIATION_ERROR"


class ReconciliationStatus(StrEnum):
    MATCHED = "MATCHED"
    DISCREPANCY = "DISCREPANCY"
    MISSING_OBSERVATION = "MISSING_OBSERVATION"
    UNKNOWN_OPENING = "UNKNOWN_OPENING"


class InventoryLocation(_Strict):
    location_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    location_type: LocationType
    region: str = Field(min_length=1)
    store_id: str | None = None
    is_active: bool = True
    source: str = Field(min_length=1)
    world_version: str = Field(min_length=1)
    scenario_id: str = Field(default="baseline", min_length=1)

    @model_validator(mode="after")
    def _store_link_matches_type(self) -> "InventoryLocation":
        if self.location_type == LocationType.STORE and not (self.store_id and self.store_id.strip()):
            raise ValueError("STORE location must link to a non-empty core.store.store_id")
        if self.location_type != LocationType.STORE and self.store_id is not None:
            raise ValueError("non-STORE location must not set store_id")
        return self


class TransferLane(_Strict):
    lane_id: str = Field(min_length=1)
    origin_location_id: str = Field(min_length=1)
    destination_location_id: str = Field(min_length=1)
    lead_time_days: int = Field(ge=0)
    max_capacity_units: int | None = Field(default=None, gt=0)
    case_pack_units: int = Field(default=1, gt=0)
    unit_transfer_cost: Decimal = Field(default=Decimal("0.0000"), ge=0)
    currency: str = Field(default="GBP", pattern=r"^[A-Z]{3}$")
    is_active: bool = True
    is_assumption: bool = True
    assumption_note: str | None = None
    source: str = Field(min_length=1)
    world_version: str = Field(min_length=1)
    scenario_id: str = Field(default="baseline", min_length=1)

    @field_validator("unit_transfer_cost")
    @classmethod
    def _finite_cost(cls, v: Decimal) -> Decimal:
        if not v.is_finite():
            raise ValueError("unit_transfer_cost must be finite")
        return v

    @model_validator(mode="after")
    def _no_self_transfer(self) -> "TransferLane":
        if self.origin_location_id == self.destination_location_id:
            raise ValueError("origin_location_id and destination_location_id must differ")
        return self


class StockMovement(_Strict):
    movement_id: UUID
    idempotency_key: str = Field(min_length=1)
    sku: str = Field(min_length=1)
    location_id: str = Field(min_length=1)
    business_date: date
    event_time: datetime
    available_at: datetime
    movement_type: MovementType
    quantity: int
    source_ref: str = Field(min_length=1)
    evidence_origin: EvidenceOrigin
    transfer_ref: str | None = None
    reverses_movement_id: UUID | None = None
    note: str | None = None
    source_system: str = Field(min_length=1)
    world_version: str = Field(min_length=1)
    scenario_id: str = Field(default="baseline", min_length=1)

    @model_validator(mode="after")
    def _validate_signs_times_and_links(self) -> "StockMovement":
        if self.available_at < self.event_time:
            raise ValueError("available_at must be >= event_time")
        mt, q = self.movement_type, self.quantity
        if mt == MovementType.OPENING_BALANCE and q < 0:
            raise ValueError("OPENING_BALANCE quantity must be >= 0")
        elif mt in (MovementType.SUPPLIER_RECEIPT, MovementType.TRANSFER_IN, MovementType.RETURN) and q <= 0:
            raise ValueError(f"{mt} quantity must be > 0")
        elif mt in (MovementType.SALE, MovementType.TRANSFER_OUT, MovementType.WASTE, MovementType.SHRINKAGE) and q >= 0:
            raise ValueError(f"{mt} quantity must be < 0")
        elif mt in (MovementType.ADJUSTMENT, MovementType.REVERSAL) and q == 0:
            raise ValueError(f"{mt} quantity must be non-zero")
        if (mt == MovementType.REVERSAL) != (self.reverses_movement_id is not None):
            raise ValueError("reverses_movement_id is required iff movement_type is REVERSAL")
        if (mt in (MovementType.TRANSFER_OUT, MovementType.TRANSFER_IN)) != bool(
            self.transfer_ref and self.transfer_ref.strip()
        ):
            raise ValueError("transfer_ref is required iff movement_type is TRANSFER_OUT or TRANSFER_IN")
        return self


class StockReservation(_Strict):
    reservation_id: UUID
    idempotency_key: str = Field(min_length=1)
    sku: str = Field(min_length=1)
    location_id: str = Field(min_length=1)
    quantity: int = Field(gt=0)
    created_at: datetime
    available_at: datetime
    expires_at: datetime | None = None
    released_at: datetime | None = None
    released_available_at: datetime | None = None
    consumed_at: datetime | None = None
    consumed_available_at: datetime | None = None
    purpose: str = Field(min_length=1)
    source_ref: str = Field(min_length=1)
    status: ReservationStatus
    source_system: str = Field(min_length=1)
    world_version: str = Field(min_length=1)
    scenario_id: str = Field(default="baseline", min_length=1)

    @model_validator(mode="after")
    def _validate_lifecycle(self) -> "StockReservation":
        if self.available_at < self.created_at:
            raise ValueError("available_at must be >= created_at")
        if self.expires_at is not None and self.expires_at <= self.created_at:
            raise ValueError("expires_at must be > created_at")
        if self.released_at is not None and self.consumed_at is not None:
            raise ValueError("reservation cannot be both released and consumed")
        if (self.status == ReservationStatus.RELEASED) != (self.released_at is not None):
            raise ValueError("RELEASED status requires released_at (and vice versa)")
        if (self.status == ReservationStatus.CONSUMED) != (self.consumed_at is not None):
            raise ValueError("CONSUMED status requires consumed_at (and vice versa)")
        if self.status == ReservationStatus.EXPIRED and self.expires_at is None:
            raise ValueError("EXPIRED status requires expires_at")
        if self.released_at is not None:
            if self.released_at < self.created_at:
                raise ValueError("released_at must be >= created_at")
            if self.released_available_at is None or self.released_available_at < self.released_at:
                raise ValueError("released_available_at must be set and >= released_at")
        if self.consumed_at is not None:
            if self.consumed_at < self.created_at:
                raise ValueError("consumed_at must be >= created_at")
            if self.consumed_available_at is None or self.consumed_available_at < self.consumed_at:
                raise ValueError("consumed_available_at must be set and >= consumed_at")
        return self


class InboundShipment(_Strict):
    shipment_id: UUID
    idempotency_key: str = Field(min_length=1)
    sku: str = Field(min_length=1)
    destination_location_id: str = Field(min_length=1)
    origin_location_id: str | None = None
    ordered_qty: int = Field(gt=0)
    expected_qty: int = Field(ge=0)
    received_qty: int = Field(default=0, ge=0)
    ordered_at: datetime
    expected_arrival: datetime
    actual_arrival: datetime | None = None
    available_at: datetime
    status: InboundStatus
    source_ref: str = Field(min_length=1)
    source_system: str = Field(min_length=1)
    world_version: str = Field(min_length=1)
    scenario_id: str = Field(default="baseline", min_length=1)

    @model_validator(mode="after")
    def _validate_shipment(self) -> "InboundShipment":
        if self.origin_location_id is not None and self.origin_location_id == self.destination_location_id:
            raise ValueError("origin_location_id and destination_location_id must differ")
        if self.expected_qty > self.ordered_qty:
            raise ValueError("expected_qty cannot exceed ordered_qty")
        if self.received_qty > self.ordered_qty:
            raise ValueError("received_qty cannot exceed ordered_qty")
        if self.available_at < self.ordered_at:
            raise ValueError("available_at must be >= ordered_at")
        if self.expected_arrival < self.ordered_at:
            raise ValueError("expected_arrival must be >= ordered_at")
        if self.actual_arrival is not None and self.actual_arrival < self.ordered_at:
            raise ValueError("actual_arrival must be >= ordered_at")
        if self.status == InboundStatus.RECEIVED and (self.received_qty <= 0 or self.actual_arrival is None):
            raise ValueError("RECEIVED shipment requires received_qty > 0 and actual_arrival")
        if self.status == InboundStatus.PARTIALLY_RECEIVED and not (0 < self.received_qty < self.expected_qty):
            raise ValueError("PARTIALLY_RECEIVED requires 0 < received_qty < expected_qty")
        return self


class InboundEtaRevision(_Strict):
    revision_id: UUID
    shipment_id: UUID
    expected_arrival: datetime
    expected_qty: int = Field(ge=0)
    received_qty: int = Field(default=0, ge=0)
    status: InboundStatus
    effective_at: datetime
    available_at: datetime
    reason: str | None = None
    source_ref: str = Field(min_length=1)
    is_initial: bool = False
    revision_kind: Literal["PLANNING", "RECEIPT"] = "PLANNING"

    @model_validator(mode="after")
    def _ordered_times(self) -> "InboundEtaRevision":
        if self.available_at < self.effective_at:
            raise ValueError("available_at must be >= effective_at")
        return self


class InboundReceiptLink(_Strict):
    """Explicit authoritative link binding an inbound shipment to its receipt movement and revision."""
    shipment_id: UUID
    movement_id: UUID
    received_qty: int = Field(gt=0)
    eta_revision_id: UUID | None = None


class InventoryQualityIssue(_Strict):
    code: str = Field(min_length=1)
    severity: str = Field(pattern=r"^(INFO|WARNING|ERROR)$")
    message: str = Field(min_length=1)
    sku: str | None = None
    location_id: str | None = None
    ref: str | None = None


class InventorySnapshot(_Strict):
    schema_version: str = INVENTORY_SCHEMA_VERSION
    snapshot_id: UUID
    sku: str = Field(min_length=1)
    location_id: str = Field(min_length=1)
    scenario_id: str = Field(default="baseline", min_length=1)
    business_cutoff: datetime
    knowledge_cutoff: datetime
    physical_stock: int
    reserved_stock: int = Field(ge=0)
    unavailable_stock: int = Field(ge=0)
    safety_stock: int = Field(default=0, ge=0)
    in_transit_out_qty: int = Field(default=0, ge=0)
    in_transit_in_qty: int = Field(default=0, ge=0)
    raw_atp: int
    usable_atp: int = Field(ge=0)
    commercially_available: int = Field(ge=0)
    confirmed_inbound_by_horizon: dict[str, int] = Field(default_factory=dict)
    data_quality_status: DataQualityStatus
    quality_issues: list[InventoryQualityIssue] = Field(default_factory=list)
    evidence_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    calculation_version: str = Field(min_length=1)
    source_system: str = Field(min_length=1)
    world_version: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_accounting(self) -> "InventorySnapshot":
        expected_raw = self.physical_stock - self.reserved_stock - self.unavailable_stock
        if self.raw_atp != expected_raw:
            raise ValueError(f"raw_atp {self.raw_atp} != physical - reserved - unavailable ({expected_raw})")
        if self.usable_atp != max(0, self.raw_atp):
            raise ValueError(f"usable_atp {self.usable_atp} != max(0, raw_atp)")
        expected_comm = max(0, self.usable_atp - self.safety_stock)
        if self.commercially_available != expected_comm:
            raise ValueError(f"commercially_available {self.commercially_available} != {expected_comm}")
        return self


class InventoryReconciliationResult(_Strict):
    reconciliation_id: UUID
    sku: str = Field(min_length=1)
    location_id: str = Field(min_length=1)
    scenario_id: str = Field(default="baseline", min_length=1)
    business_date: date
    knowledge_cutoff: datetime
    expected_stock: int
    observed_stock: int
    difference: int
    status: ReconciliationStatus
    reason: str = Field(min_length=1)
    evidence_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    world_version: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_diff(self) -> "InventoryReconciliationResult":
        if self.difference != self.observed_stock - self.expected_stock:
            raise ValueError("difference must equal observed_stock - expected_stock")
        return self
