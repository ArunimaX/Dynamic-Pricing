"""Phase 7C automated security, category-level read authorization, error contract,
security headers, rate-limiting, and infrastructure hardening tests.
"""
from __future__ import annotations

from pathlib import Path
import re
from unittest.mock import MagicMock, patch
from uuid import uuid4

from fastapi.testclient import TestClient
from starlette.routing import Match

from api.main import create_app, get_principal
from infra.auth import Principal
from infra.scoping import audit_entry_visible

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
PUBLIC_ENDPOINTS = {
    ("GET", "/api/health"),
    ("GET", "/api/ready"),
    ("GET", "/api/auth/config"),
}

_PATH_PARAM_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")


def _route_table(app) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for route in app.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/"):
            continue
        for method in getattr(route, "methods", set()):
            if method in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
                out.append((method, path))
    return sorted(set(out))


def _sample_path(path: str) -> str:
    resolved = _PATH_PARAM_RE.sub(lambda _m: str(uuid4()), path)
    assert not _PATH_PARAM_RE.search(resolved), f"Unresolved path placeholder in {resolved!r}"
    return resolved


def _route_matches_router(app, method: str, sample_path: str) -> bool:
    scope = {
        "type": "http",
        "method": method,
        "path": sample_path,
        "headers": [],
    }
    return any(
        getattr(route, "matches", None) and route.matches(scope)[0] == Match.FULL
        for route in app.routes
    )


# ---------------------------------------------------------------------------
# 1. Every protected API route fails closed across deny, missing OIDC, bad OIDC, and unknown demo
# ---------------------------------------------------------------------------

def test_all_protected_endpoints_reject_unauthenticated_in_deny_mode(monkeypatch):
    from infra import settings as settings_mod

    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    settings_mod.get_settings.cache_clear()
    try:
        # First confirm every /api/ path matches the FastAPI router with substituted parameters (no 404 false passes).
        deny_app = create_app(app_env="testing", auth_mode="deny")
        routes = _route_table(deny_app)
        assert len(routes) >= 75, f"Unexpectedly few API routes: {len(routes)}"
        assert ("POST", "/api/workflow-notifications/{notification_id}/read") in routes

        sample_urls: list[tuple[str, str, str]] = []
        for method, raw_path in routes:
            url = _sample_path(raw_path)
            assert _route_matches_router(deny_app, method, url), f"{method} {raw_path} -> {url} failed router match"
            sample_urls.append((method, raw_path, url))

        # 1) AUTH_MODE=deny: missing auth -> HTTP 403 across ALL protected routes
        with TestClient(deny_app) as deny_client:
            for method, raw_path, url in sample_urls:
                if (method, raw_path) in PUBLIC_ENDPOINTS:
                    assert deny_client.request(method, url).status_code in {200, 503}
                    continue
                resp = deny_client.request(method, url, json={} if method in {"POST", "PATCH"} else None)
                assert resp.status_code == 403, f"deny {method} {raw_path} ({url}) returned {resp.status_code}"
                body = resp.json()
                assert "detail" in body and isinstance(body["detail"], dict)
                assert "message" in body["detail"] and "reason_codes" in body["detail"]

        # 2) AUTH_MODE=oidc: missing & malformed Bearer tokens -> HTTP 401 across ALL protected routes
        oidc_settings = settings_mod.Settings(
            _env_file=None,
            app_env="production",
            auth_mode="oidc",
            database_url="postgresql+psycopg://prod:StrongSecret99@db.internal:5432/uc4?sslmode=verify-full&sslrootcert=system",
            oidc_tenant_id="11111111-2222-3333-4444-555555555555",
            oidc_client_id="22222222-2222-2222-2222-222222222222",
            oidc_audience="api://uc4-dynamic-pricing",
            oidc_issuer="https://login.microsoftonline.com/11111111-2222-3333-4444-555555555555/v2.0",
            oidc_jwks_uri="https://login.microsoftonline.com/11111111-2222-3333-4444-555555555555/discovery/v2.0/keys",
            oidc_required_scope="access_as_user",
            oidc_category_map_json='{"viewer":["cooking_oils"]}',
            rate_limit_enabled=False,
        )
        with (
            patch("infra.settings.get_settings", return_value=oidc_settings),
            patch("infra.auth.get_settings", return_value=oidc_settings),
            patch("api.main.get_settings", return_value=oidc_settings),
        ):
            oidc_app = create_app(app_env="production", auth_mode="oidc")
            with TestClient(oidc_app) as oidc_client:
                for method, raw_path, url in sample_urls:
                    if (method, raw_path) in PUBLIC_ENDPOINTS:
                        continue
                    r_missing = oidc_client.request(method, url, json={} if method in {"POST", "PATCH"} else None)
                    assert r_missing.status_code == 401, f"oidc missing auth {method} {raw_path} returned {r_missing.status_code}"
                    r_bad = oidc_client.request(
                        method,
                        url,
                        headers={"Authorization": "Bearer not.a.valid.jwt"},
                        json={} if method in {"POST", "PATCH"} else None,
                    )
                    assert r_bad.status_code == 401, f"oidc invalid jwt {method} {raw_path} returned {r_bad.status_code}"

        # 3) AUTH_MODE=demo: unknown principal header -> HTTP 403 across ALL protected routes
        demo_app = create_app(app_env="testing", auth_mode="demo")
        with TestClient(demo_app) as demo_client:
            for method, raw_path, url in sample_urls:
                if (method, raw_path) in PUBLIC_ENDPOINTS:
                    continue
                r_bad_demo = demo_client.request(
                    method,
                    url,
                    headers={"X-UC4-Demo-Principal": "spoofed.unknown.admin"},
                    json={} if method in {"POST", "PATCH"} else None,
                )
                assert r_bad_demo.status_code == 403, f"demo invalid {method} {raw_path} returned {r_bad_demo.status_code}"
    finally:
        settings_mod.get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 2. Security headers & Cache-Control
