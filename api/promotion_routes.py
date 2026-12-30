"""FastAPI routes for the Promotion Optimization Agent (`/api/promotion/*`, Phase 5-FINAL).

Security & scoping (P14):
- ALL `/api/promotion/*` GET and POST routes require `principal_dep` (AUTH_MODE=deny fails closed).
- `GET /api/health` remains intentionally public.
- Restricted-category principals can ONLY see counts, totals, lists, portfolios, and details
  for their `allowed_categories` (out-of-scope detail rows return HTTP 404).
- `promo_sensitivity` preserves ALL original inputs including verified supplier funding.
- `promo_draft_plans` applies identical world/scenario/category/currency/principal filters.
- `_decide` rejects conflicting route vs `body.decision` with HTTP 422 and zero side effects.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Callable, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query
from sqlalchemy import text

from contracts.promotion import FundingTerms, PromotionDecisionRequest
from engines.promotion import evaluate_promotion_economics
from infra import promotion_portfolio, promotion_store
from infra.auth import Principal, authorize_decision


def _row_to_dict(row: Any) -> dict[str, Any]:
    out = {}
    for k, v in dict(row).items():
        if hasattr(v, "isoformat"):
            out[k] = v.isoformat()
        elif isinstance(v, UUID):
            out[k] = str(v)
        elif hasattr(v, "quantize"):
            out[k] = str(v)
        else:
            out[k] = v
    return out


def _category_in_scope(principal: Principal, category: str | None) -> bool:
    if principal.allowed_categories is None:
        return True
    return bool(category and category in principal.allowed_categories)


def _apply_principal_category_filter(
    principal: Principal,
    requested_category: str | None,
    clauses: list[str],
    params: dict[str, Any],
    column: str = "category",
) -> bool:
    """Append principal category restriction. Returns False if intersection is guaranteed empty."""
    if requested_category:
        if not _category_in_scope(principal, requested_category):
            return False
        clauses.append(f"{column} = :_req_cat")
        params["_req_cat"] = requested_category
        return True
    if principal.allowed_categories is not None:
        if not principal.allowed_categories:
            return False
        clauses.append(f"{column} = ANY(:_allowed_cats)")
        params["_allowed_cats"] = sorted(principal.allowed_categories)
    return True


def register_promotion_routes(
    app: FastAPI,
    engine_fn: Callable[[], Any],
    principal_dep: Callable[..., Principal],
) -> None:
    @app.get("/api/promotion/summary")
    def promo_summary(
        world_version: str | None = None,
        scenario_id: str | None = None,
        category: str | None = None,
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: dict[str, Any] = {}
        if world_version:
            clauses.append("world_version = :wv")
            params["wv"] = world_version
        if scenario_id:
            clauses.append("scenario_id = :sc")
            params["sc"] = scenario_id
        if not _apply_principal_category_filter(principal, category, clauses, params):
            return {
                "counts_by_status": {},
                "pending_escalations": 0,
                "impact_classification": "ESTIMATE",
                "execution_status": "DISABLED_NO_PROMOTION_EXECUTED",
            }
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        esc_where = f"{where} AND status='PENDING' AND requires_escalation=true" if where else "WHERE status='PENDING' AND requires_escalation=true"
        with engine_fn().connect() as conn:
            # Static WHERE predicates only; all filter values bound via params.
            counts = {
                str(r[0]): int(r[1])
                for r in conn.execute(text(f"SELECT status, count(*) FROM promotion.recommendation {where} GROUP BY status"), params).all()  # nosec B608
            }
            esc = int(conn.execute(text(f"SELECT count(*) FROM promotion.recommendation {esc_where}"), params).scalar_one())  # nosec B608
            return {
                "counts_by_status": counts,
                "pending_escalations": esc,
                "impact_classification": "ESTIMATE",
                "execution_status": "DISABLED_NO_PROMOTION_EXECUTED",
            }

    @app.get("/api/promotion/runs")
    def promo_runs(
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        with engine_fn().connect() as conn:
            if principal.allowed_categories is not None:
                if not principal.allowed_categories:
                    return {"items": [], "limit": limit, "offset": offset}
                rows = conn.execute(
                    text("""
                        SELECT DISTINCT ar.*
                        FROM promotion.agent_run ar
                        JOIN promotion.recommendation r ON r.run_id = ar.run_id
                        WHERE r.category = ANY(:allowed)
                        ORDER BY ar.created_at DESC
                        LIMIT :lim OFFSET :off
                    """),
                    {"allowed": sorted(principal.allowed_categories), "lim": limit, "off": offset},
                ).mappings().all()
            else:
                rows = conn.execute(
                    text("SELECT * FROM promotion.agent_run ORDER BY created_at DESC LIMIT :lim OFFSET :off"),
                    {"lim": limit, "off": offset},
                ).mappings().all()
            return {"items": [_row_to_dict(r) for r in rows], "limit": limit, "offset": offset}

    @app.get("/api/promotion/historical")
    def promo_historical(
        sku: str | None = None,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        if principal.allowed_categories is not None:
            # Scope historical episodes through authoritative core.product.category
            if not principal.allowed_categories:
                return {"items": [], "limit": limit, "offset": offset}
            params: dict[str, Any] = {"allowed": sorted(principal.allowed_categories), "lim": limit, "off": offset}
            sku_clause = ""
            if sku:
                sku_clause = "AND h.sku = :sku"
                params["sku"] = sku
            with engine_fn().connect() as conn:
                # sku_clause is an internal static literal or empty string; values bound.
                rows = conn.execute(
                    text(f"""
                        SELECT h.*
                        FROM promotion.historical_performance h
                        JOIN core.product p ON p.sku = h.sku AND p.world_version = h.world_version
                        WHERE p.category = ANY(:allowed) {sku_clause}
                        ORDER BY h.window_start DESC
                        LIMIT :lim OFFSET :off
                    """),  # nosec B608
                    params,
                ).mappings().all()
                return {"items": [_row_to_dict(r) for r in rows], "limit": limit, "offset": offset}
        with engine_fn().connect() as conn:
            if sku:
                rows = conn.execute(
                    text("SELECT * FROM promotion.historical_performance WHERE sku = :sku ORDER BY window_start DESC LIMIT :lim OFFSET :off"),
                    {"sku": sku, "lim": limit, "off": offset},
                ).mappings().all()
            else:
                rows = conn.execute(
                    text("SELECT * FROM promotion.historical_performance ORDER BY window_start DESC LIMIT :lim OFFSET :off"),
                    {"lim": limit, "off": offset},
                ).mappings().all()
            return {"items": [_row_to_dict(r) for r in rows], "limit": limit, "offset": offset}

    @app.get("/api/promotion/recommendations")
    def promo_list(
        status: Literal["PENDING", "APPROVED", "REJECTED", "SUPERSEDED"] | None = None,
        category: str | None = None,
        sku: str | None = None,
        world_version: str | None = None,
        scenario_id: str | None = None,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: dict[str, Any] = {"lim": limit, "off": offset}
        if status:
            clauses.append("status = :status")
            params["status"] = status
        if not _apply_principal_category_filter(principal, category, clauses, params):
            return {"items": [], "total": 0, "limit": limit, "offset": offset}
        if sku:
            clauses.append("sku = :sku")
            params["sku"] = sku
        if world_version:
            clauses.append("world_version = :wv")
            params["wv"] = world_version
        if scenario_id:
            clauses.append("scenario_id = :sc")
            params["sc"] = scenario_id
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with engine_fn().connect() as conn:
            # Static WHERE predicates only; all filter values bound via params.
            rows = conn.execute(
                text(f"SELECT * FROM promotion.recommendation {where} ORDER BY created_at DESC LIMIT :lim OFFSET :off"),  # nosec B608
                params,
            ).mappings().all()
            total = int(conn.execute(
                text(f"SELECT count(*) FROM promotion.recommendation {where}"),  # nosec B608
                {k: v for k, v in params.items() if k not in ("lim", "off")},
            ).scalar_one())
            return {"items": [_row_to_dict(r) for r in rows], "total": total, "limit": limit, "offset": offset}

    def _get_rec_row(rec_id: UUID, principal: Principal) -> dict[str, Any]:
        with engine_fn().connect() as conn:
            row = conn.execute(
                text("SELECT * FROM promotion.recommendation WHERE recommendation_id = :id"),
                {"id": rec_id},
            ).mappings().first()
            if row is None or not _category_in_scope(principal, str(row["category"])):
                raise HTTPException(404, "promotion recommendation not found")
            return _row_to_dict(row)

    @app.get("/api/promotion/recommendations/{rec_id}")
    def promo_detail(rec_id: UUID, principal: Principal = Depends(principal_dep)) -> dict[str, Any]:
        return _get_rec_row(rec_id, principal)

    @app.get("/api/promotion/recommendations/{rec_id}/alternatives")
    def promo_alternatives(rec_id: UUID, principal: Principal = Depends(principal_dep)) -> dict[str, Any]:
        r = _get_rec_row(rec_id, principal)
        return {"recommendation_id": str(rec_id), "alternatives": r["alternatives_json"], "impact_classification": "ESTIMATE"}

    @app.get("/api/promotion/recommendations/{rec_id}/evidence")
    def promo_evidence(rec_id: UUID, principal: Principal = Depends(principal_dep)) -> dict[str, Any]:
        r = _get_rec_row(rec_id, principal)
        return {
            "recommendation_id": str(rec_id),
            "evidence_ids": r["evidence_ids"],
            "evidence_fingerprint": r["evidence_fingerprint"],
            "content_checksum": r["content_checksum"],
            "policy_version": r["policy_version"],
            "policy_digest": r["policy_digest"],
            "calculation_version": r["calculation_version"],
            "knowledge_cutoff": r["knowledge_cutoff"],
        }

    @app.get("/api/promotion/recommendations/{rec_id}/sensitivity")
    def promo_sensitivity(rec_id: UUID, principal: Principal = Depends(principal_dep)) -> dict[str, Any]:
        r = _get_rec_row(rec_id, principal)
        alts = r.get("alternatives_json") or []
        if not alts:
            return {"recommendation_id": str(rec_id), "scenarios": [], "impact_classification": "ESTIMATE", "execution_status": "DISABLED_NO_PROMOTION_EXECUTED"}
        cand = next((a for a in alts if a.get("is_selected")), alts[0])
        a0 = cand["economics"]
        raw_f = cand.get("funding") or {}
        funding = FundingTerms(
            funding_id=raw_f.get("funding_id"),
            supplier_name=raw_f.get("supplier_name"),
            per_unit_funding=Decimal(str(raw_f.get("per_unit_funding", "0.00"))),
            cap_amount=Decimal(str(raw_f["cap_amount"])) if raw_f.get("cap_amount") is not None else None,
            verified=bool(raw_f.get("verified", False)),
            currency=str(raw_f.get("currency", a0.get("currency", "GBP"))),
        )
        cur = str(a0.get("currency", "GBP"))
        base_q = int(a0["expected_demand_units"])
        scenarios = []
        for mult_label, delta_q in (("DOWNSIDE_-15PCT", -max(1, int(base_q * 0.15))), ("BASE", 0), ("UPSIDE_+15PCT", max(1, int(base_q * 0.15)))):
            econ = evaluate_promotion_economics(
                regular_price=Decimal(str(a0["regular_price"])),
                promo_price=Decimal(str(a0["promo_price"])),
                unit_cost=Decimal(str(a0["unit_cost"])),
                baseline_fulfilled_units=int(a0["baseline_fulfilled_units"]),
                expected_demand_units=max(0, base_q + delta_q),
                available_stock_units=int(a0["available_stock_units"]),
                incremental_fixed_cost=Decimal(str(a0.get("incremental_fixed_cost", "0.00"))),
                incremental_logistics_cost=Decimal(str(a0.get("incremental_logistics_cost", "0.00"))),
                cannibalization_cost=Decimal(str(a0.get("cannibalization_cost", "0.00"))),
                post_event_displacement_cost=Decimal(str(a0.get("post_event_displacement_cost", "0.00"))),
                evidenced_halo_benefit=Decimal(str(a0.get("evidenced_halo_benefit", "0.00"))),
                funding=funding,
                currency=cur,
            )
            scenarios.append({
                "scenario": mult_label,
                "expected_demand_units": econ.expected_demand_units,
                "fulfilled_units": econ.fulfilled_units,
                "verified_funding_applied": str(econ.verified_funding_applied),
                "net_contribution": str(econ.net_contribution),
                "delta_vs_baseline": str(econ.delta_vs_baseline),
            })
        return {
            "recommendation_id": str(rec_id),
            "currency": cur,
            "scenarios": scenarios,
            "impact_classification": "ESTIMATE",
            "execution_status": "DISABLED_NO_PROMOTION_EXECUTED",
        }

    @app.get("/api/promotion/draft-plans")
    def promo_draft_plans(
        category: str | None = None,
        world_version: str | None = None,
        scenario_id: str | None = None,
        currency: str | None = None,
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        clauses = ["r.status = 'PENDING'", "r.action IN ('PROPOSE_PROMOTION', 'ESCALATE_REVIEW')"]
        res_clauses = ["b.status = 'RESERVED'"]
        params: dict[str, Any] = {}
        if not _apply_principal_category_filter(principal, category, clauses, params, column="r.category"):
            return {
                "filters": {"category": category, "world_version": world_version, "scenario_id": scenario_id, "currency": currency},
                "draft_items": [],
                "total_reserved_budget": "0.00",
                "impact_classification": "ESTIMATE",
                "execution_status": "DISABLED_NO_PROMOTION_EXECUTED",
            }
        # Mirror identical category predicate on budget_reservation totals
        if category:
            res_clauses.append("b.category = :_req_cat")
        elif principal.allowed_categories is not None:
            res_clauses.append("b.category = ANY(:_allowed_cats)")
        if world_version:
            clauses.append("r.world_version = :wv")
            res_clauses.append("b.world_version = :wv")
            params["wv"] = world_version
        if scenario_id:
            clauses.append("r.scenario_id = :sc")
            res_clauses.append("b.scenario_id = :sc")
            params["sc"] = scenario_id
        if currency:
            clauses.append("r.currency = :cur")
            res_clauses.append("b.currency = :cur")
            params["cur"] = currency
        with engine_fn().connect() as conn:
            # Static WHERE predicates only; all filter values bound via params.
            rows = conn.execute(
                text(f"""
                    SELECT r.recommendation_id, r.campaign_ref, r.world_version, r.scenario_id,
                           r.category, r.sku, r.store_scope, r.currency, r.action, r.cycle_id,
                           r.delta_vs_baseline, r.incremental_fixed_cost, r.requires_escalation
                    FROM promotion.recommendation r
                    WHERE {' AND '.join(clauses)}
                    ORDER BY r.category, r.sku
                """),  # nosec B608
                params,
            ).mappings().all()
            res_total = conn.execute(
                text(f"SELECT COALESCE(SUM(b.reserved_amount), 0) FROM promotion.budget_reservation b WHERE {' AND '.join(res_clauses)}"),  # nosec B608
                params,
            ).scalar_one()
            return {
                "filters": {"category": category, "world_version": world_version, "scenario_id": scenario_id, "currency": currency},
                "draft_items": [_row_to_dict(r) for r in rows],
                "total_reserved_budget": str(res_total),
                "impact_classification": "ESTIMATE",
                "execution_status": "DISABLED_NO_PROMOTION_EXECUTED",
            }

    @app.get("/api/promotion/portfolios")
    def promo_portfolios(
        category: str | None = None,
        cycle_id: str | None = None,
        world_version: str | None = None,
        scenario_id: str | None = None,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(principal_dep),
    ) -> dict[str, Any]:
        if category and not _category_in_scope(principal, category):
            return {"items": [], "limit": limit, "offset": offset, "impact_classification": "ESTIMATE"}
        with engine_fn().connect() as conn:
            rows = promotion_portfolio.list_portfolio_plans(
                conn,
                allowed_categories=principal.allowed_categories,
                category=category,
                cycle_id=cycle_id,
                world_version=world_version,
                scenario_id=scenario_id,
                limit=limit,
                offset=offset,
            )
        return {
            "items": [_row_to_dict(r) for r in rows],
            "limit": limit,
            "offset": offset,
            "impact_classification": "ESTIMATE",
            "execution_status": "DISABLED_NO_PROMOTION_EXECUTED",
        }

    @app.get("/api/promotion/portfolios/{plan_id}")
    def promo_portfolio_detail(plan_id: UUID, principal: Principal = Depends(principal_dep)) -> dict[str, Any]:
        with engine_fn().connect() as conn:
            row = promotion_portfolio.get_portfolio_plan(conn, plan_id)
        if row is None or not _category_in_scope(principal, str(row["category"])):
            raise HTTPException(404, "promotion portfolio plan not found")
        lines = [_row_to_dict(line) for line in row.pop("lines", [])]
        return {**_row_to_dict(row), "lines": lines}

    def _decide(rec_id: UUID, body: PromotionDecisionRequest, outcome: str, principal: Principal) -> dict[str, Any]:
        if body.decision != outcome:
            raise HTTPException(422, f"route outcome {outcome} conflicts with body.decision {body.decision}")
        if not body.acknowledged_estimate or (outcome == "APPROVED" and not body.acknowledged_risks):
            raise HTTPException(422, "mandatory estimate and risk acknowledgements are required")
        with engine_fn().connect() as conn:
            cat = conn.execute(text("SELECT category FROM promotion.recommendation WHERE recommendation_id = :id"), {"id": rec_id}).scalar()
            if cat is None:
                raise HTTPException(404, "promotion recommendation not found")
        authorize_decision(principal, str(cat))
        try:
            with engine_fn().begin() as conn:
                return promotion_store.record_decision(
                    conn,
                    recommendation_id=rec_id,
                    decision=outcome,
                    decided_by=principal.actor_id,
                    decided_role=principal.role,
                    reason=body.reason,
                    shown_checksum=body.shown_checksum,
                    acknowledged_estimate=body.acknowledged_estimate,
                    acknowledged_risks=body.acknowledged_risks,
                )
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except promotion_store.PromotionConflictError as exc:
            raise HTTPException(409, {"code": exc.code, "message": str(exc), "reason_codes": exc.reason_codes}) from exc

    @app.post("/api/promotion/recommendations/{rec_id}/approve")
    def promo_approve(rec_id: UUID, body: PromotionDecisionRequest, principal: Principal = Depends(principal_dep)) -> dict[str, Any]:
        return _decide(rec_id, body, "APPROVED", principal)

    @app.post("/api/promotion/recommendations/{rec_id}/reject")
    def promo_reject(rec_id: UUID, body: PromotionDecisionRequest, principal: Principal = Depends(principal_dep)) -> dict[str, Any]:
        return _decide(rec_id, body, "REJECTED", principal)
