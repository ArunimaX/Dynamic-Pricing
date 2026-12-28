"""Unit tests for simulated business-clock override parsing."""
from datetime import UTC, datetime, timedelta, timezone

import pytest

from infra.clock import is_expired, parse_override


def test_parse_override_date_only_is_end_of_day_utc():
    assert parse_override("2026-12-06") == datetime(2026, 12, 6, 23, 59, 59, tzinfo=UTC)


def test_parse_override_naive_datetime_assumes_utc():
    assert parse_override("2026-12-06T23:59:00") == datetime(2026, 12, 6, 23, 59, 0, tzinfo=UTC)


def test_parse_override_aware_datetime_converts_to_utc():
    ist = timezone(timedelta(hours=5, minutes=30))
    dt = datetime(2026, 12, 7, 5, 29, 0, tzinfo=ist)
    assert parse_override(dt.isoformat()) == datetime(2026, 12, 6, 23, 59, 0, tzinfo=UTC)
    assert parse_override("2026-12-06T23:59:00Z") == datetime(2026, 12, 6, 23, 59, 0, tzinfo=UTC)


def test_parse_override_invalid_raises():
    with pytest.raises(ValueError):
        parse_override("not-a-date")


def test_is_expired_semantics():
    exp = datetime(2026, 12, 6, 23, 59, 0, tzinfo=UTC)
    assert not is_expired("PENDING", exp, exp - timedelta(seconds=1))
    assert is_expired("PENDING", exp, exp)
    assert is_expired("PENDING", exp, exp + timedelta(seconds=1))
    assert is_expired("EXPIRED", exp, exp - timedelta(days=30))
    assert not is_expired("APPROVED", exp, exp + timedelta(days=30))
    assert not is_expired("PENDING", exp, None)
