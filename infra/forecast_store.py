"""PostgreSQL persistence & read-only query adapter for Phase 2C-8.

Guarantees:
- Idempotent persistence with explicit conflicting-replay rejection.
- Atomic transactional outbox publication via existing `publish_event(conn, envelope)`.
- Never overwrites immutable accepted forecast runs.
- Deterministic ordering and bounded pagination on all read queries.
"""
from datetime import UTC, date, datetime
import json
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text

from contracts.events import (
    EventEnvelope,
    ForecastGeneratedPayload,
    InventoryReplenishmentEstimatedPayload,
    InventoryRiskAssessedPayload,
)
from contracts.forecasting import (
    InventoryRiskAssessment,
    ModelCardRecord,
    ReplenishmentEstimate,
    SeriesForecastResult,
)
from infra.events.store import publish_event


class ForecastConflictError(ValueError):
    """Raised when an idempotency key is replayed with conflicting semantic evidence."""


def save_model_version(conn: Connection, card: ModelCardRecord) -> None:
    conn.execute(text("""
        INSERT INTO forecasting.model_version (
            model_id, algorithm_version, feature_profile, feature_spec_version,
            training_world, training_cutoff, training_fingerprint, target_type,
            lifecycle_state, parameters, metrics, selection_rationale, seed
        ) VALUES (
            :model_id, :algorithm_version, :feature_profile, :feature_spec_version,
            :training_world, :training_cutoff, :training_fingerprint, :target_type,
            :lifecycle_state, CAST(:parameters AS jsonb), CAST(:metrics AS jsonb),
            :selection_rationale, :seed
        )
        ON CONFLICT (model_id, algorithm_version, training_fingerprint) DO NOTHING
    """), {
        "model_id": card.model_id,
        "algorithm_version": card.algorithm_version,
        "feature_profile": card.feature_profile,
        "feature_spec_version": card.feature_spec_version,
        "training_world": card.training_world,
        "training_cutoff": card.training_cutoff,
        "training_fingerprint": card.training_fingerprint,
        "target_type": card.target_type.value,
        "lifecycle_state": card.lifecycle_state,
        "parameters": json.dumps(card.parameters, sort_keys=True),
        "metrics": json.dumps(card.metrics, sort_keys=True),
        "selection_rationale": card.selection_rationale,
        "seed": card.seed,
    })