# ---------------------------------------------------------------------------

def test_security_headers_present_on_api_and_docs(monkeypatch):
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    from infra import settings as settings_mod
    settings_mod.get_settings.cache_clear()
    try:
        app = create_app(app_env="testing", auth_mode="demo")
        with TestClient(app) as client:
            r = client.get("/api/auth/config")
            assert r.status_code == 200
            assert r.headers["x-content-type-options"] == "nosniff"
            assert r.headers["x-frame-options"] == "DENY"
            assert r.headers["referrer-policy"] == "strict-origin-when-cross-origin"
            assert "default-src 'none'" in r.headers["content-security-policy"]
            assert r.headers["cache-control"] == "no-store"

            docs = client.get("/docs")
            assert docs.status_code == 200
            assert "default-src 'self'" in docs.headers["content-security-policy"]
    finally:
        settings_mod.get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 3. Rate limiting (HTTP 429) & proxy-header spoofing protection
# ---------------------------------------------------------------------------

def test_rate_limiting_returns_429_and_ignores_untrusted_forwarded_for(monkeypatch):
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_WINDOW_SECONDS", "60")
    monkeypatch.setenv("RATE_LIMIT_AUTH_PER_WINDOW", "3")
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "false")
    from infra import settings as settings_mod
    settings_mod.get_settings.cache_clear()
    try:
        app = create_app(app_env="testing", auth_mode="demo")
        with TestClient(app) as client:
            for i in range(3):
                r = client.get("/api/auth/config", headers={"X-Forwarded-For": f"10.0.0.{i}"})
                assert r.status_code == 200
            blocked = client.get("/api/auth/config", headers={"X-Forwarded-For": "10.0.0.99"})
            assert blocked.status_code == 429
            assert "retry-after" in blocked.headers
            body = blocked.json()
            assert body["detail"]["reason_codes"] == ["RATE_LIMIT_EXCEEDED"]
    finally:
        settings_mod.get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 4. Standardized error envelope & no traceback leakage
# ---------------------------------------------------------------------------

