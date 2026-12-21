"""FastAPI app. Run:  uvicorn api.main:app --reload --port 8000
Interactive docs:  http://localhost:8000/docs
"""
from typing import Any, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware

from api import repo
from contracts import DecisionRequest
from contracts.models import ApiErrorDetail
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

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        try:
            return repo.health(engine())
        except Exception as exc:
            raise HTTPException(503, f"database unavailable: {type(exc).__name__}") from exc

    @app.get("/api/me")
    def me(principal: Principal = Depends(active_principal_dep)) -> dict[str, Any]:
        return {
            "actor_id": principal.actor_id,
            "role": principal.role,
            "allowed_categories": sorted(principal.allowed_categories) if principal.allowed_categories is not None else None,
            "simulated": principal.simulated,
        }

    @app.get("/api/products")
    def products() -> list[dict[str, Any]]:
        return repo.products(engine())

    @app.get("/api/recommendations")
    def recommendations(status: Literal["PENDING", "APPROVED", "REJECTED", "EXPIRED"] | None = None
                        ) -> list[dict[str, Any]]:
        return repo.list_recommendations(engine(), status)

    @app.get("/api/recommendations/{rec_id}")
    def recommendation(rec_id: UUID) -> dict[str, Any]:
        try:
            return repo.get_recommendation(engine(), rec_id)
        except repo.NotFound as exc:
            raise HTTPException(404, "recommendation not found") from exc

    @app.get("/api/conflicts")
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
    def audit_log(limit: int = Query(100, ge=1, le=1000), subject: str | None = None) -> dict[str, Any]:
        return repo.audit_log(engine(), limit, subject)

    return app


app = create_app()