def persist_forecast_run(
    conn: Connection,
    *,
    run_id: UUID,
    idempotency_key: str,
    results: list[SeriesForecastResult],
    feature_fingerprint: str,
    evidence_fingerprint: str,
    policy_version: str = "forecasting@1.0.0",
    calculation_version: str = "forecast-pipeline@1.0.0",
    knowledge_cutoff: datetime | None = None,
    publish_outbox: bool = True,
) -> tuple[str, UUID]:
    """Persist forecast run & steps atomically with `forecast.generated.v1` outbox event.

    Returns `("CREATED" | "EXACT_REPLAY", run_id)`.
    """
    if not results:
        raise ValueError("cannot persist an empty forecast run")
    # Serialize with commercial approval revalidation for the affected SKU(s)
    for sku in sorted({str(r.sku) for r in results}):
        conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"national_price_sku:{sku}"},
        )
    first = results[0]
    horizon_days = max((len(r.steps) for r in results), default=1)
    total_rows = sum(len(r.steps) for r in results)
    kc = knowledge_cutoff or datetime.now(UTC)

    existing = conn.execute(text("""
        SELECT run_id, feature_fingerprint, evidence_fingerprint, model_id, algorithm_version, row_count
        FROM forecasting.forecast_run WHERE idempotency_key = :k
    """), {"k": idempotency_key}).mappings().first()

    if existing is not None:
        if (
            existing["feature_fingerprint"] != feature_fingerprint
            or existing["evidence_fingerprint"] != evidence_fingerprint
            or existing["model_id"] != first.model_id
            or existing["algorithm_version"] != first.model_version
            or int(existing["row_count"]) != total_rows
        ):
            raise ForecastConflictError(
                f"idempotency_key {idempotency_key!r} already exists with conflicting forecast evidence"
            )
        # Verify row-level semantic equality (identical row count with different values MUST conflict!)
        existing_rows = conn.execute(text("""
            SELECT sku, store_id, horizon_step, target_date, point_forecast,
                   p10, p25, p50, p75, p90, p95
            FROM forecasting.daily_forecast
            WHERE run_id = :rid
            ORDER BY sku, store_id, horizon_step
        """), {"rid": existing["run_id"]}).mappings().all()
        incoming_rows = sorted(
            [
                (
                    r.sku, r.store_id, st.horizon_step, st.target_date,
                    st.point_forecast,
                    st.quantiles.p10 if st.quantiles else None,
                    st.quantiles.p25 if st.quantiles else None,
                    st.quantiles.p50 if st.quantiles else None,
                    st.quantiles.p75 if st.quantiles else None,
                    st.quantiles.p90 if st.quantiles else None,
                    st.quantiles.p95 if st.quantiles else None,
                )
                for r in results
                for st in r.steps
            ],
            key=lambda x: (x[0], x[1], x[2]),
        )
        stored_rows = [
            (
                er["sku"], er["store_id"], int(er["horizon_step"]), er["target_date"],
                er["point_forecast"],
                er["p10"], er["p25"], er["p50"], er["p75"], er["p90"], er["p95"],
            )
            for er in existing_rows
        ]
        if stored_rows != incoming_rows:
            raise ForecastConflictError(
                f"idempotency_key {idempotency_key!r} already exists with conflicting daily_forecast values"
            )
        return "EXACT_REPLAY", UUID(str(existing["run_id"]))

    conn.execute(text("""
        INSERT INTO forecasting.forecast_run (
            run_id, world_version, scenario_id, origin_date, knowledge_cutoff,
            model_id, algorithm_version, target_type, horizon_days,
            feature_fingerprint, evidence_fingerprint, policy_version,
            calculation_version, status, idempotency_key, row_count
        ) VALUES (
            :run_id, :wv, :sc, :origin, :kc, :model_id, :alg_ver, :target_type,
            :hz, :feat_fp, :ev_fp, :pol_ver, :calc_ver, :status, :ikey, :rc
        )
    """), {
        "run_id": run_id, "wv": first.world_version, "sc": first.scenario_id,
        "origin": first.origin_date, "kc": kc, "model_id": first.model_id,
        "alg_ver": first.model_version, "target_type": first.target_type.value,
        "hz": horizon_days, "feat_fp": feature_fingerprint, "ev_fp": evidence_fingerprint,
        "pol_ver": policy_version, "calc_ver": calculation_version,
        "status": first.status.value, "ikey": idempotency_key, "rc": total_rows,
    })

    for res in results:
        for st in res.steps:
            q = st.quantiles
            conn.execute(text("""
                INSERT INTO forecasting.daily_forecast (
                    forecast_id, run_id, world_version, scenario_id, sku, store_id,
                    origin_date, horizon_step, target_date, point_forecast,
                    p10, p25, p50, p75, p90, p95, calibration_scope, calibration_samples,
                    model_id, algorithm_version, status, estimation_flag, reason_codes
                ) VALUES (
                    :fid, :run_id, :wv, :sc, :sku, :store_id, :origin, :step, :td, :pf,
                    :p10, :p25, :p50, :p75, :p90, :p95, :cscope, :csamp,
                    :model_id, :alg_ver, :status, 'ESTIMATE', :codes
                )
            """), {
                "fid": uuid4(), "run_id": run_id, "wv": res.world_version,
                "sc": res.scenario_id, "sku": res.sku, "store_id": res.store_id,
                "origin": res.origin_date, "step": st.horizon_step, "td": st.target_date,
                "pf": st.point_forecast,
                "p10": q.p10 if q else None, "p25": q.p25 if q else None,
                "p50": q.p50 if q else None, "p75": q.p75 if q else None,
                "p90": q.p90 if q else None, "p95": q.p95 if q else None,
                "cscope": q.calibration_scope.value if q else None,
                "csamp": q.calibration_samples if q else None,
                "model_id": res.model_id, "alg_ver": res.model_version,
                "status": st.status.value, "codes": list(st.reason_codes),
            })

    if publish_outbox:
        env = EventEnvelope(
            event_id=uuid4(),
            event_type="forecast.generated.v1",
            producer="forecasting-engine",
            aggregate_type="forecast_run",
            aggregate_id=str(run_id),
            aggregate_version=1,
            occurred_at=kc,
            available_at=kc,
            correlation_id=run_id,
            idempotency_key=f"forecast.generated:{idempotency_key}",
            world_version=first.world_version,
            scenario_id=first.scenario_id,
            scope_key=f"{first.world_version}:{first.scenario_id}:{first.origin_date.isoformat()}",
            evidence_fingerprint=evidence_fingerprint,
            payload=ForecastGeneratedPayload(
                run_id=run_id,
                model_id=first.model_id,
                algorithm_version=first.model_version,
                origin_date=first.origin_date.isoformat(),
                horizon_days=horizon_days,
                row_count=total_rows,
                feature_fingerprint=feature_fingerprint,
                evidence_fingerprint=evidence_fingerprint,
            ),
        )
        publish_event(conn, env)

    return "CREATED", run_id


