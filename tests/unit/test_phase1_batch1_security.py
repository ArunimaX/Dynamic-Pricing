"""Phase 1 Security Remediation Batch 1 tests (SEC-001, SEC-003, SEC-004).

Covers fail-closed OIDC category authorization, mandatory OIDC delegated scope,
and production/staging database URL enforcement without any live Entra tenant.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

from api.main import create_app
from infra.db import get_engine
from infra.oidc import JWKSCache, OIDCAuthError, verify_entra_jwt
from infra.settings import (
    AuthConfigError,
    Settings,
    get_settings,
    resolve_validated_database_url,
    validate_auth_settings,
    validate_database_url,
)

TENANT_ID = "11111111-2222-3333-4444-555555555555"
ISSUER = f"https://login.microsoftonline.com/{TENANT_ID}/v2.0"
JWKS_URI = f"https://login.microsoftonline.com/{TENANT_ID}/discovery/v2.0/keys"
AUDIENCE = "api://uc4-dynamic-pricing"
REQUIRED_SCOPE = "pricing.readwrite"
PROD_DB_URL = "postgresql+psycopg://prod_svc:StrongProdSecret99@prod-db.internal:5432/uc4_prod?sslmode=verify-full&sslrootcert=system"


def _gen_rsa_keypair() -> tuple[Any, dict[str, Any]]:
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(priv.public_key()))
    jwk["use"] = "sig"
    jwk["alg"] = "RS256"
    return priv, jwk


def _mint_jwt(
    priv: Any,
    *,
    roles: list[str] | None = None,
    scp: Any = REQUIRED_SCOPE,
    oid: str = "oid-user-1",
    extra_claims: dict[str, Any] | None = None,
) -> str:
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "tid": TENANT_ID,
        "oid": oid,
        "sub": oid,
        "nbf": int((now - timedelta(minutes=1)).timestamp()),
        "exp": int((now + timedelta(minutes=15)).timestamp()),
        "roles": roles if roles is not None else ["PricingManager"],
    }
    if scp is not None:
        payload["scp"] = scp
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(payload, priv, algorithm="RS256", headers={"kid": "kid-1"})


def _base_oidc_kwargs(**overrides: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "app_env": "production",
        "auth_mode": "oidc",
        "database_url": PROD_DB_URL,
        "oidc_tenant_id": TENANT_ID,
        "oidc_client_id": "uc4-client",
        "oidc_audience": AUDIENCE,
        "oidc_issuer": ISSUER,
        "oidc_jwks_uri": JWKS_URI,
        "oidc_required_scope": REQUIRED_SCOPE,
        "oidc_category_map_json": json.dumps({"oid-oils": ["cooking_oils"]}),
    }
    out.update(overrides)
    return out


# ---------------------------------------------------------------------------
# SEC-001: Fail-closed OIDC category mapping & isolation across API layers
# ---------------------------------------------------------------------------


def test_sec001_missing_or_invalid_category_map_fails_closed():
    priv, jwk = _gen_rsa_keypair()
    cache = JWKSCache(JWKS_URI, fetch_fn=lambda _u, _t: {"keys": [{**jwk, "kid": "kid-1"}]})

    # Staging/production OIDC without OIDC_CATEGORY_MAP_JSON must fail startup validation
    for env in ("production", "staging"):
        s_missing = Settings(_env_file=None, **_base_oidc_kwargs(app_env=env, oidc_category_map_json=None))
        with pytest.raises(AuthConfigError, match="OIDC_CATEGORY_MAP_JSON"):
            validate_auth_settings(s_missing)

        # Defense-in-depth inside verify_entra_jwt
        with pytest.raises(OIDCAuthError) as exc:
            verify_entra_jwt(_mint_jwt(priv), s_missing, cache)
        assert exc.value.status_code == 503

        # Mixed wildcard + named category entry rejected at startup
        s_mixed = Settings(
            _env_file=None,
            **_base_oidc_kwargs(
                app_env=env,
                oidc_category_map_json=json.dumps({"pricing_manager": ["cooking_oils", "*"]}),
            ),
        )
        with pytest.raises(AuthConfigError, match="mix"):
            validate_auth_settings(s_mixed)

    # Even in development/testing, missing map grants EMPTY scope (never None/unrestricted)
    s_dev = Settings(_env_file=None, **_base_oidc_kwargs(app_env="development", oidc_category_map_json=None))
    actor, role, cats = verify_entra_jwt(_mint_jwt(priv, roles=["CategoryDirector"]), s_dev, cache)
    assert actor == "entra:oid-user-1"
    assert role == "category_director"
    assert cats == frozenset()


def test_sec001_unmapped_oid_and_unmapped_role_get_empty_scope_and_explicit_wildcard():
    priv, jwk = _gen_rsa_keypair()
    cache = JWKSCache(JWKS_URI, fetch_fn=lambda _u, _t: {"keys": [{**jwk, "kid": "kid-1"}]})

    s = Settings(
        _env_file=None,
        **_base_oidc_kwargs(
            oidc_category_map_json=json.dumps({
                "oid-dir": "*",
                "oid-dir-list": ["*"],
                "oid-empty": [],
                "oid-oils": ["cooking_oils"],
            })
        ),
    )

    # Unmapped oid AND unmapped role (pricing_manager not in map) -> EMPTY scope, NEVER None
    _, role1, cats1 = verify_entra_jwt(
        _mint_jwt(priv, oid="oid-unmapped", roles=["PricingManager"], extra_claims={"allowed_categories": ["*"], "categories": ["snacks"]}),
        s,
        cache,
    )
    assert role1 == "pricing_manager"
    assert cats1 == frozenset()

    # Empty array -> EMPTY scope
    _, _, cats_empty = verify_entra_jwt(_mint_jwt(priv, oid="oid-empty"), s, cache)
    assert cats_empty == frozenset()

    # Valid restricted user -> exact frozenset
    _, _, cats_oils = verify_entra_jwt(_mint_jwt(priv, oid="oid-oils"), s, cache)
    assert cats_oils == frozenset({"cooking_oils"})

    # Explicit server-side wildcard `"*"` and `["*"]` -> None (unrestricted)
    _, _, cats_wild_str = verify_entra_jwt(_mint_jwt(priv, oid="oid-dir", roles=["CategoryDirector"]), s, cache)
    _, _, cats_wild_list = verify_entra_jwt(_mint_jwt(priv, oid="oid-dir-list", roles=["CategoryDirector"]), s, cache)
    assert cats_wild_str is None
    assert cats_wild_list is None


def test_sec001_unmapped_or_restricted_oidc_user_cannot_access_other_category_via_api():
    priv, jwk = _gen_rsa_keypair()
    cache = JWKSCache(JWKS_URI, fetch_fn=lambda _u, _t: {"keys": [{**jwk, "kid": "kid-1"}]})
    s = Settings(
        _env_file=None,
        **_base_oidc_kwargs(oidc_category_map_json=json.dumps({"oid-oils": ["cooking_oils"]})),
    )

    snacks_id = uuid4()
    oils_id = uuid4()
    fake_rows = [
        {"recommendation_id": str(oils_id), "sku": "OIL-1", "category": "cooking_oils", "status": "PENDING", "selected_action": "HOLD_CURRENT_PRICE", "escalation_required": False},
        {"recommendation_id": str(snacks_id), "sku": "SNK-1", "category": "snacks", "status": "PENDING", "selected_action": "HOLD_CURRENT_PRICE", "escalation_required": True},
    ]

    def _filter_comm(_eng, **kw):
        cats = kw.get("allowed_categories")
        return fake_rows if cats is None else [r for r in fake_rows if r["category"] in cats]

    def _summary_comm(_eng, **kw):
        cats = kw.get("allowed_categories")
        rows = fake_rows if cats is None else [r for r in fake_rows if r["category"] in cats]
        return {
            "by_status": {"PENDING": len(rows)} if rows else {},
            "by_action": {"HOLD_CURRENT_PRICE": len(rows)} if rows else {},
            "total_recommendations": len(rows),
            "pending_escalations": 0,
            "awaiting_director": 0,
            "awaiting_manager": sum(1 for r in rows if not r["escalation_required"]),
            "legacy_escalations_needing_reconciliation": sum(1 for r in rows if r["escalation_required"]),
            "team_review_schema_available": True,
            "execution_status": "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
            "data_classification": "ESTIMATE",
        }

    with (
        patch("infra.auth.get_settings", return_value=s),
        patch("infra.settings.get_settings", return_value=s),
        patch("api.main.get_settings", return_value=s),
        patch("api.main.get_engine", return_value=MagicMock()),
        patch("api.main.commercial_decision_store.list_recommendations", side_effect=_filter_comm),
        patch("api.main.commercial_decision_store.summary", side_effect=_summary_comm),
        patch("api.main.commercial_decision_store.get_recommendation", return_value=fake_rows[1]),
        patch("api.main.commercial_decision_store.get_escalation_states", return_value={}),
        patch("api.main.commercial_decision_store.has_team_escalation_table", return_value=True),
    ):
        app = create_app(PROD_DB_URL, app_env="production", auth_mode="oidc", jwks_cache=cache)
        client = TestClient(app)

        # Unmapped user despite CategoryDirector role cannot see ANY list/summary/detail
        unmapped_tok = _mint_jwt(priv, oid="oid-unmapped", roles=["CategoryDirector"])
        h_unmapped = {"Authorization": f"Bearer {unmapped_tok}"}
        assert client.get("/api/me", headers=h_unmapped).json()["allowed_categories"] == []
        assert client.get("/api/commercial/recommendations", headers=h_unmapped).json()["items"] == []
        assert client.get("/api/commercial/summary", headers=h_unmapped).json()["total_recommendations"] == 0
        assert client.get(f"/api/commercial/recommendations/{snacks_id}", headers=h_unmapped).status_code == 404

        # Oils-restricted user cannot see snacks in list/summary/detail
        oils_tok = _mint_jwt(priv, oid="oid-oils", roles=["PricingManager"])
        h_oils = {"Authorization": f"Bearer {oils_tok}"}
        assert [r["sku"] for r in client.get("/api/commercial/recommendations", headers=h_oils).json()["items"]] == ["OIL-1"]
        assert client.get("/api/commercial/summary", headers=h_oils).json()["total_recommendations"] == 1
        assert client.get(f"/api/commercial/recommendations/{snacks_id}", headers=h_oils).status_code == 404


# ---------------------------------------------------------------------------
# SEC-003: Production & staging DATABASE_URL enforcement (zero dev fallback)
# ---------------------------------------------------------------------------


def test_sec003_rejects_missing_empty_and_dev_database_credentials_without_leaking(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    # 1. Missing DATABASE_URL in production & staging fails closed
    for env in ("production", "staging"):
        s_unset = Settings(_env_file=None, app_env=env, auth_mode="deny")
        with pytest.raises(AuthConfigError) as exc:
            resolve_validated_database_url(settings=s_unset)
        assert "uc4_local_dev" not in str(exc.value)

        # Setting ONLY TEST_DATABASE_URL must never satisfy production DATABASE_URL
        s_only_test = Settings(_env_file=None, app_env=env, auth_mode="deny", test_database_url=PROD_DB_URL)
        with pytest.raises(AuthConfigError, match="explicitly configured"):
            resolve_validated_database_url(settings=s_only_test)

        # Dev fallback password explicitly set in env still rejected & redacted
        dev_url = "postgresql+psycopg://uc4:uc4_local_dev@prod-db.internal:5432/uc4"
        s_dev_cred = Settings(_env_file=None, app_env=env, auth_mode="deny", database_url=dev_url)
        with pytest.raises(AuthConfigError) as exc_dev:
            resolve_validated_database_url(settings=s_dev_cred)
        assert "uc4_local_dev" not in str(exc_dev.value)
        assert "prod-db.internal" not in str(exc_dev.value)

    # 2. Empty string rejected in ALL environments
    for env in ("production", "staging", "development", "testing"):
        with pytest.raises(AuthConfigError, match="non-empty"):
            validate_database_url("", app_env=env, explicitly_configured=True)
        with pytest.raises(AuthConfigError, match="non-empty"):
            validate_database_url("   ", app_env=env, explicitly_configured=True)

    # 3. Valid explicit production URL allowed in create_app() and get_engine()
    assert resolve_validated_database_url(
        settings=Settings(_env_file=None, app_env="production", auth_mode="deny", database_url=PROD_DB_URL)
    ) == PROD_DB_URL

    # 4. get_engine() enforces validation before creating SQLAlchemy Engine
    get_settings.cache_clear()
    get_engine.cache_clear()
    try:
        with monkeypatch.context() as mp:
            mp.setenv("APP_ENV", "production")
            mp.setenv("AUTH_MODE", "deny")
            mp.setenv("DATABASE_URL", "postgresql+psycopg://uc4:uc4_local_dev@localhost:5433/uc4")
            get_settings.cache_clear()
            get_engine.cache_clear()

            with pytest.raises(AuthConfigError) as exc_app:
                create_app()
            assert "uc4_local_dev" not in str(exc_app.value)

            with pytest.raises(AuthConfigError) as exc_eng:
                get_engine()
            assert "uc4_local_dev" not in str(exc_eng.value)
    finally:
        get_settings.cache_clear()
        get_engine.cache_clear()

    # 5. Local development convenience default still works under APP_ENV=development
    s_dev = Settings(_env_file=None, app_env="development", auth_mode="demo")
    assert "uc4" in resolve_validated_database_url(settings=s_dev)


# ---------------------------------------------------------------------------
# SEC-004: Mandatory OIDC_REQUIRED_SCOPE in staging & production
# ---------------------------------------------------------------------------


def test_sec004_required_scope_enforced_at_startup_and_runtime():
    priv, jwk = _gen_rsa_keypair()
    cache = JWKSCache(JWKS_URI, fetch_fn=lambda _u, _t: {"keys": [{**jwk, "kid": "kid-1"}]})

    for env in ("production", "staging"):
        for empty_scope in (None, "", "   "):
            s_missing_scp = Settings(
                _env_file=None, **_base_oidc_kwargs(app_env=env, oidc_required_scope=empty_scope)
            )
            with pytest.raises(AuthConfigError, match="OIDC_REQUIRED_SCOPE"):
                validate_auth_settings(s_missing_scp)

            with pytest.raises(OIDCAuthError) as exc_rt:
                verify_entra_jwt(_mint_jwt(priv, scp="access_as_user"), s_missing_scp, cache)
            assert exc_rt.value.status_code == 503

    s_prod = Settings(_env_file=None, **_base_oidc_kwargs())
    assert validate_auth_settings(s_prod) == ("production", "oidc")

    # Missing scp claim rejected even when valid roles claim is present
    with pytest.raises(OIDCAuthError) as exc_no_scp:
        verify_entra_jwt(_mint_jwt(priv, roles=["CategoryDirector"], scp=None), s_prod, cache)
    assert exc_no_scp.value.status_code == 403

    # Unrelated or prefix-similar scope rejected
    for bad_scp in ("", "User.Read", f"{REQUIRED_SCOPE}_admin"):
        with pytest.raises(OIDCAuthError) as exc_bad_scp:
            verify_entra_jwt(_mint_jwt(priv, scp=bad_scp), s_prod, cache)
        assert exc_bad_scp.value.status_code == 403

    # Exact match and multi-scope token including required scope accepted
    for good_scp in (REQUIRED_SCOPE, f"User.Read {REQUIRED_SCOPE} offline_access"):
        actor, role, _ = verify_entra_jwt(_mint_jwt(priv, oid="oid-oils", scp=good_scp), s_prod, cache)
        assert actor == "entra:oid-oils"
        assert role == "pricing_manager"
