"""FastAPI app. Run:  uvicorn api.main:app --reload --port 8000
Interactive docs:  http://localhost:8000/docs
"""
from datetime import date
from typing import Any, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware

from api import repo
from api.collaboration_routes import register_collaboration_routes
from contracts import DecisionRequest
from contracts.commercial_decisions import CommercialDecisionRequest
from contracts.commodity_recommendations import CommodityDecisionRequest
from contracts.inventory_recommendations import InventoryDecisionRequest
from contracts.models import ApiErrorDetail
from infra import (
    commercial_decision_store,
    commodity_recommendation_store,
    commodity_store,
    forecast_store,
    inventory_recommendation_store,
)
from infra.auth import (
    DEMO_HEADER,
    DEMO_PRINCIPALS,
    Principal,
    authorize_decision,
    category_in_scope,
    org_assignment_summary,
    permissions_for_role,
    resolve_principal,
)
from infra.db import get_engine
from infra.scoping import (
    assert_category_readable,
    audit_entry_visible,
    filter_by_category,
    load_sku_categories,
    summarize_by_key,
)
from infra.security import (
    RateLimitMiddleware,
    RequestBodyLimitMiddleware,
    SecurityHeadersMiddleware,
    install_error_handlers,
)
from infra.settings import (
    STAGING_OR_PROD_ENVS,
    get_settings,
    parse_cors_origins,
    parse_trusted_proxy_ips,
    resolve_validated_database_url,
    validate_auth_settings,
)


def get_principal(request: Request) -> Principal:
    """FastAPI dependency overridden in tests for role/category checks."""
    return resolve_principal(request)