def persist_inventory_risk(
    conn: Connection,
    assessment: InventoryRiskAssessment,
    *,
    risk_id: UUID | None = None,
    publish_outbox: bool = True,
) -> tuple[str, UUID]:
    rid = risk_id or assessment.risk_id or uuid4()
    existing = conn.execute(text("""
        SELECT risk_id FROM forecasting.inventory_risk_assessment
        WHERE world_version = :wv AND scenario_id = :sc AND sku = :sku
          AND location_id = :loc AND origin_date = :origin
          AND review_horizon_days = :h AND evidence_fingerprint = :efp
    """), {
        "wv": assessment.world_version, "sc": assessment.scenario_id,
        "sku": assessment.sku, "loc": assessment.location_id,
        "origin": assessment.origin_date, "h": assessment.review_horizon_days,
        "efp": assessment.evidence_fingerprint,
    }).scalar()
    if existing is not None:
        return "EXACT_REPLAY", UUID(str(existing))

    conn.execute(text("""
        INSERT INTO forecasting.inventory_risk_assessment (
            risk_id, world_version, scenario_id, sku, location_id, origin_date,
            review_horizon_days, lead_time_days, opening_physical_stock,
            opening_active_reservations, opening_raw_atp, inbound_included_qty,
            inbound_excluded_delayed_qty, stockout_prob_before_replenishment,
            stockout_prob_in_horizon, shortage_prob_horizon_end, expected_lost_units,
            expected_shortage_days, earliest_stockout_date, expected_fill_rate,
            expected_ending_inventory, overstock_prob, expected_excess_units,
            days_of_supply, projected_carrying_cost, risk_classification,
            overstock_classification, status, estimation_flag, policy_version,
            calculation_version, evidence_fingerprint, reason_codes
        ) VALUES (
            :risk_id, :wv, :sc, :sku, :loc, :origin, :h, :lt, :phys, :res, :raw,
            :inb_inc, :inb_exc, :p_bef, :p_inh, :p_end, :lost, :so_days, :earliest,
            :fill, :end_inv, :p_over, :excess, :dos, :carry, :r_cls, :o_cls,
            :status, 'ESTIMATE', :pol_ver, :calc_ver, :efp, :codes
        )
    """), {
        "risk_id": rid, "wv": assessment.world_version, "sc": assessment.scenario_id,
        "sku": assessment.sku, "loc": assessment.location_id, "origin": assessment.origin_date,
        "h": assessment.review_horizon_days, "lt": assessment.lead_time_days,
        "phys": assessment.opening_physical_stock, "res": assessment.opening_active_reservations,
        "raw": assessment.opening_raw_atp, "inb_inc": assessment.inbound_included_qty,
        "inb_exc": assessment.inbound_excluded_delayed_qty,
        "p_bef": assessment.stockout_prob_before_replenishment,
        "p_inh": assessment.stockout_prob_in_horizon, "p_end": assessment.shortage_prob_horizon_end,
        "lost": assessment.expected_lost_units, "so_days": assessment.expected_shortage_days,
        "earliest": assessment.earliest_stockout_date, "fill": assessment.expected_fill_rate,
        "end_inv": assessment.expected_ending_inventory, "p_over": assessment.overstock_prob,
        "excess": assessment.expected_excess_units, "dos": assessment.days_of_supply,
        "carry": assessment.projected_carrying_cost, "r_cls": assessment.risk_classification.value,
        "o_cls": assessment.overstock_classification.value, "status": assessment.status.value,
        "pol_ver": assessment.policy_version, "calc_ver": assessment.calculation_version,
        "efp": assessment.evidence_fingerprint, "codes": list(assessment.reason_codes),
    })

    if publish_outbox:
        now_utc = datetime.now(UTC)
        publish_event(conn, EventEnvelope(
            event_id=uuid4(),
            event_type="inventory.risk_assessed.v1",
            producer="inventory-risk-engine",
            aggregate_type="inventory_risk",
            aggregate_id=str(rid),
            aggregate_version=1,
            occurred_at=now_utc,
            available_at=now_utc,
            correlation_id=rid,
            idempotency_key=f"inv.risk:{assessment.evidence_fingerprint}",
            world_version=assessment.world_version,
            scenario_id=assessment.scenario_id,
            scope_key=f"{assessment.sku}:{assessment.location_id}",
            evidence_fingerprint=assessment.evidence_fingerprint,
            payload=InventoryRiskAssessedPayload(
                risk_id=rid, sku=assessment.sku, location_id=assessment.location_id,
                origin_date=assessment.origin_date.isoformat(),
                risk_classification=assessment.risk_classification.value,
                overstock_classification=assessment.overstock_classification.value,
                stockout_prob_in_horizon=assessment.stockout_prob_in_horizon,
                calculation_version=assessment.calculation_version,
                evidence_fingerprint=assessment.evidence_fingerprint,
            ),
        ))
    return "CREATED", rid


