"""Unit & middleware integration tests for Phase 1 Security Remediation Batch 3:
SEC-005 (CORS & middleware ordering), SEC-007 (bounded rate limiter & liveness/readiness),
and SEC-009 (production docs disabled, HSTS, streaming/chunked body limits, minimal health).
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from typing import Any
from unittest.mock import patch

from fastapi import APIRouter, FastAPI, Request
from fastapi.testclient import TestClient
import pytest

from api.main import create_app
from infra.auth import DEMO_HEADER
from infra.oidc import JWKSCache
from infra.security import RateLimitMiddleware, RequestBodyLimitMiddleware, SecurityHeadersMiddleware, install_error_handlers
from infra.settings import AuthConfigError, Settings, get_settings

TENANT_ID = "11111111-2222-3333-4444-555555555555"
PROD_DB_URL = "postgresql+psycopg://prod_svc:StrongProd99@prod-db.internal:5432/uc4_prod?sslmode=verify-full&sslrootcert=system"


def _oidc_settings(**overrides: Any) -> Settings:
    data: dict[str, Any] = {
        "app_env": "production",
        "auth_mode": "oidc",
        "database_url": PROD_DB_URL,
        "oidc_tenant_id": TENANT_ID,
        "oidc_client_id": "22222222-2222-2222-2222-222222222222",
        "oidc_audience": "api://uc4-dynamic-pricing",
        "oidc_issuer": f"https://login.microsoftonline.com/{TENANT_ID}/v2.0",
        "oidc_jwks_uri": f"https://login.microsoftonline.com/{TENANT_ID}/discovery/v2.0/keys",
        "oidc_required_scope": "pricing.readwrite",
        "oidc_category_map_json": '{"viewer": ["cooking_oils"]}',
        "rate_limit_enabled": False,
    }
    data.update(overrides)
    return Settings(_env_file=None, **data)


# ---------------------------------------------------------------------------
# SEC-005: CORS & Middleware Ordering
# ---------------------------------------------------------------------------


def test_sec005_middleware_order_preserves_cors_headers_on_200_429_and_413(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("AUTH_MODE", "demo")
    monkeypatch.setenv("UI_ORIGIN", "http://localhost:5173")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_WINDOW_SECONDS", "60")
    monkeypatch.setenv("RATE_LIMIT_AUTH_PER_WINDOW", "2")
    monkeypatch.setenv("MAX_REQUEST_BODY_BYTES", "256")
    get_settings.cache_clear()
    try:
        app = create_app(app_env="testing", auth_mode="demo")
        # Verify user_middleware order: SecurityHeaders outermost -> CORS -> RateLimit -> RequestBodyLimit innermost
        cls_names = [m.cls.__name__ for m in app.user_middleware]
        assert cls_names == [
            "SecurityHeadersMiddleware",
            "CORSMiddleware",
            "RateLimitMiddleware",
            "RequestBodyLimitMiddleware",
        ]

        allowed_origin = {"Origin": "http://localhost:5173"}
        with TestClient(app) as client:
            # 1. Ordinary permitted cross-origin 200 receives CORS + security headers
            ok = client.get("/api/auth/config", headers=allowed_origin)
            assert ok.status_code == 200
            assert ok.headers["access-control-allow-origin"] == "http://localhost:5173"
            assert ok.headers["x-content-type-options"] == "nosniff"

            assert client.get("/api/auth/config", headers=allowed_origin).status_code == 200

            # 2. Rate-limited HTTP 429 STILL carries CORS headers + Retry-After + standardized JSON envelope
            blocked = client.get("/api/auth/config", headers=allowed_origin)
            assert blocked.status_code == 429
            assert blocked.headers["access-control-allow-origin"] == "http://localhost:5173"
            assert "Retry-After" in blocked.headers.get("access-control-expose-headers", "")
            assert int(blocked.headers["retry-after"]) >= 1
            assert blocked.headers["x-content-type-options"] == "nosniff"
            assert blocked.headers["cache-control"] == "no-store"
            assert blocked.json()["detail"]["reason_codes"] == ["RATE_LIMIT_EXCEEDED"]

            # 3. Oversized HTTP 413 STILL carries CORS headers + security headers
            oversized = client.post(
                "/api/submissions/drafts",
                headers={**allowed_origin, DEMO_HEADER: "demo.employee", "Content-Type": "application/json"},
                content=b'{"title": "' + (b"x" * 400) + b'"}',
            )
            assert oversized.status_code == 413
            assert oversized.headers["access-control-allow-origin"] == "http://localhost:5173"
            assert oversized.headers["x-content-type-options"] == "nosniff"
            assert oversized.json()["detail"]["reason_codes"] == ["PAYLOAD_TOO_LARGE"]

            # 4. Disallowed origins remain rejected
            disallowed = client.get("/api/health", headers={"Origin": "https://evil.example"})
            assert "access-control-allow-origin" not in disallowed.headers
            bad_preflight = client.options(
                "/api/me",
                headers={
                    "Origin": "https://evil.example",
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert bad_preflight.status_code == 400
            assert "access-control-allow-origin" not in bad_preflight.headers
    finally:
        get_settings.cache_clear()


def test_sec005_cors_demo_header_only_in_demo_mode_and_wildcard_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Demo mode preflight allows X-UC4-Demo-Principal
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("AUTH_MODE", "demo")
    monkeypatch.setenv("UI_ORIGIN", "http://localhost:5173")
    get_settings.cache_clear()
    try:
        demo_app = create_app(app_env="development", auth_mode="demo")
        with TestClient(demo_app) as client:
            pre = client.options(
                "/api/me",
                headers={
                    "Origin": "http://localhost:5173",
                    "Access-Control-Request-Method": "GET",
                    "Access-Control-Request-Headers": DEMO_HEADER,
                },
            )
            assert pre.status_code == 200
            assert DEMO_HEADER.lower() in pre.headers.get("access-control-allow-headers", "").lower()
    finally:
        get_settings.cache_clear()

    # 2. OIDC production mode NEVER advertises or permits X-UC4-Demo-Principal in CORS preflight
    oidc_cfg = _oidc_settings()
    with patch("infra.settings.get_settings", return_value=oidc_cfg), patch(
        "api.main.get_settings", return_value=oidc_cfg
    ):
        oidc_app = create_app(
            PROD_DB_URL,
            app_env="production",
            auth_mode="oidc",
            jwks_cache=JWKSCache(oidc_cfg.oidc_jwks_uri or ""),
        )
        with TestClient(oidc_app) as client:
            ok_pre = client.options(
                "/api/me",
                headers={
                    "Origin": "http://localhost:5173",
                    "Access-Control-Request-Method": "GET",
                    "Access-Control-Request-Headers": "Authorization",
                },
            )
            assert ok_pre.status_code == 200
            allowed = ok_pre.headers.get("access-control-allow-headers", "").lower()
            assert "authorization" in allowed
            assert DEMO_HEADER.lower() not in allowed

            demo_pre = client.options(
                "/api/me",
                headers={
                    "Origin": "http://localhost:5173",
                    "Access-Control-Request-Method": "GET",
                    "Access-Control-Request-Headers": DEMO_HEADER,
                },
            )
            assert demo_pre.status_code == 400
            assert DEMO_HEADER.lower() not in demo_pre.headers.get("access-control-allow-headers", "").lower()

    # 3. Wildcard UI_ORIGIN='*' fails closed
    monkeypatch.setenv("UI_ORIGIN", "*")
    get_settings.cache_clear()
    try:
        with pytest.raises(AuthConfigError, match="wildcard"):
            create_app(app_env="testing", auth_mode="deny")
    finally:
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# SEC-007: Bounded Rate Limiter, Eviction, Active Bucket Integrity & Concurrency
# ---------------------------------------------------------------------------


def test_sec007_rate_limiter_evicts_expired_buckets_without_bypassing_active_limits() -> None:
    now_t = 100.0

    async def _ok_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    limiter = RateLimitMiddleware(
        _ok_app,
        window_seconds=60,
        default_limit=10,
        auth_limit=2,
        max_buckets=3,
        time_fn=lambda: now_t,
    )

    async def _call(client_ip: str, path: str = "/api/me") -> tuple[int, dict[bytes, bytes]]:
        headers_out: dict[bytes, bytes] = {}
        status_out = 0

        async def _recv():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def _send(msg):
            nonlocal status_out
            if msg["type"] == "http.response.start":
                status_out = msg["status"]
                for k, v in msg.get("headers", []):
                    headers_out[k.lower()] = v

        await limiter({"type": "http", "method": "GET", "path": path, "headers": [], "client": (client_ip, 12345)}, _recv, _send)
        return status_out, headers_out

    async def _run() -> None:
        nonlocal now_t
        # 1. Saturate client A (2 allowed, 3rd blocked)
        assert (await _call("198.51.100.1"))[0] == 200
        assert (await _call("198.51.100.1"))[0] == 200
        st, hdrs = await _call("198.51.100.1")
        assert st == 429
        assert int(hdrs[b"retry-after"]) == 60

        # 2. Flood with 20 distinct IPs inside the SAME window -> bucket_count stays strictly bounded,
        # AND client A is NOT evicted so client A stays blocked (no limit reset bypass)!
        now_t = 110.0
        assert (await _call("198.51.100.2"))[0] == 200
        assert (await _call("198.51.100.3"))[0] == 200
        for i in range(4, 24):
            await _call(f"198.51.100.{i}")
        assert limiter.bucket_count() <= 4  # max_buckets (3) + __overflow__ (1)

        # Client B works independently; Client A must still be 429 at t=110
        assert (await _call("198.51.100.2"))[0] == 200
        assert (await _call("198.51.100.1"))[0] == 429

        # 3. Halfway through window (t=165): client A's window at t=100 has expired!
        now_t = 165.0
        assert limiter.evict_expired() >= 1
        assert (await _call("198.51.100.1"))[0] == 200

    asyncio.run(_run())


def test_sec007_rate_limiter_thread_safety_and_proxy_trust(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("AUTH_MODE", "demo")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_WINDOW_SECONDS", "60")
    monkeypatch.setenv("RATE_LIMIT_AUTH_PER_WINDOW", "5")
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "127.0.0.1,testclient")
    get_settings.cache_clear()
    try:
        app = create_app(app_env="testing", auth_mode="demo")
        with TestClient(app) as client:
            def _hit(_i: int) -> int:
                return client.get("/api/auth/config", headers={"X-Forwarded-For": "203.0.113.50"}).status_code

            with ThreadPoolExecutor(max_workers=6) as pool:
                statuses = list(pool.map(_hit, range(12)))
            assert statuses.count(200) == 5
            assert statuses.count(429) == 7

            # Client B behind trusted proxy keeps its own isolated bucket
            other = client.get("/api/auth/config", headers={"X-Forwarded-For": "203.0.113.51"})
            assert other.status_code == 200
    finally:
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# SEC-007 & SEC-009: Liveness vs Readiness & Zero Sensitive Disclosure
# ---------------------------------------------------------------------------


def test_sec007_sec009_health_liveness_has_no_db_queries_and_ready_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("AUTH_MODE", "deny")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_WINDOW_SECONDS", "60")
    monkeypatch.setenv("RATE_LIMIT_READINESS_PER_WINDOW", "2")
    get_settings.cache_clear()
    try:
        app = create_app(app_env="testing", auth_mode="deny")
        with patch("api.main.get_engine", side_effect=AssertionError("liveness must not query DB")):
            with TestClient(app) as client:
                for _ in range(25):
                    r = client.get("/api/health")
                    assert r.status_code == 200
                    body = r.json()
                    assert body == {"status": "ok"}
                    assert "latest_data_date" not in body
                    assert "pending_recommendations" not in body
                    assert "database" not in body

        # Readiness checks DB, fails cleanly without leaking details, and enforces rate limit
        with patch("api.main.repo.readiness", side_effect=RuntimeError("postgresql://uc4:SECRET@internal-host/uc4")):
            with TestClient(app) as client:
                r503 = client.get("/api/ready")
                assert r503.status_code == 503
                raw = r503.text
                assert "SECRET" not in raw
                assert "internal-host" not in raw
                assert "RuntimeError" not in raw
                assert r503.json()["detail"] == {
                    "message": "database unavailable",
                    "reason_codes": ["SERVICE_UNAVAILABLE"],
                    "requires_regeneration": False,
                }
                assert client.get("/api/ready").status_code == 503
                # 3rd readiness hit exceeds RATE_LIMIT_READINESS_PER_WINDOW=2 -> HTTP 429
                r429 = client.get("/api/ready")
                assert r429.status_code == 429
                assert r429.json()["detail"]["reason_codes"] == ["RATE_LIMIT_EXCEEDED"]
    finally:
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# SEC-009: Production Docs Disabled & HSTS
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("env", ["production", "staging"])
def test_sec009_docs_disabled_in_staging_and_production_and_enabled_in_dev_testing(
    monkeypatch: pytest.MonkeyPatch,
    env: str,
) -> None:
    cfg = _oidc_settings(app_env=env, trusted_proxy_ips="testclient")
    with patch("infra.settings.get_settings", return_value=cfg), patch(
        "api.main.get_settings", return_value=cfg
    ):
        app = create_app(
            PROD_DB_URL,
            app_env=env,
            auth_mode="oidc",
            jwks_cache=JWKSCache(cfg.oidc_jwks_uri or ""),
        )
        with TestClient(app) as client:
            for doc_path in ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"):
                resp = client.get(doc_path)
                assert resp.status_code == 404, f"{doc_path} returned {resp.status_code} in {env}"
            assert client.get("/api/health").status_code == 200
            assert client.get("/api/auth/config").status_code == 200

    for non_prod in ("development", "testing"):
        monkeypatch.setenv("APP_ENV", non_prod)
        monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
        get_settings.cache_clear()
        try:
            dev_app = create_app(app_env=non_prod, auth_mode="demo")
            with TestClient(dev_app) as client:
                assert client.get("/docs").status_code == 200
                assert client.get("/redoc").status_code == 200
                assert client.get("/openapi.json").status_code == 200
        finally:
            get_settings.cache_clear()


def test_sec009_hsts_requires_staging_or_prod_and_genuine_https(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Local dev/testing never emit HSTS (even over https scheme or spoofed X-Forwarded-Proto)
    for env in ("development", "testing"):
        monkeypatch.setenv("APP_ENV", env)
        monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
        get_settings.cache_clear()
        try:
            app = create_app(app_env=env, auth_mode="demo")
            with TestClient(app, base_url="https://localhost") as https_client:
                r = https_client.get("/api/health", headers={"X-Forwarded-Proto": "https"})
                assert "strict-transport-security" not in r.headers
        finally:
            get_settings.cache_clear()

    # 2. Production over HTTP and spoofed X-Forwarded-Proto (trust_proxy_headers=False) MUST NOT emit HSTS
    prod_untrusted = _oidc_settings(app_env="production", trust_proxy_headers=False)
    with patch("infra.settings.get_settings", return_value=prod_untrusted), patch(
        "api.main.get_settings", return_value=prod_untrusted
    ):
        app_untrusted = create_app(
            PROD_DB_URL, app_env="production", auth_mode="oidc", jwks_cache=JWKSCache(prod_untrusted.oidc_jwks_uri or "")
        )
        with TestClient(app_untrusted) as http_client:
            r_spoof = http_client.get("/api/health", headers={"X-Forwarded-Proto": "https"})
            assert "strict-transport-security" not in r_spoof.headers

        # Direct HTTPS emits conservative HSTS (max-age=31536000, no includeSubDomains, no preload)
        with TestClient(app_untrusted, base_url="https://api.example.com") as https_client:
            r_https = https_client.get("/api/health")
            assert r_https.headers["strict-transport-security"] == "max-age=31536000"
            assert "preload" not in r_https.headers["strict-transport-security"]
            assert "includeSubDomains" not in r_https.headers["strict-transport-security"]

    # 3. Reverse proxy HTTPS termination respected ONLY from trusted proxy IP
    prod_trusted = _oidc_settings(
        app_env="production",
        trust_proxy_headers=True,
        trusted_proxy_ips="testclient",
        hsts_include_subdomains=True,
    )
    with patch("infra.settings.get_settings", return_value=prod_trusted), patch(
        "api.main.get_settings", return_value=prod_trusted
    ):
        app_trusted = create_app(
            PROD_DB_URL, app_env="production", auth_mode="oidc", jwks_cache=JWKSCache(prod_trusted.oidc_jwks_uri or "")
        )
        with TestClient(app_trusted) as proxy_client:
            r_proxy_https = proxy_client.get("/api/health", headers={"X-Forwarded-Proto": "https"})
            assert r_proxy_https.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"
            r_proxy_http = proxy_client.get("/api/health", headers={"X-Forwarded-Proto": "http"})
            assert "strict-transport-security" not in r_proxy_http.headers


# ---------------------------------------------------------------------------
# SEC-009: Request Body Size Limits (Below, Exact, Above, Missing/Wrong CL, Chunked)
# ---------------------------------------------------------------------------


def _build_body_limit_test_app(max_bytes: int) -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)
    app.add_middleware(RequestBodyLimitMiddleware, max_bytes=max_bytes)

    router = APIRouter()

    @router.post("/api/echo")
    async def echo(request: Request) -> dict[str, int]:
        data = await request.body()
        return {"received_bytes": len(data)}

    app.include_router(router)
    return app


def test_sec009_request_body_limit_exact_boundary_chunked_and_spoofed_content_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limit = 512
    app = _build_body_limit_test_app(limit)

    with TestClient(app) as client:
        # 1. Below limit -> allowed
        r_below = client.post("/api/echo", content=b"a" * (limit - 1))
        assert r_below.status_code == 200
        assert r_below.json() == {"received_bytes": limit - 1}

        # 2. Exact boundary == max_bytes -> allowed
        r_exact = client.post("/api/echo", content=b"b" * limit)
        assert r_exact.status_code == 200
        assert r_exact.json() == {"received_bytes": limit}

        # 3. Above limit (max_bytes + 1) -> rejected with 413 + standardized error envelope
        r_above = client.post("/api/echo", content=b"c" * (limit + 1))
        assert r_above.status_code == 413
        assert r_above.json()["detail"] == {
            "message": "Request body exceeds maximum allowed size.",
            "reason_codes": ["PAYLOAD_TOO_LARGE"],
            "requires_regeneration": False,
        }

        # 4. Chunked streaming body without Content-Length above limit -> rejected 413
        def _oversized_chunks():
            for _ in range(6):
                yield b"z" * 100

        r_chunked = client.post("/api/echo", content=_oversized_chunks())
        assert r_chunked.status_code == 413
        assert r_chunked.json()["detail"]["reason_codes"] == ["PAYLOAD_TOO_LARGE"]

        # 5. Chunked streaming body within limit -> allowed
        def _valid_chunks():
            for _ in range(4):
                yield b"v" * 100

        r_chunked_ok = client.post("/api/echo", content=_valid_chunks())
        assert r_chunked_ok.status_code == 200
        assert r_chunked_ok.json() == {"received_bytes": 400}

        # 6. Malformed Content-Length rejected cleanly
        r_bad_cl = client.post("/api/echo", headers={"Content-Length": "not-a-number"}, content=b"x")
        assert r_bad_cl.status_code == 400
        assert r_bad_cl.json()["detail"]["reason_codes"] == ["BAD_REQUEST"]

    # 7. Incorrect / spoofed small Content-Length (10 bytes declared while ASGI delivers 600 bytes)
    async def _run_spoofed_cl() -> int:
        status_code = 0
        chunks = [
            {"type": "http.request", "body": b"s" * 300, "more_body": True},
            {"type": "http.request", "body": b"s" * 300, "more_body": False},
        ]

        async def _recv():
            return chunks.pop(0) if chunks else {"type": "http.request", "body": b"", "more_body": False}

        async def _send(msg):
            nonlocal status_code
            if msg["type"] == "http.response.start":
                status_code = msg["status"]

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/echo",
            "raw_path": b"/api/echo",
            "query_string": b"",
            "headers": [(b"content-length", b"10")],
            "client": ("127.0.0.1", 55555),
        }
        await app(scope, _recv, _send)
        return status_code

    assert asyncio.run(_run_spoofed_cl()) == 413

    # 8. Legitimate create_app() JSON request passes cleanly under default 1 MiB limit,
    #    while > 1 MiB JSON request is rejected cleanly.
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("AUTH_MODE", "demo")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    get_settings.cache_clear()
    try:
        full_app = create_app(app_env="testing", auth_mode="demo")
        with TestClient(full_app) as client:
            payload = {"title": "Valid payload", "description": "Valid description >= 10 chars", "submission_type": "OTHER", "category": "cooking_oils"}
            with patch("api.collaboration_routes.store.create_draft", return_value={"submission_id": "ok"}):
                ok = client.post(
                    "/api/submissions/drafts",
                    headers={DEMO_HEADER: "demo.employee"},
                    json=payload,
                )
                assert ok.status_code == 201

            too_big = json.dumps({"title": "Big", "description": "x" * 1_100_000, "submission_type": "OTHER", "category": "cooking_oils"}).encode("utf-8")
            rejected = client.post(
                "/api/submissions/drafts",
                headers={DEMO_HEADER: "demo.employee", "Content-Type": "application/json"},
                content=too_big,
            )
            assert rejected.status_code == 413
            assert rejected.json()["detail"]["reason_codes"] == ["PAYLOAD_TOO_LARGE"]
    finally:
        get_settings.cache_clear()
