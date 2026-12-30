"""Phase 7B-1 comprehensive unit & FastAPI tests for dual-mode auth and Entra ID JWT validation.

Uses locally generated RSA keypairs and mocked JWKS responses — zero external network calls,
zero live Microsoft tenant, and zero database writes required.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

from api.main import create_app
from infra.auth import DEMO_HEADER, DEMO_PRINCIPALS, Principal, authorize_decision
from infra.oidc import JWKSCache, OIDCAuthError, verify_entra_jwt
from infra.settings import AuthConfigError, Settings, validate_auth_settings

TENANT_ID = "11111111-2222-3333-4444-555555555555"
OTHER_TENANT_ID = "99999999-8888-7777-6666-555555555555"
ISSUER = f"https://login.microsoftonline.com/{TENANT_ID}/v2.0"
JWKS_URI = f"https://login.microsoftonline.com/{TENANT_ID}/discovery/v2.0/keys"
AUDIENCE = "api://uc4-dynamic-pricing"
REQUIRED_SCOPE = "access_as_user"


def _gen_rsa_keypair() -> tuple[Any, dict[str, Any]]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_dict = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk_dict["use"] = "sig"
    jwk_dict["alg"] = "RS256"
    return private_key, jwk_dict


def _make_jwks(kid: str, jwk_dict: dict[str, Any]) -> dict[str, Any]:
    return {"keys": [{**jwk_dict, "kid": kid}]}


def _oidc_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "app_env": "production",
        "auth_mode": "oidc",
        "oidc_tenant_id": TENANT_ID,
        "oidc_client_id": "uc4-client",
        "oidc_audience": AUDIENCE,
        "oidc_issuer": ISSUER,
        "oidc_jwks_uri": JWKS_URI,
        "oidc_required_scope": REQUIRED_SCOPE,
        "oidc_category_map_json": json.dumps({
            "category_director": "*",
            "pricing_manager": "*",
            "employee_contributor": ["cooking_oils", "snacks"],
            "viewer": ["cooking_oils"],
        }),
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


def _mint_jwt(
    private_key: Any,
    *,
    kid: str = "kid-1",
    iss: str = ISSUER,
    aud: str = AUDIENCE,
    tid: str = TENANT_ID,
    roles: list[str] | None = None,
    scp: str = REQUIRED_SCOPE,
    oid: str = "user-oid-001",
    expires_delta: timedelta = timedelta(minutes=15),
    alg: str = "RS256",
) -> str:
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "iss": iss,
        "aud": aud,
        "tid": tid,
        "oid": oid,
        "sub": oid,
        "nbf": int((now - timedelta(minutes=1)).timestamp()),
        "exp": int((now + expires_delta).timestamp()),
        "scp": scp,
        "roles": roles if roles is not None else ["PricingManager"],
    }
    return jwt.encode(payload, private_key, algorithm=alg, headers={"kid": kid})


# ---------------------------------------------------------------------------
# 1–8. Mode & configuration safety tests
# ---------------------------------------------------------------------------


def test_01_02_03_development_modes_allowed() -> None:
    s_demo = Settings(_env_file=None, app_env="development", auth_mode="demo")
    assert validate_auth_settings(s_demo) == ("development", "demo")

    s_deny = Settings(_env_file=None, app_env="development", auth_mode="deny")
    assert validate_auth_settings(s_deny) == ("development", "deny")

    s_oidc = _oidc_settings(app_env="development")
    assert validate_auth_settings(s_oidc) == ("development", "oidc")


def test_04_testing_profile_allowed() -> None:
    for mode in ("demo", "deny"):
        s = Settings(_env_file=None, app_env="testing", auth_mode=mode)
        assert validate_auth_settings(s) == ("testing", mode)
    assert validate_auth_settings(_oidc_settings(app_env="testing")) == ("testing", "oidc")


def test_05_production_and_staging_reject_demo_mode() -> None:
    for env in ("production", "staging"):
        s = Settings(_env_file=None, app_env=env, auth_mode="demo")
        with pytest.raises(AuthConfigError, match="forbidden"):
            validate_auth_settings(s)
        with pytest.raises(AuthConfigError):
            create_app(
                "postgresql+psycopg://unused/unused?sslmode=verify-full&sslrootcert=system",
                app_env=env,
                auth_mode="demo",
            )


def test_06_missing_env_defaults_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("AUTH_MODE", raising=False)
    s = Settings(_env_file=None)
    assert s.app_env == "production"
    assert s.auth_mode == "deny"
    assert validate_auth_settings(s) == ("production", "deny")


def test_07_incomplete_and_unsafe_oidc_config_rejected() -> None:
    incomplete = Settings(_env_file=None, app_env="production", auth_mode="oidc", oidc_tenant_id=TENANT_ID)
    with pytest.raises(AuthConfigError, match="incomplete OIDC"):
        validate_auth_settings(incomplete)

    http_issuer = _oidc_settings(oidc_issuer=f"http://login.microsoftonline.com/{TENANT_ID}/v2.0")
    with pytest.raises(AuthConfigError, match="https://"):
        validate_auth_settings(http_issuer)

    common_issuer = _oidc_settings(oidc_issuer="https://login.microsoftonline.com/common/v2.0")
    with pytest.raises(AuthConfigError, match="tenant-specific"):
        validate_auth_settings(common_issuer)


def test_08_no_silent_fallback_from_oidc_or_deny() -> None:
    deny_app = create_app(
        "postgresql+psycopg://unused/unused?sslmode=verify-full&sslrootcert=system",
        app_env="production",
        auth_mode="deny",
    )
    deny_client = TestClient(deny_app)
    r = deny_client.get("/api/me", headers={DEMO_HEADER: "demo.category.director"})
    assert r.status_code == 403


# ---------------------------------------------------------------------------
# 9–12. Demo identity tests
# ---------------------------------------------------------------------------


def test_09_10_11_demo_principal_validation() -> None:
    app = create_app("postgresql+psycopg://unused/unused", app_env="development", auth_mode="demo")
    client = TestClient(app)

    ok = client.get("/api/me", headers={DEMO_HEADER: "demo.oils.manager"})
    assert ok.status_code == 200
    body = ok.json()
    assert body["actor_id"] == "simulated:demo.oils.manager"
    assert body["allowed_categories"] == ["cooking_oils"]
    assert body["auth_mode"] == "demo"
    assert body["available_demo_principals"] == sorted(DEMO_PRINCIPALS.keys())

    bad = client.get("/api/me", headers={DEMO_HEADER: "admin.evil"})
    assert bad.status_code == 403

    empty = client.get("/api/me", headers={DEMO_HEADER: "   "})
    assert empty.status_code == 403


def test_12_demo_role_and_category_restrictions_preserved() -> None:
    from fastapi import HTTPException

    viewer = DEMO_PRINCIPALS["demo.viewer"]
    with pytest.raises(HTTPException) as exc1:
        authorize_decision(viewer, "cooking_oils")
    assert exc1.value.status_code == 403

    oils = DEMO_PRINCIPALS["demo.oils.manager"]
    authorize_decision(oils, "cooking_oils")
    with pytest.raises(HTTPException) as exc2:
        authorize_decision(oils, "beverages")
    assert exc2.value.status_code == 403


# ---------------------------------------------------------------------------
# 13–24. Entra ID JWT validation tests (local RSA keys, mocked JWKS)
# ---------------------------------------------------------------------------


def test_13_to_20_jwt_claims_and_errors() -> None:
    priv, pub_jwk = _gen_rsa_keypair()
    other_priv, _ = _gen_rsa_keypair()
    cache = JWKSCache(JWKS_URI, fetch_fn=lambda _u, _t: _make_jwks("kid-1", pub_jwk))
    settings = _oidc_settings()

    # 13. Valid token
    tok = _mint_jwt(priv, roles=["CategoryDirector"])
    actor_id, role, cats = verify_entra_jwt(tok, settings, cache)
    assert actor_id == "entra:user-oid-001"
    assert role == "category_director"
    assert cats is None

    # 14. Invalid signature
    bad_sig = _mint_jwt(other_priv)
    with pytest.raises(OIDCAuthError) as exc:
        verify_entra_jwt(bad_sig, settings, cache)
    assert exc.value.status_code == 401

    # 15. Expired token
    expired = _mint_jwt(priv, expires_delta=timedelta(minutes=-5))
    with pytest.raises(OIDCAuthError) as exc:
        verify_entra_jwt(expired, settings, cache)
    assert exc.value.status_code == 401

    # 16. Invalid issuer
    bad_iss = _mint_jwt(priv, iss="https://evil.example/issuer")
    with pytest.raises(OIDCAuthError) as exc:
        verify_entra_jwt(bad_iss, settings, cache)
    assert exc.value.status_code == 401

    # 17. Invalid audience
    bad_aud = _mint_jwt(priv, aud="api://other-app")
    with pytest.raises(OIDCAuthError) as exc:
        verify_entra_jwt(bad_aud, settings, cache)
    assert exc.value.status_code == 401

    # 18. Wrong tenant
    bad_tid = _mint_jwt(priv, tid=OTHER_TENANT_ID)
    with pytest.raises(OIDCAuthError) as exc:
        verify_entra_jwt(bad_tid, settings, cache)
    assert exc.value.status_code == 401

    # 19. Missing required scope
    no_scope = _mint_jwt(priv, scp="read_only")
    with pytest.raises(OIDCAuthError) as exc:
        verify_entra_jwt(no_scope, settings, cache)
    assert exc.value.status_code == 403

    # 20. Insufficient / unmapped application role
    bad_role = _mint_jwt(priv, roles=["RandomGroup"])
    with pytest.raises(OIDCAuthError) as exc:
        verify_entra_jwt(bad_role, settings, cache)
    assert exc.value.status_code == 403


def test_21_22_23_jwks_unknown_kid_outage_and_rotation() -> None:
    priv1, jwk1 = _gen_rsa_keypair()
    priv2, jwk2 = _gen_rsa_keypair()
    settings = _oidc_settings()

    # 21. Unknown signing key -> 401
    cache_static = JWKSCache(
        JWKS_URI, refresh_cooldown_seconds=0, fetch_fn=lambda _u, _t: _make_jwks("kid-1", jwk1)
    )
    tok_unknown = _mint_jwt(priv2, kid="kid-unknown")
    with pytest.raises(OIDCAuthError) as exc:
        verify_entra_jwt(tok_unknown, settings, cache_static)
    assert exc.value.status_code == 401

    # 22. JWKS outage -> 503
    def _fail_fetch(_u: str, _t: float) -> dict[str, Any]:
        raise OIDCAuthError(503, "identity provider signing keys unavailable")

    cache_down = JWKSCache(JWKS_URI, fetch_fn=_fail_fetch)
    with pytest.raises(OIDCAuthError) as exc:
        verify_entra_jwt(_mint_jwt(priv1, kid="kid-1"), settings, cache_down)
    assert exc.value.status_code == 503

    # 23. Key rotation: starts with kid-1, rotates to kid-2 on unknown kid refresh
    calls = 0
    now_t = 100.0

    def _rotating_fetch(_u: str, _t: float) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return _make_jwks("kid-1", jwk1) if calls == 1 else _make_jwks("kid-2", jwk2)

    cache_rot = JWKSCache(
        JWKS_URI,
        refresh_cooldown_seconds=10,
        fetch_fn=_rotating_fetch,
        clock_fn=lambda: now_t,
    )
    assert verify_entra_jwt(_mint_jwt(priv1, kid="kid-1"), settings, cache_rot)[1] == "pricing_manager"
    now_t += 60.0
    assert verify_entra_jwt(_mint_jwt(priv2, kid="kid-2"), settings, cache_rot)[1] == "pricing_manager"
    assert calls == 2


def test_24_oidc_mode_ignores_demo_header_and_hides_demo_list() -> None:
    priv, pub_jwk = _gen_rsa_keypair()
    cache = JWKSCache(JWKS_URI, fetch_fn=lambda _u, _t: _make_jwks("kid-1", pub_jwk))
    settings = _oidc_settings()

    with patch("infra.auth.get_settings", return_value=settings), patch(
        "infra.settings.get_settings", return_value=settings
    ), patch("api.main.get_settings", return_value=settings):
        app = create_app(
            "postgresql+psycopg://unused/unused?sslmode=verify-full&sslrootcert=system",
            app_env="production",
            auth_mode="oidc",
            jwks_cache=cache,
        )
        client = TestClient(app)

        # Demo header without Bearer token MUST fail with 401
        r_no_tok = client.get("/api/me", headers={DEMO_HEADER: "demo.category.director"})
        assert r_no_tok.status_code == 401

        # Valid Viewer JWT with spoofed director demo header MUST stay viewer (never escalated!)
        tok = _mint_jwt(priv, roles=["Viewer"])
        r_ok = client.get(
            "/api/me",
            headers={
                "Authorization": f"Bearer {tok}",
                DEMO_HEADER: "demo.category.director",
            },
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["role"] == "viewer"
        assert body["simulated"] is False
        assert body["auth_mode"] == "oidc"
        assert "available_demo_principals" not in body


# ---------------------------------------------------------------------------
# 25–29. Legacy GET protection & health endpoint tests
# ---------------------------------------------------------------------------

LEGACY_GET_ROUTES = [
    "/api/products",
    "/api/recommendations",
    "/api/recommendations/00000000-0000-0000-0000-000000000001",
    "/api/conflicts",
    "/api/audit",
]


def test_25_legacy_get_routes_rejected_in_deny_mode() -> None:
    app = create_app("postgresql+psycopg://unused/unused", app_env="testing", auth_mode="deny")
    client = TestClient(app)
    for route in LEGACY_GET_ROUTES:
        r = client.get(route)
        assert r.status_code == 403, f"expected 403 for {route}, got {r.status_code}"


def test_26_legacy_get_routes_reject_unknown_demo_principal() -> None:
    app = create_app("postgresql+psycopg://unused/unused", app_env="development", auth_mode="demo")
    client = TestClient(app)
    for route in LEGACY_GET_ROUTES:
        r = client.get(route, headers={DEMO_HEADER: "not.a.real.principal"})
        assert r.status_code == 403, f"expected 403 for {route}, got {r.status_code}"


def test_27_legacy_get_routes_require_bearer_token_in_oidc_mode() -> None:
    _priv, pub_jwk = _gen_rsa_keypair()
    cache = JWKSCache(JWKS_URI, fetch_fn=lambda _u, _t: _make_jwks("kid-1", pub_jwk))
    settings = _oidc_settings()
    with patch("infra.auth.get_settings", return_value=settings), patch(
        "infra.settings.get_settings", return_value=settings
    ), patch("api.main.get_settings", return_value=settings):
        app = create_app(
            "postgresql+psycopg://unused/unused?sslmode=verify-full&sslrootcert=system",
            app_env="production",
            auth_mode="oidc",
            jwks_cache=cache,
        )
        client = TestClient(app)
        for route in LEGACY_GET_ROUTES:
            r = client.get(route)
            assert r.status_code == 401, f"expected 401 for {route}, got {r.status_code}"


def test_28_health_endpoint_remains_public() -> None:
    app = create_app(
        "postgresql+psycopg://unused/unused?sslmode=verify-full&sslrootcert=system",
        app_env="production",
        auth_mode="deny",
    )
    client = TestClient(app)
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}

    with patch("api.main.repo.readiness", return_value={"status": "ok", "database": "ok"}):
        ready = client.get("/api/ready")
    assert ready.status_code == 200
    assert ready.json() == {"status": "ok", "database": "ok"}


def test_auth_config_bootstrap_exposes_demo_list_only_in_demo_mode() -> None:
    demo_client = TestClient(
        create_app("postgresql+psycopg://unused/unused", app_env="development", auth_mode="demo")
    )
    r_demo = demo_client.get("/api/auth/config")
    assert r_demo.status_code == 200
    assert r_demo.json() == {
        "auth_mode": "demo",
        "available_demo_principals": sorted(DEMO_PRINCIPALS.keys()),
    }

    deny_client = TestClient(
        create_app(
            "postgresql+psycopg://unused/unused?sslmode=verify-full&sslrootcert=system",
            app_env="production",
            auth_mode="deny",
        )
    )
    r_deny = deny_client.get("/api/auth/config")
    assert r_deny.status_code == 200
    assert r_deny.json() == {"auth_mode": "deny"}

    settings = _oidc_settings()
    with patch("infra.settings.get_settings", return_value=settings):
        oidc_client = TestClient(
            create_app(
                "postgresql+psycopg://unused/unused?sslmode=verify-full&sslrootcert=system",
                app_env="production",
                auth_mode="oidc",
            )
        )
        r_oidc = oidc_client.get("/api/auth/config")
        assert r_oidc.status_code == 200
        assert r_oidc.json() == {"auth_mode": "oidc"}


def test_29_existing_approval_authorization_unchanged() -> None:
    priv, pub_jwk = _gen_rsa_keypair()
    cache = JWKSCache(JWKS_URI, fetch_fn=lambda _u, _t: _make_jwks("kid-1", pub_jwk))
    settings = _oidc_settings()
    with patch("infra.auth.get_settings", return_value=settings), patch(
        "infra.settings.get_settings", return_value=settings
    ), patch("api.main.get_settings", return_value=settings):
        app = create_app(
            "postgresql+psycopg://unused/unused?sslmode=verify-full&sslrootcert=system",
            app_env="production",
            auth_mode="oidc",
            jwks_cache=cache,
        )
        client = TestClient(app)
        viewer_tok = _mint_jwt(priv, roles=["Viewer"])
        r = client.post(
            "/api/commercial/recommendations/00000000-0000-0000-0000-000000000001/approve",
            headers={"Authorization": f"Bearer {viewer_tok}"},
            json={
                "reason": "Testing viewer denial",
                "shown_checksum": "a" * 64,
                "acknowledge_unvalidated_assumptions": False,
            },
        )
        assert r.status_code == 403
