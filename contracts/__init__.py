"""Typed contracts (DP-2): the ONE format every agent must output.

Agents never exchange free text. They emit `Recommendation` objects; humans answer with
`ApprovalRecord` objects. Pydantic validates every field, so a malformed recommendation
is rejected before it can reach the database or the cockpit.
"""
from contracts.models import (
    SCHEMA_VERSION,
    ActionType,
    ApprovalOutcome,
    ApprovalRecord,
    ConstraintCheck,
    Evidence,
    ImpactKind,
    ImpactValue,
    NarrativeSource,
    Recommendation,
)

__all__ = [
    "SCHEMA_VERSION", "ActionType", "ApprovalOutcome", "ApprovalRecord", "ConstraintCheck",
    "Evidence", "ImpactKind", "ImpactValue", "NarrativeSource", "Recommendation",
]
