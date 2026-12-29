"""FastAPI app. Run:  uvicorn api.main:app --reload --port 8000
Interactive docs:  http://localhost:8000/docs
"""
from datetime import date
from typing import Any, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware

from api import repo
from contracts import DecisionRequest
from contracts.commercial_decisions import CommercialDecisionRequest
from contracts.commodity_recommendations import CommodityDecisionRequest
from contracts.inventory_recommendations import InventoryDecisionRequest
from contracts.models import ApiErrorDetail
from contracts import api_responses as dto
from infra import (
    commercial_decision_store,
    commodity_recommendation_store,
    commodity_store,
    forecast_store,
    inventory_recommendation_store,
)
from infra.auth import DEMO_HEADER, Principal, authorize_decision, resolve_principal
from infra.db import get_engine
from infra.settings import get_settings


def get_principal(request: Request) -> Principal:
    """FastAPI dependency overridden in tests for role/category checks."""
    return resolve_principal(request)


def create_app(db_url: str | None = None, *, auth_mode: str | None = None) -> FastAPI:
    """App factory: tests pass the test database URL; normal runs use DATABASE_URL."""
    app = FastAPI(title="UC4 Pricing Cockpit API", version="1.1.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[get_settings().ui_origin],
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", DEMO_HEADER],
    )

    def engine():
        return get_engine(db_url)

    def _principal_dep(request: Request) -> Principal:
        return resolve_principal(request, auth_mode=auth_mode)

    # Bind dependency only when caller supplied explicit auth_mode; otherwise use get_principal
    # so app.dependency_overrides[get_principal] works seamlessly in tests.
    active_principal_dep = _principal_dep if auth_mode is not None else get_principal

    @app.get("/api/health", response_model=dto.HealthResponse)
    def health() -> dict[str, Any]:
        try:
            return repo.health(engine())
        except Exception as exc:
            raise HTTPException(503, f"database unavailable: {type(exc).__name__}") from exc

    @app.get("/api/me", response_model=dto.MeResponse)
    def me(principal: Principal = Depends(active_principal_dep)) -> dict[str, Any]:
        return {
            "actor_id": principal.actor_id,
            "role": principal.role,
            "allowed_categories": sorted(principal.allowed_categories) if principal.allowed_categories is not None else None,
            "simulated": principal.simulated,
        }

    @app.get("/api/products", response_model=list[dto.ProductItem])
    def products() -> list[dict[str, Any]]:
        return repo.products(engine())

    @app.get("/api/recommendations", response_model=list[dto.CompetitiveRecSummary])
    def recommendations(status: Literal["PENDING", "APPROVED", "REJECTED", "EXPIRED"] | None = None
                        ) -> list[dict[str, Any]]:
        return repo.list_recommendations(engine(), status)

    @app.get("/api/recommendations/{rec_id}", response_model=dto.CompetitiveRecDetail, response_model_exclude_unset=True)
    def recommendation(rec_id: UUID) -> dict[str, Any]:
        try:
            return repo.get_recommendation(engine(), rec_id)
        except repo.NotFound as exc:
            raise HTTPException(404, "recommendation not found") from exc

    @app.get("/api/conflicts", response_model=list[dto.ConflictItem])
    def conflicts(status: Literal["OPEN", "RESOLVED"] | None = None) -> list[dict[str, Any]]:
        return repo.list_conflicts(engine(), status)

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

    @app.post("/api/recommendations/{rec_id}/approve", response_model=dto.CompetitiveDecisionResponse)
    def approve(
        rec_id: UUID,
        body: DecisionRequest,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return _decide(rec_id, body, "APPROVED", principal)

    @app.post("/api/recommendations/{rec_id}/reject", response_model=dto.CompetitiveDecisionResponse)
    def reject(
        rec_id: UUID,
        body: DecisionRequest,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return _decide(rec_id, body, "REJECTED", principal)

    @app.get("/api/audit", response_model=dto.AuditLogResponse)
    def audit_log(limit: int = Query(100, ge=1, le=1000), subject: str | None = None) -> dict[str, Any]:
        return repo.audit_log(engine(), limit, subject)

    # -----------------------------------------------------------------------
    # Phase 2C-8 read-only forecasting, risk & replenishment APIs (ESTIMATE)
    # -----------------------------------------------------------------------
    @app.get("/api/forecast-runs", response_model=dto.ForecastRunListResponse)
    def forecast_runs(
        world_version: str | None = None,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = forecast_store.list_forecast_runs(engine(), world_version=world_version, limit=limit, offset=offset)
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    @app.get("/api/forecast-runs/{run_id}", response_model=dto.ForecastRunDetailResponse)
    def forecast_run_detail(
        run_id: UUID,
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = forecast_store.get_forecast_run(engine(), run_id)
        if row is None:
            raise HTTPException(404, "forecast run not found")
        return {**row, "data_classification": "ESTIMATE"}

    @app.get("/api/forecasts", response_model=dto.DailyForecastListResponse)
    def forecasts(
        sku: str | None = None,
        store_id: str | None = None,
        world_version: str | None = None,
        origin_date: date | None = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = forecast_store.list_forecasts(
            engine(), sku=sku, store_id=store_id, world_version=world_version,
            origin_date=origin_date, limit=limit, offset=offset,
        )
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    @app.get("/api/forecast-models", response_model=dto.ForecastModelListResponse)
    def forecast_models(
        limit: int = Query(50, ge=1, le=200),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = forecast_store.list_models(engine(), limit=limit)
        return {"items": items, "limit": limit, "data_classification": "ESTIMATE"}

    @app.get("/api/inventory-risks", response_model=dto.InventoryRiskListResponse)
    def inventory_risks(
        sku: str | None = None,
        location_id: str | None = None,
        risk_classification: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = forecast_store.list_inventory_risks(
            engine(), sku=sku, location_id=location_id,
            risk_classification=risk_classification, limit=limit, offset=offset,
        )
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    @app.get("/api/replenishment-estimates", response_model=dto.ReplenishmentEstimateListResponse)
    def replenishment_estimates(
        sku: str | None = None,
        location_id: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = forecast_store.list_replenishment_estimates(
            engine(), sku=sku, location_id=location_id, limit=limit, offset=offset,
        )
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    @app.get("/api/forecasts/{forecast_id}", response_model=dto.DailyForecastDetailResponse)
    def forecast_detail(
        forecast_id: UUID,
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = forecast_store.get_forecast(engine(), forecast_id)
        if row is None:
            raise HTTPException(404, "forecast not found")
        return {**row, "data_classification": "ESTIMATE"}

    @app.get("/api/forecast-performance", response_model=dto.ForecastPerformanceListResponse)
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

    @app.get("/api/inventory-risks/{risk_id}", response_model=dto.InventoryRiskDetailResponse)
    def inventory_risk_detail(
        risk_id: UUID,
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = forecast_store.get_inventory_risk(engine(), risk_id)
        if row is None:
            raise HTTPException(404, "inventory risk assessment not found")
        return {**row, "data_classification": "ESTIMATE"}

    @app.get("/api/replenishment-estimates/{estimate_id}", response_model=dto.ReplenishmentEstimateDetailResponse)
    def replenishment_estimate_detail(
        estimate_id: UUID,
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = forecast_store.get_replenishment_estimate(engine(), estimate_id)
        if row is None:
            raise HTTPException(404, "replenishment estimate not found")
        return {**row, "data_classification": "ESTIMATE"}

    # -----------------------------------------------------------------------
    # Phase 2D Inventory Allocation Agent APIs (TCS FR-4.03; no execution!)
    # -----------------------------------------------------------------------
    @app.get("/api/inventory/agent-runs", response_model=dto.InventoryAgentRunListResponse)
    def inventory_agent_runs(
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = inventory_recommendation_store.list_agent_runs(engine(), limit=limit, offset=offset)
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    @app.get("/api/inventory/recommendations", response_model=dto.InventoryRecListResponse)
    def inventory_recommendations(
        status: str | None = None,
        sku: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = inventory_recommendation_store.list_recommendations(
            engine(), status=status, sku=sku, limit=limit, offset=offset
        )
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    @app.get("/api/inventory/recommendations/{rec_id}", response_model=dto.InventoryRecDetailResponse)
    def inventory_recommendation_detail(
        rec_id: UUID,
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = inventory_recommendation_store.get_recommendation(engine(), rec_id)
        if row is None:
            raise HTTPException(404, "inventory recommendation not found")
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

    @app.post("/api/inventory/recommendations/{rec_id}/approve", response_model=dto.AgentDecisionResponse)
    def inventory_approve(
        rec_id: UUID,
        body: InventoryDecisionRequest,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return _inv_decide(rec_id, body, "APPROVED", principal)

    @app.get("/api/inventory/summary", response_model=dto.InventorySummaryResponse)
    def inventory_summary(
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return inventory_recommendation_store.summary(engine())

    @app.post("/api/inventory/recommendations/{rec_id}/reject", response_model=dto.AgentDecisionResponse)
    def inventory_reject(
        rec_id: UUID,
        body: InventoryDecisionRequest,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return _inv_decide(rec_id, body, "REJECTED", principal)

    # -----------------------------------------------------------------------
    # Phase 2E Commercial Decision Agent APIs (TCS FR-4.06; no execution!)
    # -----------------------------------------------------------------------
    @app.get("/api/commercial/summary", response_model=dto.CommercialSummaryResponse)
    def commercial_summary(
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return commercial_decision_store.summary(engine())

    @app.get("/api/commercial/agent-runs", response_model=dto.CommercialAgentRunListResponse)
    def commercial_agent_runs(
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = commercial_decision_store.list_agent_runs(engine(), limit=limit, offset=offset)
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    @app.get("/api/commercial/recommendations", response_model=dto.CommercialRecListResponse)
    def commercial_recommendations(
        status: str | None = None,
        sku: str | None = None,
        category: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = commercial_decision_store.list_recommendations(
            engine(), status=status, sku=sku, category=category, limit=limit, offset=offset
        )
        return {"items": items, "limit": limit, "offset": offset, "data_classification": "ESTIMATE"}

    @app.get("/api/commercial/recommendations/{rec_id}", response_model=dto.CommercialRecDetailResponse)
    def commercial_recommendation_detail(
        rec_id: UUID,
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        from engines.commercial_provenance import normalize_agent_contributions_from_row

        row = commercial_decision_store.get_recommendation(engine(), rec_id)
        if row is None:
            raise HTTPException(404, "commercial recommendation not found")
        provenance = normalize_agent_contributions_from_row(row)
        return {
            **row,
            "provenance_schema_version": provenance["snapshot_schema_version"],
            "agent_contributions": provenance["agent_contributions"],
            "data_classification": "ESTIMATE",
        }

    @app.get("/api/commercial/recommendations/{rec_id}/alternatives", response_model=dto.CommercialAlternativesResponse)
    def commercial_recommendation_alternatives(
        rec_id: UUID,
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = commercial_decision_store.get_recommendation(engine(), rec_id)
        if row is None:
            raise HTTPException(404, "commercial recommendation not found")
        return {"recommendation_id": str(rec_id), "alternatives": row["alternatives"], "data_classification": "ESTIMATE"}

    @app.get("/api/commercial/recommendations/{rec_id}/evidence", response_model=dto.CommercialEvidenceResponse)
    def commercial_recommendation_evidence(
        rec_id: UUID,
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        from engines.commercial_provenance import normalize_agent_contributions_from_row

        row = commercial_decision_store.get_recommendation(engine(), rec_id)
        if row is None:
            raise HTTPException(404, "commercial recommendation not found")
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

    @app.get("/api/commercial/recommendations/{rec_id}/sensitivity", response_model=dto.CommercialSensitivityResponse)
    def commercial_recommendation_sensitivity(
        rec_id: UUID,
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = commercial_decision_store.get_recommendation(engine(), rec_id)
        if row is None:
            raise HTTPException(404, "commercial recommendation not found")
        return {
            "recommendation_id": str(rec_id),
            "assumption_sensitive": row["assumption_sensitive"],
            "financial_status": row["financial_status"],
            "net_contribution_low": row["net_contribution_low"],
            "net_contribution_high": row["net_contribution_high"],
            "assumptions": row["assumptions"],
            "data_classification": "ESTIMATE",
        }

    @app.get("/api/commercial/escalations", response_model=dto.CommercialRecListResponse)
    def commercial_escalations(
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        items = commercial_decision_store.list_escalations(engine(), limit=limit, offset=offset)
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

    @app.post("/api/commercial/recommendations/{rec_id}/approve", response_model=dto.AgentDecisionResponse)
    def commercial_approve(
        rec_id: UUID,
        body: CommercialDecisionRequest,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return _comm_decide(rec_id, body, "APPROVED", principal)

    @app.post("/api/commercial/recommendations/{rec_id}/reject", response_model=dto.AgentDecisionResponse)
    def commercial_reject(
        rec_id: UUID,
        body: CommercialDecisionRequest,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return _comm_decide(rec_id, body, "REJECTED", principal)

    # -----------------------------------------------------------------------
    # Phase 3 Commodity Intelligence Agent APIs (TCS FR-4.01; no execution!)
    # -----------------------------------------------------------------------
    @app.get("/api/commodity/summary", response_model=dto.CommoditySummaryResponse)
    def commodity_summary(
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return commodity_recommendation_store.summary(engine())

    @app.get("/api/commodity/instruments", response_model=dto.CommodityInstrumentListResponse)
    def commodity_instruments(
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return {
            "items": commodity_store.list_instruments(engine(), limit=limit, offset=offset),
            "limit": limit, "offset": offset, "data_classification": "SYNTHETIC_MASTER",
        }

    @app.get("/api/commodity/quotes", response_model=dto.CommodityQuoteListResponse)
    def commodity_quotes(
        commodity_id: str | None = None,
        status: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return {
            "items": commodity_store.list_quotes(engine(), commodity_id=commodity_id, status=status, limit=limit, offset=offset),
            "limit": limit, "offset": offset, "data_classification": "SYNTHETIC_FEED",
        }

    @app.get("/api/commodity/exposures", response_model=dto.CommodityExposureListResponse)
    def commodity_exposures(
        sku: str | None = None,
        commodity_id: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return {
            "items": commodity_store.list_exposures(engine(), sku=sku, commodity_id=commodity_id, limit=limit, offset=offset),
            "limit": limit, "offset": offset, "data_classification": "ASSUMPTION",
        }

    @app.get("/api/commodity/forecasts", response_model=dto.CommodityForecastListResponse)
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

    @app.get("/api/commodity/cost-estimates", response_model=dto.CommodityCostEstimateListResponse)
    def commodity_cost_estimates(
        sku: str | None = None,
        commodity_id: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return {
            "items": commodity_store.list_cost_estimates(engine(), sku=sku, commodity_id=commodity_id, limit=limit, offset=offset),
            "limit": limit, "offset": offset, "data_classification": "ESTIMATE",
        }

    @app.get("/api/commodity/agent-runs", response_model=dto.CommodityAgentRunListResponse)
    def commodity_agent_runs(
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return {
            "items": commodity_recommendation_store.list_agent_runs(engine(), limit=limit, offset=offset),
            "limit": limit, "offset": offset, "data_classification": "ESTIMATE",
        }

    @app.get("/api/commodity/recommendations", response_model=dto.CommodityRecListResponse)
    def commodity_recommendations(
        status: str | None = None,
        sku: str | None = None,
        commodity_id: str | None = None,
        evidence_quality: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return {
            "items": commodity_recommendation_store.list_recommendations(
                engine(), status=status, sku=sku, commodity_id=commodity_id,
                evidence_quality=evidence_quality, limit=limit, offset=offset,
            ),
            "limit": limit, "offset": offset, "data_classification": "ESTIMATE",
        }

    @app.get("/api/commodity/recommendations/{rec_id}", response_model=dto.CommodityRecDetailResponse)
    def commodity_recommendation_detail(
        rec_id: UUID,
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = commodity_recommendation_store.get_recommendation(engine(), rec_id)
        if row is None:
            raise HTTPException(404, "commodity recommendation not found")
        return {**row, "data_classification": "ESTIMATE"}

    @app.get("/api/commodity/recommendations/{rec_id}/evidence", response_model=dto.CommodityEvidenceResponse)
    def commodity_recommendation_evidence(
        rec_id: UUID,
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = commodity_recommendation_store.get_recommendation(engine(), rec_id)
        if row is None:
            raise HTTPException(404, "commodity recommendation not found")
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

    @app.get("/api/commodity/recommendations/{rec_id}/sensitivity", response_model=dto.CommoditySensitivityResponse)
    def commodity_recommendation_sensitivity(
        rec_id: UUID,
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = commodity_recommendation_store.get_recommendation(engine(), rec_id)
        if row is None:
            raise HTTPException(404, "commodity recommendation not found")
        return {
            "recommendation_id": str(rec_id),
            "assumption_sensitive": row["assumption_sensitive"],
            "escalation_required": row["escalation_required"],
            "reason_codes": row["reason_codes"],
            "assumptions": row["assumptions"],
            "data_classification": "ESTIMATE",
        }

    @app.get("/api/commodity/recommendations/{rec_id}/alternatives", response_model=dto.CommodityAlternativesResponse)
    def commodity_recommendation_alternatives(
        rec_id: UUID,
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        row = commodity_recommendation_store.get_recommendation(engine(), rec_id)
        if row is None:
            raise HTTPException(404, "commodity recommendation not found")
        return {
            "recommendation_id": str(rec_id),
            "alternative_actions": row["alternative_actions"],
            "data_classification": "ESTIMATE",
        }

    @app.get("/api/commodity/escalations", response_model=dto.CommodityRecListResponse)
    def commodity_escalations(
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        _principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return {
            "items": commodity_recommendation_store.list_escalations(engine(), limit=limit, offset=offset),
            "limit": limit, "offset": offset, "data_classification": "ESTIMATE",
        }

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

    @app.post("/api/commodity/recommendations/{rec_id}/approve", response_model=dto.AgentDecisionResponse)
    def commodity_approve(
        rec_id: UUID,
        body: CommodityDecisionRequest,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return _commodity_decide(rec_id, body, "APPROVED", principal)

    @app.post("/api/commodity/recommendations/{rec_id}/reject", response_model=dto.AgentDecisionResponse)
    def commodity_reject(
        rec_id: UUID,
        body: CommodityDecisionRequest,
        principal: Principal = Depends(active_principal_dep),
    ) -> dict[str, Any]:
        return _commodity_decide(rec_id, body, "REJECTED", principal)

    from api.promotion_routes import register_promotion_routes
    register_promotion_routes(app, engine, active_principal_dep)

    return app


app = create_app()
