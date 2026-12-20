"""FastAPI app. Run:  uvicorn api.main:app --reload --port 8000
Interactive docs:  http://localhost:8000/docs
"""
from typing import Any, Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

from api import repo
from api.schemas import DecisionRequest
from infra.db import get_engine
from infra.settings import get_settings


def create_app(db_url: str | None = None) -> FastAPI:
    """App factory: tests pass the test database URL; normal runs use DATABASE_URL."""
    app = FastAPI(title="UC4 Pricing Cockpit API", version="1.0.0")
    app.add_middleware(CORSMiddleware, allow_origins=[get_settings().ui_origin],
                       allow_methods=["GET", "POST"], allow_headers=["Content-Type"])

    def engine():
        return get_engine(db_url)

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        try:
            return repo.health(engine())
        except Exception as exc:
            raise HTTPException(503, f"database unavailable: {type(exc).__name__}") from exc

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

    def _decide(rec_id: UUID, body: DecisionRequest, outcome: str) -> dict[str, Any]:
        try:
            return repo.decide(engine(), rec_id, outcome, body.actor, body.reason, body.shown_checksum)
        except repo.NotFound as exc:
            raise HTTPException(404, "recommendation not found") from exc
        except repo.Conflict as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/recommendations/{rec_id}/approve")
    def approve(rec_id: UUID, body: DecisionRequest) -> dict[str, Any]:
        return _decide(rec_id, body, "APPROVED")

    @app.post("/api/recommendations/{rec_id}/reject")
    def reject(rec_id: UUID, body: DecisionRequest) -> dict[str, Any]:
        return _decide(rec_id, body, "REJECTED")

    @app.get("/api/audit")
    def audit_log(limit: int = Query(100, ge=1, le=1000), subject: str | None = None) -> dict[str, Any]:
        return repo.audit_log(engine(), limit, subject)

    @app.get("/api/audit/verify")
    def audit_verify() -> dict[str, Any]:
        return repo.verify(engine())

    return app


app = create_app()
