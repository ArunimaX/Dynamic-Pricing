"""Bounded deterministic retry policy and secret-safe error sanitization."""
from dataclasses import dataclass
import re

from contracts.events import RETRYABLE_CATEGORIES, FailureCategory

# Infrastructure engineering defaults (separate from commercial business policy)
_SECRET_PATTERNS = re.compile(
    r"(?i)(password|passwd|secret|token|authorization|bearer|api[_-]?key|dsn|psycopg)[\s:=]+[^\s,;'\"]+"
)
_MAX_SUMMARY_LEN = 400


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 5
    base_delay_seconds: int = 2
    max_delay_seconds: int = 300
    multiplier: float = 2.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.base_delay_seconds < 0:
            raise ValueError("base_delay_seconds must be >= 0")
        if self.max_delay_seconds < self.base_delay_seconds:
            raise ValueError("max_delay_seconds must be >= base_delay_seconds")
        if self.multiplier < 1.0:
            raise ValueError("multiplier must be >= 1.0")


DEFAULT_RETRY_POLICY = RetryPolicy()


def is_retryable(category: FailureCategory) -> bool:
    return category in RETRYABLE_CATEGORIES


def compute_backoff_seconds(attempt_count: int, policy: RetryPolicy = DEFAULT_RETRY_POLICY) -> int:
    """Deterministic bounded exponential backoff for a given 1-based attempt count."""
    if attempt_count < 1:
        raise ValueError("attempt_count must be >= 1")
    raw = policy.base_delay_seconds * (policy.multiplier ** (attempt_count - 1))
    return min(int(raw), policy.max_delay_seconds)


def should_dead_letter(
    attempt_count: int,
    category: FailureCategory,
    policy: RetryPolicy = DEFAULT_RETRY_POLICY,
) -> bool:
    if not is_retryable(category):
        return True
    return attempt_count >= policy.max_attempts


def sanitize_error_summary(message: str) -> str:
    """Strip potential secrets/tokens/connection strings and bound stored failure text."""
    cleaned = _SECRET_PATTERNS.sub(r"\1=[REDACTED]", str(message or "").strip())
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > _MAX_SUMMARY_LEN:
        return cleaned[: _MAX_SUMMARY_LEN - 3] + "..."
    return cleaned
