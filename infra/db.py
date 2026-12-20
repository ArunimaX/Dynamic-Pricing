"""Database access. One SQLAlchemy engine per database URL.

We use SQLAlchemy *Core* with plain SQL text (no ORM) so every query is visible and
easy to learn from. `engine.begin()` opens a transaction that commits on success and
rolls back on any exception.
"""
from functools import lru_cache

from sqlalchemy import Engine, create_engine

from infra.settings import get_settings


@lru_cache
def get_engine(url: str | None = None) -> Engine:
    return create_engine(url or get_settings().database_url, pool_pre_ping=True, future=True)