def persist_replenishment_estimate(
    conn: Connection,
    est: ReplenishmentEstimate,
    *,
    estimate_id: UUID | None = None,
    publish_outbox: bool = True,
) -> tuple[str, UUID]:
    eid = estimate_id or est.estimate_id or uuid4()
    existing = conn.execute(text("""
        SELECT estimate_id FROM forecasting.replenishment_estimate
        WHERE world_version = :wv AND scenario_id = :sc AND sku = :sku
          AND location_id = :loc AND origin_date = :origin
          AND lead_time_days = :lt AND evidence_fingerprint = :efp
    """), {
        "wv": est.world_version, "sc": est.scenario_id, "sku": est.sku,
        "loc": est.location_id, "origin": est.origin_date,
        "lt": est.lead_time_days, "efp": est.evidence_fingerprint,
    }).scalar()
    if existing is not None:
        return "EXACT_REPLAY", UUID(str(existing))

    conn.execute(text("""
        INSERT INTO forecasting.replenishment_estimate (
            estimate_id, world_version, scenario_id, sku, location_id, origin_date,
            lead_time_days, review_period_days, target_cycle_service_level,
            expected_lead_time_demand, safety_stock_units, safety_stock_method,
            reorder_point_units, order_up_to_level, inventory_position,
            preliminary_required_qty, recommended_order_qty, remaining_shortage_qty,
            case_pack_qty, moq_qty, max_order_qty, feasible,
            acquisition_cost, carrying_cost_estimate, shortage_cost_estimate,
            lost_margin_exposure, net_commercial_impact, financial_status,
            status, estimation_flag, policy_version, calculation_version,
            evidence_fingerprint, reason_codes
        ) VALUES (
            :eid, :wv, :sc, :sku, :loc, :origin, :lt, :rp, :csl, :eltd, :ss, :ssm,
            :rop, :s_lvl, :ip, :preq, :rqty, :short, :cp, :moq, :maxq, :feas,
            :acq, :carry, :scost, :lme, :net, :fstat, :status, 'ESTIMATE',
            :pol_ver, :calc_ver, :efp, :codes
        )
    """), {
        "eid": eid, "wv": est.world_version, "sc": est.scenario_id, "sku": est.sku,
        "loc": est.location_id, "origin": est.origin_date, "lt": est.lead_time_days,
        "rp": est.review_period_days, "csl": est.target_cycle_service_level,
        "eltd": est.expected_lead_time_demand, "ss": est.safety_stock_units,
        "ssm": est.safety_stock_method, "rop": est.reorder_point_units,
        "s_lvl": est.order_up_to_level, "ip": est.inventory_position,
        "preq": est.preliminary_required_qty, "rqty": est.recommended_order_qty,
        "short": est.remaining_shortage_qty, "cp": est.case_pack_qty,
        "moq": est.moq_qty, "maxq": est.max_order_qty, "feas": est.feasible,
        "acq": est.acquisition_cost, "carry": est.carrying_cost_estimate,
        "scost": est.shortage_cost_estimate, "lme": est.lost_margin_exposure,
        "net": est.net_commercial_impact, "fstat": est.financial_status.value,
        "status": est.status.value, "pol_ver": est.policy_version,
        "calc_ver": est.calculation_version, "efp": est.evidence_fingerprint,
        "codes": list(est.reason_codes),
    })

    if publish_outbox:
        now_utc = datetime.now(UTC)
        publish_event(conn, EventEnvelope(
            event_id=uuid4(),
            event_type="inventory.replenishment_estimated.v1",
            producer="replenishment-engine",
            aggregate_type="replenishment_estimate",
            aggregate_id=str(eid),
            aggregate_version=1,
            occurred_at=now_utc,
            available_at=now_utc,
            correlation_id=eid,
            idempotency_key=f"inv.repl:{est.evidence_fingerprint}",
            world_version=est.world_version,
            scenario_id=est.scenario_id,
            scope_key=f"{est.sku}:{est.location_id}",
            evidence_fingerprint=est.evidence_fingerprint,
            payload=InventoryReplenishmentEstimatedPayload(
                estimate_id=eid, sku=est.sku, location_id=est.location_id,
                origin_date=est.origin_date.isoformat(),
                recommended_order_qty=est.recommended_order_qty,
                financial_status=est.financial_status.value,
                calculation_version=est.calculation_version,
                evidence_fingerprint=est.evidence_fingerprint,
            ),
        ))
    return "CREATED", eid


