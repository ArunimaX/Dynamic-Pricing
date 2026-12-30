"""Unit tests for Phase 1 Security Remediation Batch 4:
- SEC-010: Bounded OIDC JWT clock-skew configuration and symmetric exp/nbf validation.
- SEC-006: Fail-closed SQL summary aggregation behavior for empty scopes.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from typing import Any
from unittest.mock import MagicMock, patch

from cryptography.hazmat.primitives.asymmetric import rsa
import jwt
from jwt.algorithms import RSAAlgorithm
import pytest

from api.main import create_app
from infra import (
    commercial_decision_store,
    commodity_recommendation_store,
    inventory_recommendation_store,
)
from infra.oidc import JWKSCache, OIDCAuthError, verify_entra_jwt
from infra.settings import (
    DEFAULT_OIDC_CLOCK_SKEW_SECONDS,
    MAX_OIDC_CLOCK_SKEW_SECONDS,
    AuthConfigError,
    Settings,
    get_settings,
    resolve_oidc_clock_skew,
    validate_auth_settings,
)

TENANT_ID = "11111111-2222-3333-4444-555555555555"
ISSUER = f"https://login.microsoftonline.com/{TENANT_ID}/v2.0"
JWKS_URI = f"https://login.microsoftonline.com/{TENANT_ID}/discovery/v2.0/keys"
AUDIENCE = "api://uc4-dynamic-pricing"
PROD_DB_URL = "postgresql+psycopg://prod_svc:StrongProd99@prod-db.internal:5432/uc4_prod?sslmode=verify-full&sslrootcert=system"


def _gen_rsa() -> tuple[Any, dict[str, Any]]:
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(priv.public_key()))
    jwk["use"] = "sig"
    jwk["alg"] = "RS256"
    jwk["kid"] = "kid-skew-1"
    return priv, jwk


def _oidc_settings(**overrides: Any) -> Settings:
    data: dict[str, Any] = {
        "app_env": "production",
        "auth_mode": "oidc",
        "database_url": PROD_DB_URL,
        "oidc_tenant_id": TENANT_ID,
        "oidc_client_id": "22222222-2222-2222-2222-222222222222",
        "oidc_audience": AUDIENCE,
        "oidc_issuer": ISSUER,
        "oidc_jwks_uri": JWKS_URI,
        "oidc_required_scope": "access_as_user",
        "oidc_category_map_json": '{"category_director": "*"}',
        "rate_limit_enabled": False,
    }
    data.update(overrides)
    return Settings(_env_file=None, **data)


def _mint(
    priv: Any,
    *,
    exp_offset: timedelta | None = timedelta(minutes=10),
    nbf_offset: timedelta | None = timedelta(seconds=0),
) -> str:
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "tid": TENANT_ID,
        "oid": "user-oid-skew",
        "scp": "access_as_user",
        "roles": ["CategoryDirector"],
        "iat": now,
    }
    if exp_offset is not None:
        payload["exp"] = now + exp_offset
    if nbf_offset is not None:
        payload["nbf"] = now + nbf_offset
    return jwt.encode(payload, priv, algorithm="RS256", headers={"kid": "kid-skew-1"})


# ---------------------------------------------------------------------------
# SEC-010: OIDC Clock-Skew Setting & Runtime Verification
# ---------------------------------------------------------------------------


def test_sec010_clock_skew_defaults_and_bounds_enforced_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    s_default = _oidc_settings()
    assert DEFAULT_OIDC_CLOCK_SKEW_SECONDS == 30
    assert MAX_OIDC_CLOCK_SKEW_SECONDS == 60
    assert s_default.oidc_clock_skew_seconds == 30
    assert resolve_oidc_clock_skew(s_default.oidc_clock_skew_seconds) == 30
    assert validate_auth_settings(s_default) == ("production", "oidc")

    for valid in (0, 1, 30, 60, "0", "30", "60"):
        assert resolve_oidc_clock_skew(valid) == int(valid)

    for invalid in (-1, -30, 61, 300, "", "  ", "abc", "30.5", "1_0", None, True, 12.5):
        with pytest.raises(AuthConfigError):
            resolve_oidc_clock_skew(invalid)
        bad_cfg = _oidc_settings(oidc_clock_skew_seconds=invalid)
        with pytest.raises(AuthConfigError):
            validate_auth_settings(bad_cfg)

    # Production create_app startup fails closed on invalid OIDC_CLOCK_SKEW_SECONDS env var
    get_settings.cache_clear()
    try:
        for bad_env in ("-5", "61", "notanint", ""):
            with monkeypatch.context() as mp:
                mp.setenv("APP_ENV", "production")
                mp.setenv("AUTH_MODE", "oidc")
                mp.setenv("DATABASE_URL", PROD_DB_URL)
                mp.setenv("OIDC_TENANT_ID", TENANT_ID)
                mp.setenv("OIDC_CLIENT_ID", "22222222-2222-2222-2222-222222222222")
                mp.setenv("OIDC_AUDIENCE", AUDIENCE)
                mp.setenv("OIDC_ISSUER", ISSUER)
                mp.setenv("OIDC_JWKS_URI", JWKS_URI)
                mp.setenv("OIDC_REQUIRED_SCOPE", "access_as_user")
                mp.setenv("OIDC_CATEGORY_MAP_JSON", '{"category_director":"*"}')
                mp.setenv("OIDC_CLOCK_SKEW_SECONDS", bad_env)
                get_settings.cache_clear()
                with pytest.raises(AuthConfigError):
                    create_app()
    finally:
        get_settings.cache_clear()


def test_sec010_jwt_exp_and_nbf_within_and_beyond_configured_skew() -> None:
    priv, jwk = _gen_rsa()
    cache = JWKSCache(JWKS_URI, fetch_fn=lambda _u, _t: {"keys": [jwk]})
    settings_30 = _oidc_settings(oidc_clock_skew_seconds=30)

    # 1. Token exp just within default 30s skew (-25s) -> accepted
    within_exp = _mint(priv, exp_offset=timedelta(seconds=-25), nbf_offset=timedelta(seconds=-60))
    actor_id, role, cats = verify_entra_jwt(within_exp, settings_30, cache)
    assert actor_id == "entra:user-oid-skew"
    assert role == "category_director"
    assert cats is None

    # 2. Token exp just beyond 30s skew (-35s) -> rejected 401
    beyond_exp = _mint(priv, exp_offset=timedelta(seconds=-35), nbf_offset=timedelta(seconds=-60))
    with pytest.raises(OIDCAuthError) as exc_exp:
        verify_entra_jwt(beyond_exp, settings_30, cache)
    assert exc_exp.value.status_code == 401
    assert "expired" in exc_exp.value.detail

    # 3. Token nbf just within 30s skew (+25s future) -> accepted
    within_nbf = _mint(priv, exp_offset=timedelta(minutes=5), nbf_offset=timedelta(seconds=25))
    assert verify_entra_jwt(within_nbf, settings_30, cache)[1] == "category_director"

    # 4. Token nbf just beyond 30s skew (+35s future) -> rejected 401
    beyond_nbf = _mint(priv, exp_offset=timedelta(minutes=5), nbf_offset=timedelta(seconds=35))
    with pytest.raises(OIDCAuthError) as exc_nbf:
        verify_entra_jwt(beyond_nbf, settings_30, cache)
    assert exc_nbf.value.status_code == 401
    assert "not yet valid" in exc_nbf.value.detail

    # 5. Upper-bound 60s skew accepts 55s drift but STILL rejects expired/immature tokens > 60s
    settings_60 = _oidc_settings(oidc_clock_skew_seconds=60)
    assert verify_entra_jwt(
        _mint(priv, exp_offset=timedelta(seconds=-55), nbf_offset=timedelta(seconds=55)),
        settings_60,
        cache,
    )[1] == "category_director"

    for bad_tok in (
        _mint(priv, exp_offset=timedelta(seconds=-65)),
        _mint(priv, nbf_offset=timedelta(seconds=65)),
        _mint(priv, exp_offset=None),
        _mint(priv, nbf_offset=None),
    ):
        with pytest.raises(OIDCAuthError) as exc_bnd:
            verify_entra_jwt(bad_tok, settings_60, cache)
        assert exc_bnd.value.status_code == 401

    # 6. Runtime verify_entra_jwt fails closed (503) if invalid skew config slips past startup
    bad_runtime = _oidc_settings(oidc_clock_skew_seconds=120)
    valid_tok = _mint(priv)
    with pytest.raises(OIDCAuthError) as exc_cfg:
        verify_entra_jwt(valid_tok, bad_runtime, cache)
    assert exc_cfg.value.status_code == 503


# ---------------------------------------------------------------------------
# SEC-006: Fail-closed Empty Category Scope in All Store Summary Functions
# ---------------------------------------------------------------------------


def test_sec006_empty_category_scope_returns_zero_summaries_fail_closed() -> None:
    fake_conn = MagicMock()
    fake_eng = MagicMock()
    fake_eng.connect.return_value.__enter__.return_value = fake_conn

    with patch("infra.commercial_decision_store.has_team_escalation_table", return_value=True):
        comm = commercial_decision_store.summary(fake_eng, allowed_categories=frozenset())
    assert comm["total_recommendations"] == 0
    assert comm["by_status"] == {}
    assert comm["pending_escalations"] == 0
    assert comm["awaiting_manager"] == 0
    assert comm["scoped"] is True

    fake_eng_unused = MagicMock()
    fake_eng_unused.connect.side_effect = AssertionError("empty scope must return zeros without scanning tables")

    inv = inventory_recommendation_store.summary(fake_eng_unused, allowed_categories=frozenset())
    assert inv["by_status"] == {}
    assert inv["by_action_type"] == {}
    assert inv["active_committed_units"] == 0
    assert inv["scoped"] is True

    cmd = commodity_recommendation_store.summary(fake_eng_unused, allowed_categories=frozenset())
    assert cmd["by_status"] == {}
    assert cmd["by_action"] == {}
    assert cmd["pending_escalations"] == 0
    assert cmd["instrument_count"] == 0
    assert cmd["quarantined_quotes"] == 0
    assert cmd["scoped"] is True