def test_standardized_error_envelope_422_and_500_no_leak(monkeypatch):
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    from infra import settings as settings_mod
    settings_mod.get_settings.cache_clear()
    try:
        app = create_app(app_env="testing", auth_mode="demo")

        @app.get("/api/_test_boom")
        def _boom():
            raise RuntimeError("SECRET_DB_PASSWORD_LEAK SELECT * FROM users")

        with TestClient(app, raise_server_exceptions=False) as client:
            # 422 validation failure
            r422 = client.get("/api/audit?limit=0")
            assert r422.status_code == 422
            d422 = r422.json()["detail"]
            assert d422["reason_codes"] == ["VALIDATION_ERROR"]
            assert d422["requires_regeneration"] is False

            # 500 internal error never leaks exception message, SQL, or secrets
            r500 = client.get("/api/_test_boom")
            assert r500.status_code == 500
            raw = r500.text
            assert "SECRET_DB_PASSWORD_LEAK" not in raw
            assert "SELECT *" not in raw
            assert r500.json()["detail"]["reason_codes"] == ["INTERNAL_ERROR"]
    finally:
        settings_mod.get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 5. Category-level read authorization & BOLA/IDOR (404 on out-of-scope detail)
# ---------------------------------------------------------------------------

def test_category_scoped_reads_filter_lists_summaries_and_hide_details(monkeypatch):
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("AUTH_MODE", "demo")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    from infra import settings as settings_mod
    settings_mod.get_settings.cache_clear()
    try:
        app = create_app()
        oils_dir = Principal(
            actor_id="simulated:oils.director",
            role="category_director",
            allowed_categories=frozenset({"cooking_oils"}),
            simulated=True,
        )
        app.dependency_overrides[get_principal] = lambda: oils_dir

        snacks_id = uuid4()
        oils_id = uuid4()
        fake_comm = [
            {"recommendation_id": str(oils_id), "sku": "OIL-1", "category": "cooking_oils", "status": "PENDING", "selected_action": "HOLD_CURRENT_PRICE", "escalation_required": False},
            {"recommendation_id": str(snacks_id), "sku": "SNK-1", "category": "snacks", "status": "PENDING", "selected_action": "HOLD_CURRENT_PRICE", "escalation_required": True},
        ]
        sku_cats = {"OIL-1": "cooking_oils", "SNK-1": "snacks"}

        fake_inv = [
            {"recommendation_id": str(oils_id), "sku": "OIL-1", "status": "PENDING", "action_type": "TRANSFER"},
            {"recommendation_id": str(snacks_id), "sku": "SNK-1", "status": "PENDING", "action_type": "TRANSFER"},
        ]
        fake_cmd = [
            {"recommendation_id": str(oils_id), "sku": "OIL-1", "status": "PENDING", "recommended_action": "HOLD", "escalation_required": False},
            {"recommendation_id": str(snacks_id), "sku": "SNK-1", "status": "PENDING", "recommended_action": "HOLD", "escalation_required": True},
        ]

        def _filter_comm(_eng, **kw):
            cats = kw.get("allowed_categories")
            return fake_comm if cats is None else [r for r in fake_comm if r["category"] in cats]

        def _filter_sku(rows):
            def _fn(_eng, **kw):
                cats = kw.get("allowed_categories")
                return rows if cats is None else [r for r in rows if sku_cats.get(r["sku"]) in cats]
            return _fn

        def _comm_summary(_eng, **kw):
            cats = kw.get("allowed_categories")
            rows = fake_comm if cats is None else [r for r in fake_comm if r["category"] in cats]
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
                "scoped": cats is not None,
            }

        def _inv_summary(_eng, **kw):
            cats = kw.get("allowed_categories")
            rows = fake_inv if cats is None else [r for r in fake_inv if sku_cats.get(r["sku"]) in cats]
            return {
                "by_status": {"PENDING": len(rows)} if rows else {},
                "by_action_type": {"TRANSFER": len(rows)} if rows else {},
                "active_committed_units": 0,
                "execution_status": "DISABLED_NO_STOCK_MOVED",
                "data_classification": "ESTIMATE",
                "scoped": cats is not None,
            }

        def _cmd_summary(_eng, **kw):
            cats = kw.get("allowed_categories")
            rows = fake_cmd if cats is None else [r for r in fake_cmd if sku_cats.get(r["sku"]) in cats]
            return {
                "by_status": {"PENDING": len(rows)} if rows else {},
                "by_action": {"HOLD": len(rows)} if rows else {},
                "pending_escalations": sum(1 for r in rows if r["escalation_required"]),
                "instrument_count": len(rows),
                "quarantined_quotes": 0,
                "execution_status": "DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED",
                "data_classification": "ESTIMATE",
                "scoped": cats is not None,
            }

        mock_comm_list = MagicMock(side_effect=_filter_comm)
        mock_comm_summary = MagicMock(side_effect=_comm_summary)
        mock_comm_esc = MagicMock(side_effect=_filter_comm)
        mock_inv_list = MagicMock(side_effect=_filter_sku(fake_inv))
        mock_inv_summary = MagicMock(side_effect=_inv_summary)
        mock_cmd_list = MagicMock(side_effect=_filter_sku(fake_cmd))
        mock_cmd_summary = MagicMock(side_effect=_cmd_summary)

        with (
            patch("api.main.get_engine", return_value=MagicMock()),
            patch("api.main.commercial_decision_store.get_escalation_states", return_value={}),
            patch("api.main.commercial_decision_store.has_team_escalation_table", return_value=True),
            patch("api.main.load_sku_categories", return_value=sku_cats),
            patch("api.main.repo.products", return_value=[
                {"sku": "OIL-1", "category": "cooking_oils"},
                {"sku": "SNK-1", "category": "snacks"},
            ]),
            patch("api.main.repo.list_recommendations", return_value=[
                {"id": str(oils_id), "scope": {"sku": "OIL-1", "category": "cooking_oils"}},
                {"id": str(snacks_id), "scope": {"sku": "SNK-1", "category": "snacks"}},
            ]),
            patch("api.main.repo.get_recommendation", return_value={
                "id": str(snacks_id), "scope": {"sku": "SNK-1", "category": "snacks"},
            }),
            patch("api.main.repo.list_conflicts", return_value=[
                {"id": "c1", "sku": "OIL-1"},
                {"id": "c2", "sku": "SNK-1"},
            ]),
            patch("api.main.commercial_decision_store.list_recommendations", mock_comm_list),
            patch("api.main.commercial_decision_store.summary", mock_comm_summary),
            patch("api.main.commercial_decision_store.get_recommendation", return_value=fake_comm[1]),
            patch("api.main.commercial_decision_store.list_escalations", mock_comm_esc),
            patch("api.main.inventory_recommendation_store.list_recommendations", mock_inv_list),
            patch("api.main.inventory_recommendation_store.summary", mock_inv_summary),
            patch("api.main.inventory_recommendation_store.get_recommendation", return_value={
                "recommendation_id": str(snacks_id), "sku": "SNK-1",
            }),
            patch("api.main.commodity_recommendation_store.list_recommendations", mock_cmd_list),
            patch("api.main.commodity_recommendation_store.summary", mock_cmd_summary),
            patch("api.main.commodity_recommendation_store.get_recommendation", return_value={
                "recommendation_id": str(snacks_id), "sku": "SNK-1",
            }),
        ):
            with TestClient(app) as client:
                # Products filtered
                assert [p["sku"] for p in client.get("/api/products").json()] == ["OIL-1"]
                # Competitive list filtered; out-of-scope detail returns 404
                assert [r["id"] for r in client.get("/api/recommendations").json()] == [str(oils_id)]
                assert client.get(f"/api/recommendations/{snacks_id}").status_code == 404
                # Conflicts filtered
                assert [c["id"] for c in client.get("/api/conflicts").json()] == ["c1"]
                # Commercial list, category bypass filter, summary, and detail endpoints
                assert [r["sku"] for r in client.get("/api/commercial/recommendations").json()["items"]] == ["OIL-1"]
                assert mock_comm_list.call_args.kwargs["allowed_categories"] == frozenset({"cooking_oils"})
                assert [r["sku"] for r in client.get("/api/commercial/escalations").json()["items"]] == ["OIL-1"]
                assert mock_comm_esc.call_args.kwargs["allowed_categories"] == frozenset({"cooking_oils"})
                assert client.get("/api/commercial/recommendations?category=snacks").json()["items"] == []
                comm_sum = client.get("/api/commercial/summary").json()
                assert comm_sum["by_status"] == {"PENDING": 1}
                assert comm_sum["pending_escalations"] == 0
                assert mock_comm_summary.call_args.kwargs["allowed_categories"] == frozenset({"cooking_oils"})
                assert client.get(f"/api/commercial/recommendations/{snacks_id}").status_code == 404
                assert client.get(f"/api/commercial/recommendations/{snacks_id}/alternatives").status_code == 404
                assert client.get(f"/api/commercial/recommendations/{snacks_id}/evidence").status_code == 404
                assert client.get(f"/api/commercial/recommendations/{snacks_id}/sensitivity").status_code == 404
                assert [r["sku"] for r in client.get("/api/commercial/escalations").json()["items"]] == ["OIL-1"]
                # Inventory summary & detail scoped
                inv_sum = client.get("/api/inventory/summary").json()
                assert inv_sum["by_status"] == {"PENDING": 1}
                assert mock_inv_summary.call_args.kwargs["allowed_categories"] == frozenset({"cooking_oils"})
                assert client.get(f"/api/inventory/recommendations/{snacks_id}").status_code == 404
                # Commodity summary & detail scoped
                cmd_sum = client.get("/api/commodity/summary").json()
                assert cmd_sum["by_status"] == {"PENDING": 1}
                assert cmd_sum["pending_escalations"] == 0
                assert mock_cmd_summary.call_args.kwargs["allowed_categories"] == frozenset({"cooking_oils"})
                assert client.get(f"/api/commodity/recommendations/{snacks_id}").status_code == 404
                assert client.get(f"/api/commodity/recommendations/{snacks_id}/evidence").status_code == 404
                assert client.get(f"/api/commodity/recommendations/{snacks_id}/sensitivity").status_code == 404
                assert client.get(f"/api/commodity/recommendations/{snacks_id}/alternatives").status_code == 404
    finally:
        settings_mod.get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 6. Audit entry scoping & private draft protection
