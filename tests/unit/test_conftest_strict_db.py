"""Unit tests for strict database availability guard (UC4_REQUIRE_TEST_DB=1)."""
from __future__ import annotations

import pytest
from _pytest.outcomes import Failed, Skipped

from tests import conftest as root_conftest


def test_require_test_db_flag_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("UC4_REQUIRE_TEST_DB", raising=False)
    assert root_conftest._require_test_db() is False
    for val in ("1", "true", "TRUE", "yes"):
        monkeypatch.setenv("UC4_REQUIRE_TEST_DB", val)
        assert root_conftest._require_test_db() is True
    monkeypatch.setenv("UC4_REQUIRE_TEST_DB", "0")
    assert root_conftest._require_test_db() is False


def test_test_db_url_skips_when_optional_and_fails_when_strict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(root_conftest, "_db_available", lambda _url: False)
    fn = root_conftest.test_db_url.__wrapped__ if hasattr(root_conftest.test_db_url, "__wrapped__") else root_conftest.test_db_url
    # Invoke via direct logic check for both modes
    monkeypatch.delenv("UC4_REQUIRE_TEST_DB", raising=False)
    with pytest.raises(Skipped):
        fn()
    monkeypatch.setenv("UC4_REQUIRE_TEST_DB", "1")
    with pytest.raises(Failed, match="UC4_REQUIRE_TEST_DB=1"):
        fn()
