"""Unit tests for Phase 1 Security Remediation Batch 2: PostgreSQL TLS verification."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from api.main import create_app
from infra.db import get_engine
from infra.settings import (
    AuthConfigError,
    Settings,
    get_settings,
    resolve_db_connect_args,
    resolve_validated_database_url,
    validate_database_url,
)

BASE_PROD_URL = "postgresql+psycopg://uc4_app:SecretPass99@db-prod.internal:5432/uc4"


def _write_ca_file(tmp_path: Path, name: str = "ca.pem") -> Path:
    ca_file = tmp_path / name
    ca_file.write_text(
        "-----BEGIN CERTIFICATE-----\nMIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8A\n-----END CERTIFICATE-----\n",
        encoding="utf-8",
    )
    return ca_file


def test_dev_and_testing_allow_loopback_without_tls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DB_SSLROOTCERT", raising=False)
    monkeypatch.delenv("PGSSLROOTCERT", raising=False)

    for env in ("development", "testing"):
        for candidate in (
            "postgresql+psycopg://uc4:uc4_local_dev@localhost:5433/uc4",
            "postgresql+psycopg://uc4:uc4_local_dev@127.0.0.1:5433/uc4?sslmode=disable",
            "postgresql+psycopg://uc4:uc4_local_dev@localhost:5433/uc4?sslmode=prefer",
        ):
            assert validate_database_url(candidate, app_env=env, explicitly_configured=True) == candidate
            s = Settings(_env_file=None, app_env=env, auth_mode="deny", database_url=candidate)
            safe_url, connect_args = resolve_db_connect_args(settings=s)
            assert safe_url == candidate
            assert connect_args == {}


@pytest.mark.parametrize("env", ["staging", "production"])
@pytest.mark.parametrize(
    "bad_query",
    [
        "",
        "?sslmode=",
        "?sslmode=disable",
        "?sslmode=allow",
        "?sslmode=prefer",
        "?sslmode=require",
        "?sslmode=verify-ca",
        "?sslmode=bogus",
        "?sslmode=verify-full&sslmode=disable",
        "?sslmode=verify-full&sslrootcert=",
    ],
)
def test_staging_and_prod_reject_insecure_or_missing_sslmode(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    env: str,
    bad_query: str,
) -> None:
    ca_file = _write_ca_file(tmp_path)
    monkeypatch.delenv("PGSSLROOTCERT", raising=False)
    url = f"{BASE_PROD_URL}{bad_query}"

    with pytest.raises(AuthConfigError) as exc:
        validate_database_url(
            url,
            app_env=env,
            explicitly_configured=True,
            db_sslrootcert=str(ca_file),
        )
    msg = str(exc.value)
    assert "SecretPass99" not in msg
    assert "db-prod.internal" not in msg
    assert str(ca_file) not in msg


@pytest.mark.parametrize("env", ["staging", "production"])
def test_staging_and_prod_require_valid_trusted_ca_certificate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    env: str,
) -> None:
    monkeypatch.delenv("DB_SSLROOTCERT", raising=False)
    monkeypatch.delenv("PGSSLROOTCERT", raising=False)

    verify_full_only = f"{BASE_PROD_URL}?sslmode=verify-full"

    # Missing CA root cert everywhere -> fail closed
    with pytest.raises(AuthConfigError, match="CA certificate"):
        validate_database_url(verify_full_only, app_env=env, explicitly_configured=True)

    # Nonexistent CA file -> fail closed without leaking file path
    missing_path = tmp_path / "does-not-exist-ca.pem"
    with pytest.raises(AuthConfigError) as exc_missing:
        validate_database_url(
            f"{verify_full_only}&sslrootcert={missing_path}",
            app_env=env,
            explicitly_configured=True,
        )
    assert str(missing_path) not in str(exc_missing.value)
    assert "SecretPass99" not in str(exc_missing.value)

    # Directory instead of file -> fail closed
    with pytest.raises(AuthConfigError, match="missing or unreadable"):
        validate_database_url(
            verify_full_only,
            app_env=env,
            explicitly_configured=True,
            db_sslrootcert=str(tmp_path),
        )

    # Empty CA file -> fail closed
    empty_file = tmp_path / "empty.pem"
    empty_file.write_text("   \n", encoding="utf-8")
    with pytest.raises(AuthConfigError, match="is empty"):
        validate_database_url(
            verify_full_only,
            app_env=env,
            explicitly_configured=True,
            db_sslrootcert=str(empty_file),
        )


@pytest.mark.parametrize("env", ["staging", "production"])
def test_staging_and_prod_accept_verify_full_with_url_env_or_system_ca(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    env: str,
) -> None:
    ca_file = _write_ca_file(tmp_path)
    monkeypatch.delenv("PGSSLROOTCERT", raising=False)

    # 1. URL sslmode=verify-full + sslrootcert=<file>
    url_with_ca = f"{BASE_PROD_URL}?sslmode=verify-full&sslrootcert={ca_file}"
    s_url_ca = Settings(_env_file=None, app_env=env, auth_mode="deny", database_url=url_with_ca)
    safe_url, connect_args = resolve_db_connect_args(settings=s_url_ca)
    assert safe_url == url_with_ca
    assert connect_args == {}

    # 2. URL sslmode=verify-full + DB_SSLROOTCERT=<file> passes connect_args["sslrootcert"]
    url_no_ca = f"{BASE_PROD_URL}?sslmode=verify-full"
    s_env_ca = Settings(
        _env_file=None,
        app_env=env,
        auth_mode="deny",
        database_url=url_no_ca,
        db_sslrootcert=str(ca_file),
    )
    safe_url2, connect_args2 = resolve_db_connect_args(settings=s_env_ca)
    assert safe_url2 == url_no_ca
    assert connect_args2 == {"sslrootcert": str(ca_file)}

    # 3. URL sslmode=verify-full + sslrootcert=system
    url_system = f"{BASE_PROD_URL}?sslmode=verify-full&sslrootcert=system"
    assert resolve_validated_database_url(
        settings=Settings(_env_file=None, app_env=env, auth_mode="deny", database_url=url_system)
    ) == url_system

    # 4. URL sslmode=verify-full + PGSSLROOTCERT=<file>
    monkeypatch.setenv("PGSSLROOTCERT", str(ca_file))
    s_pg_ca = Settings(_env_file=None, app_env=env, auth_mode="deny", database_url=url_no_ca)
    assert resolve_validated_database_url(settings=s_pg_ca) == url_no_ca


def test_get_engine_passes_db_sslrootcert_connect_args_and_create_app_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ca_file = _write_ca_file(tmp_path)
    get_settings.cache_clear()
    get_engine.cache_clear()
    try:
        with monkeypatch.context() as mp:
            mp.setenv("APP_ENV", "production")
            mp.setenv("AUTH_MODE", "deny")
            mp.setenv("DATABASE_URL", f"{BASE_PROD_URL}?sslmode=require")
            get_settings.cache_clear()
            get_engine.cache_clear()

            with pytest.raises(AuthConfigError) as exc_app:
                create_app()
            assert "SecretPass99" not in str(exc_app.value)
            assert "db-prod.internal" not in str(exc_app.value)

            with pytest.raises(AuthConfigError) as exc_eng:
                get_engine()
            assert "SecretPass99" not in str(exc_eng.value)

        with monkeypatch.context() as mp:
            mp.setenv("APP_ENV", "production")
            mp.setenv("AUTH_MODE", "deny")
            mp.setenv("DATABASE_URL", f"{BASE_PROD_URL}?sslmode=verify-full")
            mp.setenv("DB_SSLROOTCERT", str(ca_file))
            get_settings.cache_clear()
            get_engine.cache_clear()

            with patch("infra.db.create_engine") as mock_create:
                get_engine()
                mock_create.assert_called_once_with(
                    f"{BASE_PROD_URL}?sslmode=verify-full",
                    pool_pre_ping=True,
                    future=True,
                    connect_args={"sslrootcert": str(ca_file)},
                )
    finally:
        get_settings.cache_clear()
        get_engine.cache_clear()