# ---------------------------------------------------------------------------

def test_audit_entry_visibility_enforces_category_and_draft_ownership():
    oils_mgr = Principal("simulated:oils", "pricing_manager", frozenset({"cooking_oils"}), True)
    sku_cats = {"OIL-1": "cooking_oils", "SNK-1": "snacks"}
    assert audit_entry_visible({"action": "X", "payload": {"category": "cooking_oils"}}, oils_mgr, sku_cats) is True
    assert audit_entry_visible({"action": "X", "payload": {"category": "snacks"}}, oils_mgr, sku_cats) is False
    assert audit_entry_visible({"action": "X", "payload": {"sku": "OIL-1"}}, oils_mgr, sku_cats) is True
    assert audit_entry_visible({"action": "X", "payload": {"sku": "SNK-1"}}, oils_mgr, sku_cats) is False
    assert audit_entry_visible({"action": "X", "payload": {}}, oils_mgr, sku_cats) is False
    # Private drafts hidden from other actors even inside same category
    assert audit_entry_visible(
        {"action": "SUBMISSION_DRAFT_CREATED", "actor": "simulated:other", "payload": {"category": "cooking_oils"}},
        oils_mgr,
        sku_cats,
    ) is False
    assert audit_entry_visible(
        {"action": "SUBMISSION_DRAFT_CREATED", "actor": "simulated:oils", "payload": {"category": "cooking_oils"}},
        oils_mgr,
        sku_cats,
    ) is True


# ---------------------------------------------------------------------------
# 7. Infrastructure hardening & five-agent boundary check
# ---------------------------------------------------------------------------

def test_docker_compose_binds_postgres_to_loopback_only():
    compose_text = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert '"127.0.0.1:${POSTGRES_PORT:-5433}:5432"' in compose_text


def test_no_sixth_customer_intent_agent_routes_introduced(monkeypatch):
    monkeypatch.setenv("APP_ENV", "testing")
    from infra import settings as settings_mod
    settings_mod.get_settings.cache_clear()
    try:
        app = create_app(app_env="testing", auth_mode="demo")
        paths = [p for _, p in _route_table(app)]
        for forbidden in ("customer-intent", "customer_intent", "loyalty", "personalization", "teams"):
            assert not any(forbidden in p.lower() for p in paths), f"Unexpected route containing {forbidden!r}"
    finally:
        settings_mod.get_settings.cache_clear()
