"""DP-2: invalid recommendations must be rejected by the contract itself."""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from contracts import (
    ActionType, ApprovalOutcome, ApprovalRecord, Evidence, ImpactKind, ImpactValue, Recommendation,
)

NOW = datetime(2026, 11, 29, tzinfo=UTC)


def impact(**kw):
    base = dict(option_name="MATCH", metric="gross_margin", kind=ImpactKind.ESTIMATE,
                p10=Decimal("10"), p50=Decimal("20"), p90=Decimal("30"), unit="GBP",
                method="monte_carlo", model_version="engines.competitive@1", as_of=NOW)
    return ImpactValue(**{**base, **kw})


def rec(**kw):
    base = dict(id=uuid4(), cycle_id=uuid4(), agent="competitive",
                action_type=ActionType.COMPETITIVE_RESPONSE, scope_key="sku=OIL-001|competitor=DISC",
                scope={"sku": "OIL-001"}, proposal={"recommended_option": "MATCH"},
                expected_impact=[impact()], evidence=[Evidence(kind="table_snapshot", ref="facts.competitor_price")],
                constraints_checked=[], confidence=0.8, model_versions=["engines.competitive@1"],
                data_snapshot_id="w1-abc", as_of_date=date(2026, 11, 29), expires_at=NOW + timedelta(days=7))
    return Recommendation(**{**base, **kw})


def test_valid_recommendation_round_trips_through_json():
    r = rec()
    assert Recommendation.model_validate_json(r.model_dump_json()) == r


def test_unknown_action_type_rejected():
    with pytest.raises(ValidationError):
        rec(action_type="DROP_ALL_PRICES")


def test_extra_fields_rejected():
    with pytest.raises(ValidationError):
        rec(secret_field=1)


def test_confidence_must_be_between_0_and_1():
    with pytest.raises(ValidationError):
        rec(confidence=1.5)


def test_needs_at_least_one_impact_and_evidence():
    with pytest.raises(ValidationError):
        rec(expected_impact=[])
    with pytest.raises(ValidationError):
        rec(evidence=[])


def test_agent_cannot_claim_actuals():
    with pytest.raises(ValidationError, match="ESTIMATE"):
        rec(expected_impact=[impact(kind=ImpactKind.SIMULATED_ACTUAL)])


def test_impact_range_must_be_ordered():
    with pytest.raises(ValidationError):
        impact(p10=Decimal("25"))
    with pytest.raises(ValidationError):
        impact(p90=Decimal("5"))


def test_unknown_metric_rejected():
    with pytest.raises(ValidationError):
        impact(metric="vibes")


def test_recommendation_is_immutable():
    r = rec()
    with pytest.raises(ValidationError):
        r.confidence = 0.1


def test_approval_requires_reason_and_checksum():
    ok = dict(id=uuid4(), recommendation_id=uuid4(), actor="cm", outcome=ApprovalOutcome.APPROVED,
              reason="  looks right  ", shown_checksum="a" * 64, decided_at=NOW)
    assert ApprovalRecord(**ok).reason == "looks right"
    with pytest.raises(ValidationError):
        ApprovalRecord(**{**ok, "reason": "  "})
    with pytest.raises(ValidationError):
        ApprovalRecord(**{**ok, "shown_checksum": "not-a-hash"})
