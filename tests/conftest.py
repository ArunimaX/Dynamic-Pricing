"""Shared pytest fixtures.

Integration tests use the separate `uc4_test` database: it is reset, migrated and
re-seeded once per test session, so tests never touch your demo data.
"""
import os

import pytest
from sqlalchemy import text

from infra.db import get_engine
from infra.settings import get_settings


def _require_test_db() -> bool:
    return os.environ.get("UC4_REQUIRE_TEST_DB", "").strip().lower() in {"1", "true", "yes"}


def _db_available(url: str) -> bool:
    try:
        with get_engine(url).connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


@pytest.fixture(scope="session")
def test_db_url() -> str:
    url = get_settings().test_database_url
    if not _db_available(url):
        msg = "test database not reachable — run `docker compose up -d`"
        if _require_test_db():
            pytest.fail(f"UC4_REQUIRE_TEST_DB=1 is set and {msg}")
        pytest.skip(msg)
    return url


@pytest.fixture(scope="session")
def seeded_db(test_db_url: str) -> str:
    """Fresh schema + mock world in the test database (once per session)."""
    from db.migrate import migrate
    from mockworld.load import load

    migrate(test_db_url, reset=True)
    load(test_db_url)
    return test_db_url
