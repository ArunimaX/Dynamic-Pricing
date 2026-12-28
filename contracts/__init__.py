"""Typed contracts (DP-2): the ONE format every agent must output.

Agents never exchange free text. They emit `Recommendation` objects; humans answer with
a `DecisionRequest`. Phase 2A adds typed immutable inventory contracts consumed without
importing `mockworld`.
"""
from contracts.inventory import (
    INVENTORY_SCHEMA_VERSION,
    DataQualityStatus,
    EvidenceOrigin,
    InboundEtaRevision,
    InboundReceiptLink,
    InboundShipment,
    InboundStatus,
    InventoryLocation,
    InventoryQualityIssue,
    InventoryReconciliationResult,
    InventorySnapshot,
    LocationType,
    MovementType,
    ReconciliationStatus,
    ReservationStatus,
    StockMovement,
    StockReservation,
    TransferLane,
)
from contracts.models import (
    SCHEMA_VERSION,
    ActionType,
    ConstraintCheck,
    DecisionRequest,
    Evidence,
    ImpactKind,
    ImpactValue,
    NarrativeSource,
    Recommendation,
)

__all__ = [
    "SCHEMA_VERSION", "ActionType", "ConstraintCheck", "DecisionRequest",
    "Evidence", "ImpactKind", "ImpactValue", "NarrativeSource", "Recommendation",
    "INVENTORY_SCHEMA_VERSION", "DataQualityStatus", "EvidenceOrigin",
    "InboundEtaRevision", "InboundReceiptLink", "InboundShipment", "InboundStatus", "InventoryLocation",
    "InventoryQualityIssue", "InventoryReconciliationResult", "InventorySnapshot",
    "LocationType", "MovementType", "ReconciliationStatus", "ReservationStatus",
    "StockMovement", "StockReservation", "TransferLane",
]
