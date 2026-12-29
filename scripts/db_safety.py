"""Safe, ownership-tracked disposable PostgreSQL database lifecycle helpers (UC4 Phase 5.1-R3B.3V).

Guarantees:
- Only allows local loopback disposable PostgreSQL 16 instances.
- Validates database identifiers strictly (`^[a-z][a-z0-9_]{2,55}$`) and always quotes via `psycopg.sql.Identifier`.
- Generates unique per-run database names (`<prefix>_<utc_ts>_<hex8>`).
- Never drops, truncates, or terminates sessions on an existing database during initialization.
- Fails safely with `DatabaseCollisionError` if a target name already exists.
- Tracks `created=True` ONLY after `CREATE DATABASE` succeeds; `cleanup()` drops ONLY owned databases.
"""
from __future__ import annotations

from datetime import UTC, datetime
import re
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import uuid4

import psycopg
from psycopg import sql

_SAFE_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{2,55}$")
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class DatabaseSafetyError(RuntimeError):
    """Base error for unsafe disposable database operations."""


class DatabaseCollisionError(DatabaseSafetyError):
    """Raised when a target secondary database name already exists."""


class NonDisposableHostError(DatabaseSafetyError):
    """Raised when a database URL does not target a local disposable PG 16 instance."""


def is_safe_ident(name: str) -> bool:
    return bool(_SAFE_IDENT_RE.fullmatch(name))


def validate_db_name(name: str) -> str:
    if not is_safe_ident(name):
        raise DatabaseSafetyError(f"unsafe database identifier: {name!r}")
    return name


def generate_unique_db_name(prefix: str = "uc4_r3b3v_sec") -> str:
    clean = re.sub(r"[^a-z0-9_]", "_", prefix.lower()).strip("_")
    if not clean or not clean[0].isalpha():
        clean = f"db_{clean}" if clean else "uc4_sec"
    ts = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    # PG identifier max length is 63 chars; keep well under 55.
    head = clean[:32].rstrip("_")
    name = f"{head}_{ts}_{uuid4().hex[:8]}"
    return validate_db_name(name)


def derive_admin_url(db_url: str) -> str:
    parsed = urlparse(db_url)
    return urlunparse(parsed._replace(path="/postgres")).replace("postgresql+psycopg://", "postgresql://")


def derive_db_url(base_url: str, db_name: str) -> str:
    validate_db_name(db_name)
    parsed = urlparse(base_url)
    return urlunparse(parsed._replace(path=f"/{db_name}"))


def verify_disposable_pg_instance(db_url: str, *, expected_major: int = 16) -> dict[str, Any]:
    parsed = urlparse(db_url)
    host = (parsed.hostname or "").lower()
    if host not in _LOCAL_HOSTS:
        raise NonDisposableHostError(
            f"refusing disposable database management on non-loopback host {host!r}"
        )
    admin_url = derive_admin_url(db_url)
    with psycopg.connect(admin_url, autocommit=True) as conn:
        row = conn.execute(
            "SELECT current_setting('server_version_num')::int, pg_is_in_recovery(), version()"
        ).fetchone()
        if row is None:
            raise DatabaseSafetyError("failed to inspect PostgreSQL instance metadata")
        ver_num, in_recovery, ver_text = int(row[0]), bool(row[1]), str(row[2])
        major = ver_num // 10000
        if major != expected_major:
            raise NonDisposableHostError(
                f"expected disposable PostgreSQL {expected_major}, got major version {major}"
            )
        if in_recovery:
            raise NonDisposableHostError("refusing disposable database management on standby/recovery node")
        return {
            "host": host,
            "port": parsed.port,
            "major_version": major,
            "server_version_num": ver_num,
            "in_recovery": in_recovery,
            "version": ver_text,
        }


def database_exists(admin_url: str, db_name: str) -> bool:
    validate_db_name(db_name)
    with psycopg.connect(admin_url, autocommit=True) as conn:
        return conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s",
            (db_name,),
        ).fetchone() is not None


class OwnedDatabaseHandle:
    """Context manager creating a brand-new owned database without ever clobbering existing DBs."""

    def __init__(
        self,
        base_db_url: str,
        *,
        db_name: str | None = None,
        prefix: str = "uc4_r3b3v_sec",
        expected_major: int = 16,
    ) -> None:
        self.base_db_url = base_db_url
        self.admin_url = derive_admin_url(base_db_url)
        self.db_name = validate_db_name(db_name) if db_name is not None else generate_unique_db_name(prefix)
        self.db_url = derive_db_url(base_db_url, self.db_name)
        self.expected_major = expected_major
        self.instance_info: dict[str, Any] = {}
        self.created = False
        self.cleaned_up = False

    def create(self) -> str:
        self.instance_info = verify_disposable_pg_instance(
            self.base_db_url, expected_major=self.expected_major
        )
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            exists = conn.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s",
                (self.db_name,),
            ).fetchone()
            if exists is not None:
                raise DatabaseCollisionError(
                    f"secondary database {self.db_name!r} already exists; refusing to drop or terminate it"
                )
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(self.db_name)))
            self.created = True
        return self.db_url

    def cleanup(self) -> bool:
        """Drop this database ONLY if created and owned by this handle."""
        if not self.created or self.cleaned_up:
            return False
        validate_db_name(self.db_name)
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = %s AND pid <> pg_backend_pid()
                """,
                (self.db_name,),
            )
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(self.db_name)))
        self.cleaned_up = True
        return True

    def __enter__(self) -> "OwnedDatabaseHandle":
        self.create()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.cleanup()