def create_app(
    db_url: str | None = None,
    *,
    auth_mode: str | None = None,
    app_env: str | None = None,
    jwks_cache: Any = None,
) -> FastAPI:
    """App factory: tests pass the test database URL; normal runs use DATABASE_URL."""
    # Fail closed at startup on invalid APP_ENV / AUTH_MODE, OIDC config, or DATABASE_URL.
    resolved_env, resolved_mode = validate_auth_settings(app_env=app_env, auth_mode=auth_mode)
    cfg = get_settings()
    validated_db_url = resolve_validated_database_url(
        db_url, settings=cfg, app_env=resolved_env
    )
    expose_docs = resolved_env not in STAGING_OR_PROD_ENVS
    cors_origins = parse_cors_origins(cfg.ui_origin)
    cors_allow_headers = ["Content-Type", "Authorization"]
    if resolved_mode == "demo":
        cors_allow_headers.append(DEMO_HEADER)
    trusted_proxies = parse_trusted_proxy_ips(cfg.trusted_proxy_ips)

    app = FastAPI(
        title="UC4 Pricing Cockpit API",
        version="1.2.0",
        docs_url="/docs" if expose_docs else None,
        redoc_url="/redoc" if expose_docs else None,
        openapi_url="/openapi.json" if expose_docs else None,
        swagger_ui_oauth2_redirect_url="/docs/oauth2-redirect" if expose_docs else None,
    )
    install_error_handlers(app)
    # Starlette add_middleware builds LIFO (last added runs outermost on requests):
    # SecurityHeadersMiddleware (outermost) -> CORSMiddleware (wraps 429/413/routes) ->
    # RateLimitMiddleware -> RequestBodyLimitMiddleware (innermost middleware).
    app.add_middleware(
        RequestBodyLimitMiddleware,
        max_bytes=cfg.max_request_body_bytes,
    )
    app.add_middleware(
        RateLimitMiddleware,
        enabled=cfg.rate_limit_enabled,
        window_seconds=cfg.rate_limit_window_seconds,
        default_limit=cfg.rate_limit_default_per_window,
        write_limit=cfg.rate_limit_write_per_window,
        auth_limit=cfg.rate_limit_auth_per_window,
        readiness_limit=cfg.rate_limit_readiness_per_window,
        max_buckets=cfg.rate_limit_max_buckets,
        trust_proxy_headers=cfg.trust_proxy_headers,
        trusted_proxy_ips=trusted_proxies,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=cors_allow_headers,
        expose_headers=["Retry-After"],
    )
    app.add_middleware(
        SecurityHeadersMiddleware,
        app_env=resolved_env,
        docs_enabled=expose_docs,
        hsts_enabled=cfg.hsts_enabled,
        hsts_max_age_seconds=cfg.hsts_max_age_seconds,
        hsts_include_subdomains=cfg.hsts_include_subdomains,
        trust_proxy_headers=cfg.trust_proxy_headers,
        trusted_proxy_ips=trusted_proxies,
    )

    def engine():
        return get_engine(validated_db_url)

    def _principal_dep(request: Request) -> Principal:
        return resolve_principal(
            request,
            auth_mode=auth_mode,
            app_env=app_env,
            jwks_cache=jwks_cache,
        )

    # Bind dependency only when caller supplied explicit auth/env/jwks overrides;
    # otherwise use get_principal so app.dependency_overrides[get_principal] works seamlessly in tests.
    has_override_args = auth_mode is not None or app_env is not None or jwks_cache is not None
    active_principal_dep = _principal_dep if has_override_args else get_principal

    @app.get("/api/health")
    def health() -> dict[str, str]:
        """Lightweight liveness probe with zero database queries or business data."""
        return {"status": "ok"}

    @app.get("/api/ready")
    def ready() -> dict[str, str]:
        """Minimal database readiness check protected by rate limiting."""
        try:
            return repo.readiness(engine())
        except Exception as exc:
            raise HTTPException(503, "database unavailable") from exc

    @app.get("/api/auth/config")
    def auth_config() -> dict[str, Any]:
        """Non-sensitive read-only bootstrap config so the SPA knows which auth mode to initialize.

        Exposes `available_demo_principals` ONLY in `demo` mode. Never exposes secrets or tokens.
        """
        payload: dict[str, Any] = {"auth_mode": resolved_mode}
        if resolved_mode == "demo":
            payload["available_demo_principals"] = sorted(DEMO_PRINCIPALS.keys())
        return payload

    @app.get("/api/me")
    def me(principal: Principal = Depends(active_principal_dep)) -> dict[str, Any]:
        resp: dict[str, Any] = {
            "actor_id": principal.actor_id,
            "role": principal.role,
            "allowed_categories": sorted(principal.allowed_categories) if principal.allowed_categories is not None else None,
            "allowed_stores": sorted(principal.allowed_stores) if principal.allowed_stores is not None else None,
            "simulated": principal.simulated,
            "auth_mode": resolved_mode,
            "permissions": sorted(permissions_for_role(principal.role)),
            "org_hierarchy": org_assignment_summary(principal),
        }
        if resolved_mode == "demo":
            resp["available_demo_principals"] = sorted(DEMO_PRINCIPALS.keys())
        return resp

    @app.get("/api/products")
    def products(principal: Principal = Depends(active_principal_dep)) -> list[dict[str, Any]]:
        items = repo.products(engine())
        return filter_by_category(items, principal, lambda p: p.get("category"))

    @app.get("/api/recommendations")
    def recommendations(
        status: Literal["PENDING", "APPROVED", "REJECTED", "EXPIRED"] | None = None,
        principal: Principal = Depends(active_principal_dep),
    ) -> list[dict[str, Any]]:
        items = repo.list_recommendations(engine(), status)
        return filter_by_category(
            items,
            principal,
            lambda r: (r.get("scope") or {}).get("category") if isinstance(r.get("scope"), dict) else None,
        )

    @app.get("/api/recommendations/{rec_id}")
    def recommendation(
        rec_id: UUID,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        try:
            detail = repo.get_recommendation(engine(), rec_id)
        except repo.NotFound as exc:
            raise HTTPException(404, "recommendation not found") from exc
        cat = (detail.get("scope") or {}).get("category") if isinstance(detail.get("scope"), dict) else None
        assert_category_readable(principal, cat, "recommendation")
        return detail

    @app.get("/api/conflicts")
    def conflicts(
        status: Literal["OPEN", "RESOLVED"] | None = None,
        principal: Principal = Depends(active_principal_dep),
    ) -> list[dict[str, Any]]:
        items = repo.list_conflicts(engine(), status)
        if principal.allowed_categories is None:
            return items
        sku_cats = load_sku_categories(engine())
        return filter_by_category(items, principal, lambda c: sku_cats.get(str(c.get("sku") or "")))

    def _decide(rec_id: UUID, body: DecisionRequest, outcome: str, principal: Principal) -> dict[str, Any]:
        # Reject forbidden roles upfront before acquiring DB locks
        if principal.role not in {"pricing_manager", "category_director"}:
            raise HTTPException(403, f"role {principal.role!r} is not permitted to record pricing decisions")
        try:
            return repo.decide(
                engine(),
                rec_id,
                outcome,
                principal.actor_id,   # server-side principal ONLY; body.actor is ignored
                body.reason,
                body.shown_checksum,
                acknowledge_unvalidated_assumptions=body.acknowledge_unvalidated_assumptions,
                authorize_category=lambda cat: authorize_decision(principal, cat),
            )
        except repo.NotFound as exc:
            raise HTTPException(
                404,
                ApiErrorDetail(message="recommendation not found", reason_codes=["NOT_FOUND"]).model_dump(),
            ) from exc
        except repo.ClockUnavailable as exc:
            raise HTTPException(
                503,
                ApiErrorDetail(
                    message=str(exc), reason_codes=exc.reason_codes or ["MISSING_BUSINESS_CLOCK"],
                    requires_regeneration=False,
                ).model_dump(),
            ) from exc
        except repo.ChecksumRequired as exc:
            raise HTTPException(
                422,
                ApiErrorDetail(
                    message=str(exc), reason_codes=exc.reason_codes or ["CHECKSUM_REQUIRED"],
                    requires_regeneration=False,
                ).model_dump(),
            ) from exc
        except repo.RiskAckRequired as exc:
            raise HTTPException(
                422,
                ApiErrorDetail(
                    message=str(exc), reason_codes=exc.reason_codes or ["RISK_ACK_REQUIRED"],
                    requires_regeneration=False,
                ).model_dump(),
            ) from exc
        except repo.Conflict as exc:
            raise HTTPException(
                409,
                ApiErrorDetail(
                    message=str(exc),
                    reason_codes=exc.reason_codes or ["CONFLICT"],
                    requires_regeneration=exc.requires_regeneration,
                ).model_dump(),
            ) from exc

    @app.post("/api/recommendations/{rec_id}/approve")
    def approve(
        rec_id: UUID,
        body: DecisionRequest,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return _decide(rec_id, body, "APPROVED", principal)

    @app.post("/api/recommendations/{rec_id}/reject")
    def reject(
        rec_id: UUID,
        body: DecisionRequest,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return _decide(rec_id, body, "REJECTED", principal)

    @app.get("/api/audit")
    def audit_log(
        limit: int = Query(100, ge=1, le=1000),
        subject: str | None = None,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        res = repo.audit_log(
            engine(),
            limit,
            subject,
            allowed_categories=principal.allowed_categories,
            actor_id=principal.actor_id,
        )
        if principal.allowed_categories is None:
            return res
        return {**res, "scoped": True}

    # -----------------------------------------------------------------------
    # Phase 2C-8 read-only forecasting, risk & replenishment APIs (ESTIMATE)
    # -----------------------------------------------------------------------
    @app.get("/api/forecast-runs")
    def forecast_runs(
        world_version: str | None = None,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = forecast_store.list_forecast_runs(engine(), world_version=world_version, limit=limit, offset=offset)
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    @app.get("/api/forecast-runs/{run_id}")
    def forecast_run_detail(
        run_id: UUID,
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = forecast_store.get_forecast_run(engine(), run_id)
        if row is None:
            raise HTTPException(404, "forecast run not found")
        return {**row, "data_classification": "ESTIMATE"}

    @app.get("/api/forecasts")
    def forecasts(
        sku: str | None = None,
        store_id: str | None = None,
        world_version: str | None = None,
        origin_date: date | None = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = forecast_store.list_forecasts(
            engine(),
            sku=sku,
            store_id=store_id,
            world_version=world_version,
            origin_date=origin_date,
            allowed_categories=principal.allowed_categories,
            limit=limit,
            offset=offset,
        )
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    @app.get("/api/forecast-models")
    def forecast_models(
        limit: int = Query(50, ge=1, le=200),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = forecast_store.list_models(engine(), limit=limit)
        return {"items": items, "limit": limit, "data_classification": "ESTIMATE"}

    @app.get("/api/inventory-risks")
    def inventory_risks(
        sku: str | None = None,
        location_id: str | None = None,
        risk_classification: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = forecast_store.list_inventory_risks(
            engine(),
            sku=sku,
            location_id=location_id,
            risk_classification=risk_classification,
            allowed_categories=principal.allowed_categories,
            limit=limit,
            offset=offset,
        )
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    @app.get("/api/replenishment-estimates")
    def replenishment_estimates(
        sku: str | None = None,
        location_id: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = forecast_store.list_replenishment_estimates(
            engine(),
            sku=sku,
            location_id=location_id,
            allowed_categories=principal.allowed_categories,
            limit=limit,
            offset=offset,
        )
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    @app.get("/api/forecasts/{forecast_id}")
    def forecast_detail(
        forecast_id: UUID,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = forecast_store.get_forecast(engine(), forecast_id)
        if row is None:
            raise HTTPException(404, "forecast not found")
        if principal.allowed_categories is not None:
            sku_cats = load_sku_categories(engine())
            assert_category_readable(principal, sku_cats.get(str(row.get("sku") or "")), "forecast")
        return {**row, "data_classification": "ESTIMATE"}

    @app.get("/api/forecast-performance")
    def forecast_performance(
        limit: int = Query(50, ge=1, le=200),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        models = forecast_store.list_models(engine(), limit=limit)
        items = [
            {
                "model_id": m["model_id"],
                "algorithm_version": m["algorithm_version"],
                "lifecycle_state": m["lifecycle_state"],
                "training_world": m["training_world"],
                "metrics": m["metrics"],
            }
            for m in models
        ]
        return {"items": items, "limit": limit, "data_classification": "ESTIMATE"}

    @app.get("/api/inventory-risks/{risk_id}")
    def inventory_risk_detail(
        risk_id: UUID,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = forecast_store.get_inventory_risk(engine(), risk_id)
        if row is None:
            raise HTTPException(404, "inventory risk assessment not found")
        if principal.allowed_categories is not None:
            sku_cats = load_sku_categories(engine())
            assert_category_readable(principal, sku_cats.get(str(row.get("sku") or "")), "inventory risk assessment")
        return {**row, "data_classification": "ESTIMATE"}

    @app.get("/api/replenishment-estimates/{estimate_id}")
    def replenishment_estimate_detail(
        estimate_id: UUID,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = forecast_store.get_replenishment_estimate(engine(), estimate_id)
        if row is None:
            raise HTTPException(404, "replenishment estimate not found")
        if principal.allowed_categories is not None:
            sku_cats = load_sku_categories(engine())
            assert_category_readable(principal, sku_cats.get(str(row.get("sku") or "")), "replenishment estimate")
        return {**row, "data_classification": "ESTIMATE"}

    # -----------------------------------------------------------------------
    # Phase 2D Inventory Allocation Agent APIs (TCS FR-4.03; no execution!)
    # -----------------------------------------------------------------------
    @app.get("/api/inventory/agent-runs")
    def inventory_agent_runs(
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = inventory_recommendation_store.list_agent_runs(engine(), limit=limit, offset=offset)
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    @app.get("/api/inventory/recommendations")
    def inventory_recommendations(
        status: str | None = None,
        sku: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = inventory_recommendation_store.list_recommendations(
            engine(),
            status=status,
            sku=sku,
            allowed_categories=principal.allowed_categories,
            limit=limit,
            offset=offset,
        )
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    @app.get("/api/inventory/recommendations/{rec_id}")
    def inventory_recommendation_detail(
        rec_id: UUID,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = inventory_recommendation_store.get_recommendation(engine(), rec_id)
        if row is None:
            raise HTTPException(404, "inventory recommendation not found")
        if principal.allowed_categories is not None:
            sku_cats = load_sku_categories(engine())
            assert_category_readable(principal, sku_cats.get(str(row.get("sku") or "")), "inventory recommendation")
        return {**row, "data_classification": "ESTIMATE"}

    def _inv_decide(rec_id: UUID, body: InventoryDecisionRequest, outcome: str, principal: Principal) -> dict[str, Any]:
        if principal.role not in {"pricing_manager", "category_director"}:
            raise HTTPException(403, f"role {principal.role!r} is not permitted to decide inventory recommendations")
        try:
            return inventory_recommendation_store.decide_recommendation(
                engine(),
                recommendation_id=rec_id,
                outcome=outcome,
                actor_id=principal.actor_id,
                actor_role=principal.role,
                authorize_category=lambda category: authorize_decision(principal, category),
                reason=body.reason,
                shown_checksum=body.shown_checksum,
                acknowledge_unvalidated_assumptions=body.acknowledge_unvalidated_assumptions,
            )
        except inventory_recommendation_store.InventoryRecNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except inventory_recommendation_store.InventoryRiskAckRequired as exc:
            raise HTTPException(422, str(exc)) from exc
        except inventory_recommendation_store.InventoryRecConflict as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/inventory/recommendations/{rec_id}/approve")
    def inventory_approve(
        rec_id: UUID,
        body: InventoryDecisionRequest,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return _inv_decide(rec_id, body, "APPROVED", principal)

    @app.get("/api/inventory/summary")
    def inventory_summary(
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        if principal.allowed_categories is None:
            return inventory_recommendation_store.summary(engine())
        sku_cats = load_sku_categories(engine())
        items = filter_by_category(
            inventory_recommendation_store.list_recommendations(engine(), limit=1000, offset=0),
            principal,
            lambda r: sku_cats.get(str(r.get("sku") or "")),
        )
        return {
            "by_status": summarize_by_key(items, "status"),
            "by_action_type": summarize_by_key(items, "action_type"),
            "active_committed_units": 0,
            "execution_status": "DISABLED_NO_STOCK_MOVED",
            "data_classification": "ESTIMATE",
            "scoped": True,
        }

    @app.post("/api/inventory/recommendations/{rec_id}/reject")
    def inventory_reject(
        rec_id: UUID,
        body: InventoryDecisionRequest,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return _inv_decide(rec_id, body, "REJECTED", principal)

    # -----------------------------------------------------------------------
    # Phase 2E Commercial Decision Agent APIs (TCS FR-4.06; no execution!)
    # -----------------------------------------------------------------------
    @app.get("/api/commercial/summary")
    def commercial_summary(
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        eng = engine()
        if principal.allowed_categories is None:
            return commercial_decision_store.summary(eng)
        items = filter_by_category(
            commercial_decision_store.list_recommendations(eng, limit=1000, offset=0),
            principal,
            lambda r: r.get("category"),
        )
        with eng.connect() as conn:
            esc_map = commercial_decision_store.get_escalation_states(conn, items) if items else {}
            has_table = commercial_decision_store.has_team_escalation_table(conn)
        open_esc = sum(
            1 for r in items if esc_map.get(str(r["recommendation_id"]), {}).get("team_escalation_state") == "OPEN_TEAM_REVIEW"
        )
        legacy_rec = sum(
            1
            for r in items
            if r.get("status") == "PENDING"
            and esc_map.get(str(r["recommendation_id"]), {}).get("team_escalation_state") == "LEGACY_ESCALATION_REQUIRES_RECONCILIATION"
        )
        awaiting_mgr = sum(
            1
            for r in items
            if r.get("status") == "PENDING"
            and not r.get("escalation_required")
            and esc_map.get(str(r["recommendation_id"]), {}).get("team_escalation_state") != "OPEN_TEAM_REVIEW"
        )
        return {
            "by_status": summarize_by_key(items, "status"),
            "by_action": summarize_by_key(items, "selected_action"),
            "total_recommendations": len(items),
            "pending_escalations": open_esc,
            "awaiting_director": open_esc,
            "awaiting_manager": awaiting_mgr,
            "legacy_escalations_needing_reconciliation": legacy_rec,
            "team_review_schema_available": has_table,
            "execution_status": "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
            "data_classification": "ESTIMATE",
            "scoped": True,
        }

    @app.get("/api/commercial/agent-runs")
    def commercial_agent_runs(
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = commercial_decision_store.list_agent_runs(engine(), limit=limit, offset=offset)
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    @app.get("/api/commercial/recommendations")
    def commercial_recommendations(
        status: str | None = None,
        sku: str | None = None,
        category: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        if category and not category_in_scope(principal, category):
            return {"items": [], "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}
        eng = engine()
        items = commercial_decision_store.list_recommendations(
            eng,
            status=status,
            sku=sku,
            category=category,
            allowed_categories=principal.allowed_categories,
            limit=limit,
            offset=offset,
        )
        if items:
            with eng.connect() as conn:
                esc_map = commercial_decision_store.get_escalation_states(conn, items)
            items = [{**r, **esc_map.get(str(r["recommendation_id"]), {})} for r in items]
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    @app.get("/api/commercial/recommendations/{rec_id}")
    def commercial_recommendation_detail(
        rec_id: UUID,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        from engines.commercial_provenance import normalize_agent_contributions_from_row

        eng = engine()
        row = commercial_decision_store.get_recommendation(eng, rec_id)
        if row is None:
            raise HTTPException(404, "commercial recommendation not found")
        assert_category_readable(principal, row.get("category"), "commercial recommendation")
        with eng.connect() as conn:
            esc_state = commercial_decision_store.get_escalation_states(conn, [row]).get(str(row["recommendation_id"]), {})
        provenance = normalize_agent_contributions_from_row(row)
        return {
            **row,
            **esc_state,
            "provenance_schema_version": provenance["snapshot_schema_version"],
            "agent_contributions": provenance["agent_contributions"],
            "data_classification": "ESTIMATE",
        }

    @app.get("/api/commercial/recommendations/{rec_id}/alternatives")
    def commercial_recommendation_alternatives(
        rec_id: UUID,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = commercial_decision_store.get_recommendation(engine(), rec_id)
        if row is None:
            raise HTTPException(404, "commercial recommendation not found")
        assert_category_readable(principal, row.get("category"), "commercial recommendation")
        return {"recommendation_id": str(rec_id), "alternatives": row["alternatives"], "data_classification": "ESTIMATE"}

    @app.get("/api/commercial/recommendations/{rec_id}/evidence")
    def commercial_recommendation_evidence(
        rec_id: UUID,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        from engines.commercial_provenance import normalize_agent_contributions_from_row

        row = commercial_decision_store.get_recommendation(engine(), rec_id)
        if row is None:
            raise HTTPException(404, "commercial recommendation not found")
        assert_category_readable(principal, row.get("category"), "commercial recommendation")
        provenance = normalize_agent_contributions_from_row(row)
        return {
            "recommendation_id": str(rec_id),
            "world_version": row["world_version"],
            "scenario_id": row["scenario_id"],
            "origin_date": str(row["origin_date"]),
            "competitive_ref_id": str(row["competitive_ref_id"]) if row["competitive_ref_id"] else None,
            "inventory_ref_id": str(row["inventory_ref_id"]) if row["inventory_ref_id"] else None,
            "commodity_ref_id": str(row["commodity_ref_id"]) if row.get("commodity_ref_id") else None,
            "policy_version": row["policy_version"],
            "calculation_version": row["calculation_version"],
            "evidence_fingerprint": row["evidence_fingerprint"],
            "content_checksum": row["content_checksum"],
            "assumptions": row["assumptions"],
            "evidence_snapshot": row.get("evidence_snapshot") or {},
            "provenance_schema_version": provenance["snapshot_schema_version"],
            "agent_contributions": provenance["agent_contributions"],
            "data_classification": "ESTIMATE",
        }

    @app.get("/api/commercial/recommendations/{rec_id}/sensitivity")
    def commercial_recommendation_sensitivity(
        rec_id: UUID,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = commercial_decision_store.get_recommendation(engine(), rec_id)
        if row is None:
            raise HTTPException(404, "commercial recommendation not found")
        assert_category_readable(principal, row.get("category"), "commercial recommendation")
        return {
            "recommendation_id": str(rec_id),
            "assumption_sensitive": row["assumption_sensitive"],
            "financial_status": row["financial_status"],
            "net_contribution_low": row["net_contribution_low"],
            "net_contribution_high": row["net_contribution_high"],
            "assumptions": row["assumptions"],
            "data_classification": "ESTIMATE",
        }

    @app.get("/api/commercial/escalations")
    def commercial_escalations(
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = commercial_decision_store.list_escalations(
            engine(),
            allowed_categories=principal.allowed_categories,
            limit=limit,
            offset=offset,
        )
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    def _comm_decide(rec_id: UUID, body: CommercialDecisionRequest, outcome: str, principal: Principal) -> dict[str, Any]:
        if principal.role not in {"pricing_manager", "category_director"}:
            raise HTTPException(403, f"role {principal.role!r} is not permitted to decide commercial recommendations")
        try:
            return commercial_decision_store.decide_recommendation(
                engine(),
                recommendation_id=rec_id,
                outcome=outcome,
                actor_id=principal.actor_id,
                actor_role=principal.role,
                authorize_category=lambda category: authorize_decision(principal, category),
                reason=body.reason,
                shown_checksum=body.shown_checksum,
                acknowledge_unvalidated_assumptions=body.acknowledge_unvalidated_assumptions,
            )
        except commercial_decision_store.CommercialRecNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except commercial_decision_store.CommercialAuthorityError as exc:
            raise HTTPException(403, str(exc)) from exc
        except commercial_decision_store.CommercialRiskAckRequired as exc:
            raise HTTPException(422, str(exc)) from exc
        except commercial_decision_store.CommercialRecConflict as exc:
            raise HTTPException(
                409,
                ApiErrorDetail(
                    message=str(exc),
                    reason_codes=exc.reason_codes or ["CONFLICT"],
                    requires_regeneration=exc.requires_regeneration,
                ).model_dump(),
            ) from exc

    @app.post("/api/commercial/recommendations/{rec_id}/approve")
    def commercial_approve(
        rec_id: UUID,
        body: CommercialDecisionRequest,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return _comm_decide(rec_id, body, "APPROVED", principal)

    @app.post("/api/commercial/recommendations/{rec_id}/reject")
    def commercial_reject(
        rec_id: UUID,
        body: CommercialDecisionRequest,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return _comm_decide(rec_id, body, "REJECTED", principal)

    # -----------------------------------------------------------------------
    # Phase 3 Commodity Intelligence Agent APIs (TCS FR-4.01; no execution!)
    # -----------------------------------------------------------------------
    @app.get("/api/commodity/summary")
    def commodity_summary(
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        if principal.allowed_categories is None:
            return commodity_recommendation_store.summary(engine())
        sku_cats = load_sku_categories(engine())
        items = filter_by_category(
            commodity_recommendation_store.list_recommendations(engine(), limit=1000, offset=0),
            principal,
            lambda r: sku_cats.get(str(r.get("sku") or "")),
        )
        return {
            "by_status": summarize_by_key(items, "status"),
            "by_action": summarize_by_key(items, "recommended_action"),
            "pending_escalations": sum(
                1 for r in items if r.get("status") == "PENDING" and r.get("escalation_required")
            ),
            "execution_status": "DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED",
            "data_classification": "ESTIMATE",
            "scoped": True,
        }

    @app.get("/api/commodity/instruments")
    def commodity_instruments(
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return {
            "items": commodity_store.list_instruments(
                engine(),
                allowed_categories=principal.allowed_categories,
                limit=limit,
                offset=offset,
            ),
            "limit": limit, "offset": offset, "data_classification": "SYNTHETIC_MASTER",
        }

    @app.get("/api/commodity/quotes")
    def commodity_quotes(
        commodity_id: str | None = None,
        status: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return {
            "items": commodity_store.list_quotes(
                engine(),
                commodity_id=commodity_id,
                status=status,
                allowed_categories=principal.allowed_categories,
                limit=limit,
                offset=offset,
            ),
            "limit": limit, "offset": offset, "data_classification": "SYNTHETIC_FEED",
        }

    @app.get("/api/commodity/exposures")
    def commodity_exposures(
        sku: str | None = None,
        commodity_id: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = commodity_store.list_exposures(
            engine(),
            sku=sku,
            commodity_id=commodity_id,
            allowed_categories=principal.allowed_categories,
            limit=limit,
            offset=offset,
        )
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ASSUMPTION"}

    @app.get("/api/commodity/forecasts")
    def commodity_forecasts(
        commodity_id: str | None = None,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return {
            "items": commodity_store.list_forecasts(engine(), commodity_id=commodity_id, limit=limit, offset=offset),
            "limit": limit, "offset": offset, "data_classification": "ESTIMATE",
        }

    @app.get("/api/commodity/cost-estimates")
    def commodity_cost_estimates(
        sku: str | None = None,
        commodity_id: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = commodity_store.list_cost_estimates(
            engine(),
            sku=sku,
            commodity_id=commodity_id,
            allowed_categories=principal.allowed_categories,
            limit=limit,
            offset=offset,
        )
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    @app.get("/api/commodity/agent-runs")
    def commodity_agent_runs(
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return {
            "items": commodity_recommendation_store.list_agent_runs(engine(), limit=limit, offset=offset),
            "limit": limit, "offset": offset, "data_classification": "ESTIMATE",
        }

    @app.get("/api/commodity/recommendations")
    def commodity_recommendations(
        status: str | None = None,
        sku: str | None = None,
        commodity_id: str | None = None,
        evidence_quality: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = commodity_recommendation_store.list_recommendations(
            engine(),
            status=status,
            sku=sku,
            commodity_id=commodity_id,
            evidence_quality=evidence_quality,
            allowed_categories=principal.allowed_categories,
            limit=limit,
            offset=offset,
        )
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    @app.get("/api/commodity/recommendations/{rec_id}")
    def commodity_recommendation_detail(
        rec_id: UUID,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = commodity_recommendation_store.get_recommendation(engine(), rec_id)
        if row is None:
            raise HTTPException(404, "commodity recommendation not found")
        if principal.allowed_categories is not None:
            sku_cats = load_sku_categories(engine())
            assert_category_readable(principal, sku_cats.get(str(row.get("sku") or "")), "commodity recommendation")
        return {**row, "data_classification": "ESTIMATE"}

    @app.get("/api/commodity/recommendations/{rec_id}/evidence")
    def commodity_recommendation_evidence(
        rec_id: UUID,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = commodity_recommendation_store.get_recommendation(engine(), rec_id)
        if row is None:
            raise HTTPException(404, "commodity recommendation not found")
        if principal.allowed_categories is not None:
            sku_cats = load_sku_categories(engine())
            assert_category_readable(principal, sku_cats.get(str(row.get("sku") or "")), "commodity recommendation")
        return {
            "recommendation_id": str(rec_id),
            "commodity_id": row["commodity_id"],
            "sku": row["sku"],
            "source_quote_ids": [str(x) for x in (row["source_quote_ids"] or [])],
            "fx_quote_id": str(row["fx_quote_id"]) if row["fx_quote_id"] else None,
            "exposure_version": row["exposure_version"],
            "contract_version": row["contract_version"],
            "policy_version": row["policy_version"],
            "forecast_reference": row["forecast_reference"],
            "evidence_fingerprint": row["evidence_fingerprint"],
            "content_checksum": row["content_checksum"],
            "assumptions": row["assumptions"],
            "data_classification": "ESTIMATE",
        }

    @app.get("/api/commodity/recommendations/{rec_id}/sensitivity")
    def commodity_recommendation_sensitivity(
        rec_id: UUID,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = commodity_recommendation_store.get_recommendation(engine(), rec_id)
        if row is None:
            raise HTTPException(404, "commodity recommendation not found")
        if principal.allowed_categories is not None:
            sku_cats = load_sku_categories(engine())
            assert_category_readable(principal, sku_cats.get(str(row.get("sku") or "")), "commodity recommendation")
        return {
            "recommendation_id": str(rec_id),
            "assumption_sensitive": row["assumption_sensitive"],
            "escalation_required": row["escalation_required"],
            "reason_codes": row["reason_codes"],
            "assumptions": row["assumptions"],
            "data_classification": "ESTIMATE",
        }

    @app.get("/api/commodity/recommendations/{rec_id}/alternatives")
    def commodity_recommendation_alternatives(
        rec_id: UUID,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = commodity_recommendation_store.get_recommendation(engine(), rec_id)
        if row is None:
            raise HTTPException(404, "commodity recommendation not found")
        if principal.allowed_categories is not None:
            sku_cats = load_sku_categories(engine())
            assert_category_readable(principal, sku_cats.get(str(row.get("sku") or "")), "commodity recommendation")
        return {
            "recommendation_id": str(rec_id),
            "alternative_actions": row["alternative_actions"],
            "data_classification": "ESTIMATE",
        }

    @app.get("/api/commodity/escalations")
    def commodity_escalations(
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = commodity_recommendation_store.list_escalations(
            engine(),
            allowed_categories=principal.allowed_categories,
            limit=limit,
            offset=offset,
        )
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    def _commodity_decide(rec_id: UUID, body: CommodityDecisionRequest, outcome: str, principal: Principal) -> dict[str, Any]:
        if principal.role not in {"pricing_manager", "category_director"}:
            raise HTTPException(403, f"role {principal.role!r} is not permitted to decide commodity recommendations")
        try:
            return commodity_recommendation_store.decide_recommendation(
                engine(),
                recommendation_id=rec_id,
                outcome=outcome,
                actor_id=principal.actor_id,
                actor_role=principal.role,
                authorize_category=lambda category: authorize_decision(principal, category),
                reason=body.reason,
                shown_checksum=body.shown_checksum,
                acknowledge_unvalidated_assumptions=body.acknowledge_unvalidated_assumptions,
            )
        except commodity_recommendation_store.CommodityRecNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except commodity_recommendation_store.CommodityAuthorityError as exc:
            raise HTTPException(403, str(exc)) from exc
        except commodity_recommendation_store.CommodityRiskAckRequired as exc:
            raise HTTPException(422, str(exc)) from exc
        except commodity_recommendation_store.CommodityRecConflict as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/commodity/recommendations/{rec_id}/approve")
    def commodity_approve(
        rec_id: UUID,
        body: CommodityDecisionRequest,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return _commodity_decide(rec_id, body, "APPROVED", principal)

    @app.post("/api/commodity/recommendations/{rec_id}/reject")
    def commodity_reject(
        rec_id: UUID,
        body: CommodityDecisionRequest,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return _commodity_decide(rec_id, body, "REJECTED", principal)

    from api.promotion_routes import register_promotion_routes
    register_promotion_routes(app, engine, active_principal_dep)

    register_collaboration_routes(app, engine, active_principal_dep)

    return app


app = create_app()
