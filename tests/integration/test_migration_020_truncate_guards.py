"""Integration test for Migration 020 append-only TRUNCATE statement guards."""
import pytest
from sqlalchemy import text

from db import migrate as migrate_mod
from infra.db import get_engine


def test_migration_020_blocks_truncate_even_for_owner_and_preserves_reset(test_db_url):
    migrate_mod.migrate(test_db_url, reset=True)
    eng = get_engine(test_db_url)

    for tbl in ("commercial.recommendation", "audit.log", "commodity.market_quote"):
        with pytest.raises(Exception, match="TRUNCATE not allowed"):
            with eng.begin() as conn:
                conn.execute(text(f"TRUNCATE TABLE {tbl} CASCADE"))

    # Idempotent repeat returns no pending migrations
    assert migrate_mod.migrate(test_db_url, reset=False) == []

    # DROP SCHEMA ... CASCADE reset path still works cleanly
    reapplied = migrate_mod.migrate(test_db_url, reset=True)
    assert reapplied[-1] == "020_append_only_truncate_guards.sql"
