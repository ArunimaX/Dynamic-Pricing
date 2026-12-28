"""Unit tests for Phase 2B bounded retry policy and error sanitization."""
import pytest

from contracts.events import FailureCategory
from infra.events.retry import (
    RetryPolicy,
    compute_backoff_seconds,
    is_retryable,
    sanitize_error_summary,
    should_dead_letter,
)


def test_retry_policy_validation():
    with pytest.raises(ValueError):
        RetryPolicy(max_attempts=0)
    with pytest.raises(ValueError):
        RetryPolicy(base_delay_seconds=-1)
    with pytest.raises(ValueError):
        RetryPolicy(base_delay_seconds=10, max_delay_seconds=5)
    with pytest.raises(ValueError):
        RetryPolicy(multiplier=0.5)


def test_exponential_backoff_and_bounds():
    pol = RetryPolicy(max_attempts=5, base_delay_seconds=2, max_delay_seconds=10, multiplier=2.0)
    assert compute_backoff_seconds(1, pol) == 2
    assert compute_backoff_seconds(2, pol) == 4
    assert compute_backoff_seconds(3, pol) == 8
    assert compute_backoff_seconds(4, pol) == 10
    assert compute_backoff_seconds(9, pol) == 10
    with pytest.raises(ValueError):
        compute_backoff_seconds(0, pol)


def test_retryable_vs_permanent_classification():
    pol = RetryPolicy(max_attempts=3)
    assert is_retryable(FailureCategory.RETRYABLE_DB) is True
    assert is_retryable(FailureCategory.RETRYABLE_CONSUMER) is True
    assert is_retryable(FailureCategory.LEASE_EXPIRED) is True
    assert is_retryable(FailureCategory.PERMANENT_CONTRACT) is False
    assert is_retryable(FailureCategory.UNSUPPORTED_VERSION) is False
    assert is_retryable(FailureCategory.IDEMPOTENCY_CONFLICT) is False

    assert should_dead_letter(1, FailureCategory.RETRYABLE_CONSUMER, pol) is False
    assert should_dead_letter(3, FailureCategory.RETRYABLE_CONSUMER, pol) is True
    assert should_dead_letter(1, FailureCategory.PERMANENT_CONTRACT, pol) is True


def test_sanitize_error_summary_redacts_secrets_and_truncates():
    msg = "DB failed password=supersecret token=abc123 bearer xyz987 dsn=postgresql://u:p@h/db"
    cleaned = sanitize_error_summary(msg)
    assert "supersecret" not in cleaned
    assert "abc123" not in cleaned
    assert "xyz987" not in cleaned
    assert "[REDACTED]" in cleaned

    long_msg = "x" * 600
    trunc = sanitize_error_summary(long_msg)
    assert len(trunc) == 400
    assert trunc.endswith("...")
