"""Unit tests for Phase 2B typed event contracts and canonical fingerprinting."""
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from pydantic import ValidationError
import pytest

from contracts.events import (
    CompetitiveRecommendationCreatedPayload,
    EventEnvelope,
    InventoryReceiptRecordedPayload,
    InventoryReservationChangedPayload,
    InventorySnapshotCreatedPayload,
    UnsupportedEventError,
    canonical_json,
    deserialize_payload,
)

SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64


def _comp_payload(**overrides) -> CompetitiveRecommendationCreatedPayload:
    base = dict(
        recommendation_id=uuid4(),
        cycle_id=uuid4(),
        sku="SNK-004",
        competitor_id="DISC",
        action="MATCH",
        current_price=Decimal("0.99"),
        proposed_price=Decimal("0.89"),
        currency="GBP",
        policy_version="policy.competitive@1.1.0",
        policy_sha256=SHA_A,
        recommendation_evidence_fingerprint=SHA_B,
        content_checksum=SHA_C,
    )
    base.update(overrides)
    return CompetitiveRecommendationCreatedPayload(**base)


def _envelope(payload=None, **overrides) -> EventEnvelope:
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    base = dict(
        event_id=uuid4(),
        event_type="competitive.recommendation.created.v1",
        schema_version="1.0.0",
        producer="agent:competitive",
        aggregate_type="recommendation",
        aggregate_id="sku=SNK-004|competitor=DISC",
        aggregate_version=1,
        occurred_at=t0,
        available_at=t0,
        correlation_id=uuid4(),
        idempotency_key="rec-snk-004-v1",
        world_version="w1-test",
        scenario_id="baseline",
        scope_key="sku=SNK-004|competitor=DISC",
        payload=payload or _comp_payload(),
        evidence_fingerprint=SHA_B,
    )
    base.update(overrides)
    return EventEnvelope(**base)


def test_all_four_payload_types_supported():
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    p1 = _comp_payload()
    assert deserialize_payload("competitive.recommendation.created.v1", "1.0.0", p1.model_dump()) == p1

    p2 = InventorySnapshotCreatedPayload(
        snapshot_id="snap-1", sku="OIL-001", location_id="ST-N01",
        physical_stock=100, reserved_stock=10, commercially_available=80,
        dq_status="OK", calculation_version="inv-engine@1.3.0", evidence_fingerprint=SHA_A,
    )
    e2 = _envelope(
        event_type="inventory.snapshot.created.v1", producer="engine:inventory",
        aggregate_type="inventory_snapshot", aggregate_id="OIL-001@ST-N01",
        idempotency_key="snap-1", scope_key="sku=OIL-001|loc=ST-N01", payload=p2,
    )
    assert e2.payload == p2

    p3 = InventoryReceiptRecordedPayload(
        shipment_id=uuid4(), movement_id=uuid4(), eta_revision_id=None,
        sku="SNK-004", destination_location_id="WH-01", received_qty=40, source_ref="po-1",
    )
    assert deserialize_payload("inventory.receipt.recorded.v1", "1.0.0", p3.model_dump()) == p3

    p4 = InventoryReservationChangedPayload(
        reservation_id=uuid4(), sku="SNK-004", location_id="ST-N01",
        quantity=20, previous_status="ACTIVE", new_status="RELEASED", source_ref="res-1",
    )
    e4 = _envelope(
        event_type="inventory.reservation.changed.v1", producer="service:inventory",
        aggregate_type="reservation", aggregate_id=str(p4.reservation_id),
        occurred_at=t0, available_at=t0, idempotency_key="res-rel-1",
        scope_key="sku=SNK-004|loc=ST-N01", payload=p4,
    )
    assert e4.payload == p4


def test_canonical_equivalence_across_tz_decimal_and_recorded_at():
    p_base = _comp_payload(current_price=Decimal("1.00"), proposed_price=Decimal("0.90"))
    p_equiv = _comp_payload(
        recommendation_id=p_base.recommendation_id,
        cycle_id=p_base.cycle_id,
        current_price=Decimal("1.0"),
        proposed_price=Decimal("0.900"),
    )
    t_utc = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    t_ist = t_utc.astimezone(timezone(timedelta(hours=5, minutes=30)))

    e1 = _envelope(payload=p_base, occurred_at=t_utc, available_at=t_utc, recorded_at=t_utc)
    e2 = _envelope(
        payload=p_equiv,
        event_id=uuid4(),
        correlation_id=uuid4(),
        occurred_at=t_ist,
        available_at=t_ist,
        recorded_at=t_utc + timedelta(hours=3),
    )
    assert e1.payload_fingerprint == e2.payload_fingerprint
    assert canonical_json({"b": 1, "a": 2}) == canonical_json({"a": 2, "b": 1})


def test_validation_rejections():
    with pytest.raises(ValidationError, match="unsupported event_type"):
        _envelope(event_type="unknown.event.v1")
    with pytest.raises(ValidationError, match="unsupported schema_version"):
        _envelope(schema_version="9.9.9")
    with pytest.raises(UnsupportedEventError):
        deserialize_payload("unknown.event.v1", "1.0.0", {})
    with pytest.raises(UnsupportedEventError):
        deserialize_payload("competitive.recommendation.created.v1", "2.0.0", {})
    with pytest.raises(ValueError, match="requires payload"):
        _envelope(payload=InventoryReservationChangedPayload(
            reservation_id=uuid4(), sku="SNK-004", location_id="ST-N01",
            quantity=10, new_status="ACTIVE", source_ref="r1",
        ))
    with pytest.raises(ValueError, match="timezone-aware"):
        _envelope(occurred_at=datetime(2026, 12, 1, 10, 0))
    with pytest.raises(ValueError, match="available_at must be >="):
        t0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
        _envelope(occurred_at=t0, available_at=t0 - timedelta(seconds=1))
    with pytest.raises(ValueError, match="blank"):
        _envelope(producer="   ")
    with pytest.raises(ValueError, match="floats are forbidden"):
        canonical_json({"x": 1.23})
    with pytest.raises(ValueError, match="non-finite"):
        canonical_json({"x": Decimal("NaN")})
    with pytest.raises(ValueError, match="payload_fingerprint does not match"):
        _envelope(payload_fingerprint="0" * 64)