# ---------------------------------------------------------------------------
# Read-only query helpers for FastAPI (bounded pagination, deterministic order)
# ---------------------------------------------------------------------------
def list_forecast_runs(
    engine: Engine, *, world_version: str | None = None, limit: int = 50, offset: int = 0
) -> list[dict[str, Any]]:
    where = "WHERE world_version = :wv" if world_version else ""
    params: dict[str, Any] = {"lim": limit, "off": offset}
    if world_version:
        params["wv"] = world_version
    # Static filter toggle only; all values bound via params.
    with engine.connect() as conn:
        rows = conn.execute(text(f"""
            SELECT * FROM forecasting.forecast_run {where}
            ORDER BY origin_date DESC, created_at DESC, run_id
            LIMIT :lim OFFSET :off
        """), params).mappings().all()  # nosec B608
    return [dict(r) for r in rows]


def get_forecast_run(engine: Engine, run_id: UUID) -> dict[str, Any] | None:
    with engine.connect() as conn:
        row = conn.execute(text("SELECT * FROM forecasting.forecast_run WHERE run_id = :id"), {"id": run_id}).mappings().first()
    return dict(row) if row else None


def list_forecasts(
    engine: Engine,
    *,
    sku: str | None = None,
    store_id: str | None = None,
    world_version: str | None = None,
    origin_date: date | None = None,
    allowed_categories: frozenset[str] | set[str] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    from infra.scoping import append_sql_sku_category_clause

    clauses: list[str] = []
    params: dict[str, Any] = {"lim": limit, "off": offset}
    if not append_sql_sku_category_clause(
        allowed_categories, clauses, params, sku_expr="forecasting.daily_forecast.sku"
    ):
        return []
    if sku:
        clauses.append("sku = :sku"); params["sku"] = sku
    if store_id:
        clauses.append("store_id = :st"); params["st"] = store_id
    if world_version:
        clauses.append("world_version = :wv"); params["wv"] = world_version
    if origin_date:
        clauses.append("origin_date = :od"); params["od"] = origin_date
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    # Predicates assembled strictly from validated internal clauses; all values bound via params.
    with engine.connect() as conn:
        rows = conn.execute(text(f"""
            SELECT * FROM forecasting.daily_forecast {where}
            ORDER BY origin_date DESC, sku, store_id, horizon_step, forecast_id
            LIMIT :lim OFFSET :off
        """), params).mappings().all()  # nosec B608
    return [dict(r) for r in rows]


def list_models(engine: Engine, *, limit: int = 50) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT * FROM forecasting.model_version
            ORDER BY created_at DESC, model_id
            LIMIT :lim
        """), {"lim": limit}).mappings().all()
    return [dict(r) for r in rows]


def list_inventory_risks(
    engine: Engine,
    *,
    sku: str | None = None,
    location_id: str | None = None,
    risk_classification: str | None = None,
    allowed_categories: frozenset[str] | set[str] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    from infra.scoping import append_sql_sku_category_clause

    clauses: list[str] = []
    params: dict[str, Any] = {"lim": limit, "off": offset}
    if not append_sql_sku_category_clause(
        allowed_categories, clauses, params, sku_expr="forecasting.inventory_risk_assessment.sku"
    ):
        return []
    if sku:
        clauses.append("sku = :sku"); params["sku"] = sku
    if location_id:
        clauses.append("location_id = :loc"); params["loc"] = location_id
    if risk_classification:
        clauses.append("risk_classification = :rc"); params["rc"] = risk_classification
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    # Predicates assembled strictly from validated internal clauses; all values bound via params.
    with engine.connect() as conn:
        rows = conn.execute(text(f"""
            SELECT * FROM forecasting.inventory_risk_assessment {where}
            ORDER BY origin_date DESC, sku, location_id, risk_id
            LIMIT :lim OFFSET :off
        """), params).mappings().all()  # nosec B608
    return [dict(r) for r in rows]


def list_replenishment_estimates(
    engine: Engine,
    *,
    sku: str | None = None,
    location_id: str | None = None,
    allowed_categories: frozenset[str] | set[str] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    from infra.scoping import append_sql_sku_category_clause

    clauses: list[str] = []
    params: dict[str, Any] = {"lim": limit, "off": offset}
    if not append_sql_sku_category_clause(
        allowed_categories, clauses, params, sku_expr="forecasting.replenishment_estimate.sku"
    ):
        return []
    if sku:
        clauses.append("sku = :sku"); params["sku"] = sku
    if location_id:
        clauses.append("location_id = :loc"); params["loc"] = location_id
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    # Predicates assembled strictly from validated internal clauses; all values bound via params.
    with engine.connect() as conn:
        rows = conn.execute(text(f"""
            SELECT * FROM forecasting.replenishment_estimate {where}
            ORDER BY origin_date DESC, sku, location_id, estimate_id
            LIMIT :lim OFFSET :off
        """), params).mappings().all()  # nosec B608
    return [dict(r) for r in rows]


def get_forecast(engine: Engine, forecast_id: UUID) -> dict[str, Any] | None:
    with engine.connect() as conn:
        row = conn.execute(text("SELECT * FROM forecasting.daily_forecast WHERE forecast_id = :id"), {"id": forecast_id}).mappings().first()
    return dict(row) if row else None


def get_inventory_risk(engine: Engine, risk_id: UUID) -> dict[str, Any] | None:
    with engine.connect() as conn:
        row = conn.execute(text("SELECT * FROM forecasting.inventory_risk_assessment WHERE risk_id = :id"), {"id": risk_id}).mappings().first()
    return dict(row) if row else None


def get_replenishment_estimate(engine: Engine, estimate_id: UUID) -> dict[str, Any] | None:
    with engine.connect() as conn:
        row = conn.execute(text("SELECT * FROM forecasting.replenishment_estimate WHERE estimate_id = :id"), {"id": estimate_id}).mappings().first()
    return dict(row) if row else None
