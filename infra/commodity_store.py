"""PostgreSQL persistence for Phase 3 commodity master, FX, quotes, exposures & forecasts."""
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text

from contracts.commodity import (
    CommodityForecastResult,
    CommodityInstrument,
    CostDecomposition,
    FxQuote,
    MarketQuote,
    NormalizedQuote,
    ProductExposure,
)
from contracts.events import CommodityCostEstimatedPayload, CommodityQuoteEventPayload, EventEnvelope
from infra.events.store import publish_event


class CommodityConflictError(ValueError):
    pass


def upsert_instrument(conn: Connection, inst: CommodityInstrument) -> None:
    conn.execute(text("""
        INSERT INTO commodity.instrument (
            commodity_id, name, category, grade, market, canonical_unit,
            quote_currency, source_id, source_quality, density_kg_per_l, valid_from, valid_to
        ) VALUES (
            :cid, :name, :cat, :grade, :mkt, :unit, :curr, :src, :sq, :dens, :vf, :vt
        )
        ON CONFLICT (commodity_id) DO NOTHING
    """), {
        "cid": inst.commodity_id, "name": inst.name, "cat": inst.category,
        "grade": inst.grade, "mkt": inst.market, "unit": inst.canonical_unit,
        "curr": inst.quote_currency, "src": inst.source_id, "sq": inst.source_quality,
        "dens": inst.density_kg_per_l, "vf": inst.valid_from, "vt": inst.valid_to,
    })


def persist_fx_quote(conn: Connection, fx: FxQuote) -> None:
    conn.execute(text("""
        INSERT INTO commodity.fx_quote (
            fx_quote_id, base_currency, quote_currency, rate, effective_date,
            available_at, source_id, evidence_origin
        ) VALUES (
            :id, :base, :quote, :rate, :ed, :avail, :src, :orig
        )
        ON CONFLICT (base_currency, quote_currency, effective_date, source_id, available_at) DO NOTHING
    """), {
        "id": fx.fx_quote_id, "base": fx.base_currency, "quote": fx.quote_currency,
        "rate": fx.rate, "ed": fx.effective_date, "avail": fx.available_at,
        "src": fx.source_id, "orig": fx.evidence_origin.value,
    })


def persist_market_quote(
    conn: Connection,
    quote: MarketQuote,
    normalized: NormalizedQuote | None = None,
    *,
    world_version: str | None = None,
    scenario_id: str = "baseline",
    publish_outbox: bool = True,
) -> tuple[str, UUID]:
    """Append-only market quote persistence with exact replay & conflict detection."""
    existing = conn.execute(text("""
        SELECT quote_id, content_fingerprint FROM commodity.market_quote
        WHERE source_id = :src AND source_obs_id = :obs AND source_revision = :rev
    """), {"src": quote.source_id, "obs": quote.source_obs_id, "rev": quote.source_revision}).mappings().first()
    if existing is not None:
        if existing["content_fingerprint"] != quote.content_fingerprint:
            raise CommodityConflictError(
                f"conflicting quote replay for ({quote.source_id}, {quote.source_obs_id}, rev={quote.source_revision})"
            )
        return "EXACT_REPLAY", UUID(str(existing["quote_id"]))

    conn.execute(text("""
        INSERT INTO commodity.market_quote (
            quote_id, source_obs_id, commodity_id, market, grade, quote_type,
            price, currency, unit, normalized_price_gbp, canonical_unit,
            fx_quote_id, fx_rate_applied, conversion_method,
            effective_at, published_at, ingested_at, source_revision,
            source_id, evidence_origin, status, quarantine_reasons, content_fingerprint
        ) VALUES (
            :qid, :obs, :cid, :mkt, :grade, :qtype,
            :price, :curr, :unit, :norm_p, :canon_u,
            :fx_id, :fx_rate, :cmeth,
            :eff, :pub, :ing, :rev,
            :src, :orig, :st, :qreasons, :fp
        )
    """), {
        "qid": quote.quote_id, "obs": quote.source_obs_id, "cid": quote.commodity_id,
        "mkt": quote.market, "grade": quote.grade, "qtype": quote.quote_type,
        "price": quote.price, "curr": quote.currency, "unit": quote.unit,
        "norm_p": normalized.normalized_price_gbp if normalized else None,
        "canon_u": normalized.canonical_unit if normalized else None,
        "fx_id": normalized.fx_quote_id if normalized else None,
        "fx_rate": normalized.fx_rate_applied if normalized else None,
        "cmeth": normalized.conversion_method if normalized else None,
        "eff": quote.effective_at, "pub": quote.published_at, "ing": quote.ingested_at,
        "rev": quote.source_revision, "src": quote.source_id, "orig": quote.evidence_origin.value,
        "st": quote.status.value, "qreasons": list(quote.quarantine_reasons),
        "fp": quote.content_fingerprint,
    })

    if publish_outbox:
        etype = "commodity.quote.corrected.v1" if quote.source_revision > 1 else "commodity.quote.observed.v1"
        publish_event(conn, EventEnvelope(
            event_id=uuid4(),
            event_type=etype,
            producer="commodity_market_ingest",
            aggregate_type="commodity_quote",
            aggregate_id=f"{quote.source_id}:{quote.source_obs_id}",
            aggregate_version=quote.source_revision,
            occurred_at=quote.effective_at,
            available_at=max(quote.published_at, quote.ingested_at),
            correlation_id=quote.quote_id,
            idempotency_key=f"comm.quote:{quote.source_id}:{quote.source_obs_id}:{quote.source_revision}",
            world_version=world_version,
            scenario_id=scenario_id,
            scope_key=f"{quote.commodity_id}:{quote.market}",
            evidence_fingerprint=quote.content_fingerprint,
            payload=CommodityQuoteEventPayload(
                quote_id=quote.quote_id,
                commodity_id=quote.commodity_id,
                source_obs_id=quote.source_obs_id,
                source_revision=quote.source_revision,
                normalized_price_gbp=normalized.normalized_price_gbp if normalized else None,
                status=quote.status.value,
                content_fingerprint=quote.content_fingerprint,
            ),
        ))
    return "CREATED", quote.quote_id


def upsert_supplier_contract(
    conn: Connection,
    *,
    contract_ref: str,
    commodity_id: str,
    supplier_name: str,
    hedged_fraction: Decimal = Decimal("0"),
    fixed_price_fraction: Decimal = Decimal("0"),
    pass_through_cap: Decimal = Decimal("1"),
    valid_from: date,
    valid_to: date | None = None,
) -> None:
    conn.execute(text("""
        INSERT INTO commodity.supplier_contract (
            contract_ref, commodity_id, supplier_name, hedged_fraction,
            fixed_price_fraction, pass_through_cap, valid_from, valid_to
        ) VALUES (:ref, :cid, :sup, :hf, :ff, :cap, :vf, :vt)
        ON CONFLICT (contract_ref) DO NOTHING
    """), {
        "ref": contract_ref, "cid": commodity_id, "sup": supplier_name,
        "hf": hedged_fraction, "ff": fixed_price_fraction, "cap": pass_through_cap,
        "vf": valid_from, "vt": valid_to,
    })


def upsert_product_exposure(conn: Connection, exp: ProductExposure) -> None:
    conn.execute(text("""
        INSERT INTO commodity.product_exposure (
            exposure_id, sku, commodity_id, exposure_basis, material_qty_per_unit,
            measurement_unit, yield_factor, processing_loss_pct, exposure_fraction,
            supplier_pass_through, procurement_lag_days, hedged_fraction,
            fixed_price_fraction, contract_ref, valid_from, valid_to,
            evidence_origin, assumption_status
        ) VALUES (
            :eid, :sku, :cid, :basis, :qty, :unit, :yf, :ploss, :efrac,
            :pt, :lag, :hf, :ff, :cref, :vf, :vt, :orig, :astat
        )
        ON CONFLICT (exposure_id) DO NOTHING
    """), {
        "eid": exp.exposure_id, "sku": exp.sku, "cid": exp.commodity_id,
        "basis": exp.exposure_basis, "qty": exp.material_qty_per_unit,
        "unit": exp.measurement_unit, "yf": exp.yield_factor,
        "ploss": exp.processing_loss_pct, "efrac": exp.exposure_fraction,
        "pt": exp.supplier_pass_through, "lag": exp.procurement_lag_days,
        "hf": exp.hedged_fraction, "ff": exp.fixed_price_fraction,
        "cref": exp.contract_ref, "vf": exp.valid_from, "vt": exp.valid_to,
        "orig": exp.evidence_origin.value, "astat": exp.assumption_status,
    })


def persist_forecast_run(conn: Connection, fc: CommodityForecastResult) -> UUID:
    from datetime import timedelta
    run_id = uuid4()
    conn.execute(text("""
        INSERT INTO commodity.forecast_run (
            run_id, commodity_id, model_id, algorithm_version, origin_date,
            horizon_days, sample_size, mae_backtest, wape_backtest,
            baseline_wape_backtest, fallback_used, warnings
        ) VALUES (
            :rid, :cid, :mid, :aver, :od, :hz, :n, :mae, :wape, :bwape, :fb, :warn
        )
    """), {
        "rid": run_id, "cid": fc.commodity_id, "mid": fc.model_id,
        "aver": fc.algorithm_version, "od": fc.origin_date, "hz": fc.horizon_days,
        "n": fc.sample_size, "mae": fc.mae_backtest, "wape": fc.wape_backtest,
        "bwape": fc.baseline_wape_backtest, "fb": fc.fallback_used, "warn": list(fc.warnings),
    })
    for idx, pf in enumerate(fc.point_forecasts, start=1):
        lb = fc.lower_bounds[idx - 1] if idx - 1 < len(fc.lower_bounds) else None
        ub = fc.upper_bounds[idx - 1] if idx - 1 < len(fc.upper_bounds) else None
        conn.execute(text("""
            INSERT INTO commodity.forecast_point (
                run_id, step_day, target_date, point_forecast, lower_bound, upper_bound
            ) VALUES (:rid, :step, :td, :pf, :lb, :ub)
        """), {
            "rid": run_id, "step": idx, "td": fc.origin_date + timedelta(days=idx),
            "pf": pf, "lb": lb, "ub": ub,
        })
    return run_id


def persist_cost_estimate(
    conn: Connection,
    cost: CostDecomposition,
    *,
    world_version: str,
    scenario_id: str = "baseline",
    as_of_date: date,
    evidence_fingerprint: str,
    correlation_id: UUID | None = None,
    publish_outbox: bool = True,
) -> UUID:
    from infra.inventory_store import lock_skus
    lock_skus(conn, [cost.sku])
    est_id = uuid4()
    conn.execute(text("""
        INSERT INTO commodity.cost_estimate (
            estimate_id, sku, commodity_id, world_version, scenario_id, as_of_date,
            previous_unit_cost, projected_unit_cost, raw_material_saving_per_unit,
            effective_saving_per_unit, cost_change_pct, earliest_applicable_date,
            supplier_pass_through, cost_status, reason_codes, evidence_fingerprint
        ) VALUES (
            :id, :sku, :cid, :wv, :sc, :od, :prev, :proj, :raw_s, :eff_s, :pct,
            :earl, :pt, :st, :codes, :fp
        )
    """), {
        "id": est_id, "sku": cost.sku, "cid": cost.commodity_id, "wv": world_version,
        "sc": scenario_id, "od": as_of_date, "prev": cost.previous_unit_cost,
        "proj": cost.projected_unit_cost, "raw_s": cost.raw_material_saving_per_unit,
        "eff_s": cost.effective_saving_per_unit, "pct": cost.cost_change_pct,
        "earl": cost.earliest_applicable_date, "pt": cost.supplier_pass_through,
        "st": cost.cost_status, "codes": list(cost.reason_codes), "fp": evidence_fingerprint,
    })
    if publish_outbox:
        now = datetime.now(UTC)
        publish_event(conn, EventEnvelope(
            event_id=uuid4(),
            event_type="commodity.cost_estimated.v1",
            producer="commodity_intelligence_agent",
            aggregate_type="commodity_cost_estimate",
            aggregate_id=str(est_id),
            aggregate_version=1,
            occurred_at=datetime(as_of_date.year, as_of_date.month, as_of_date.day, tzinfo=UTC),
            available_at=now,
            correlation_id=correlation_id or est_id,
            idempotency_key=f"comm.cost:{world_version}:{scenario_id}:{cost.sku}:{cost.commodity_id}:{as_of_date.isoformat()}:{evidence_fingerprint[:16]}",
            world_version=world_version,
            scenario_id=scenario_id,
            scope_key=f"{cost.sku}:{cost.commodity_id}",
            evidence_fingerprint=evidence_fingerprint,
            payload=CommodityCostEstimatedPayload(
                estimate_id=est_id,
                commodity_id=cost.commodity_id,
                sku=cost.sku,
                previous_unit_cost=cost.previous_unit_cost,
                projected_unit_cost=cost.projected_unit_cost,
                effective_saving_per_unit=cost.effective_saving_per_unit,
                cost_status=cost.cost_status,
                evidence_fingerprint=evidence_fingerprint,
            ),
        ))
    return est_id


# ---------------------------------------------------------------------------
# Read-only queries for FastAPI
# ---------------------------------------------------------------------------
def list_instruments(
    engine: Engine,
    *,
    allowed_categories: frozenset[str] | set[str] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    from infra.scoping import append_sql_commodity_category_clause

    clauses: list[str] = []
    params: dict[str, Any] = {"lim": limit, "off": offset}
    if not append_sql_commodity_category_clause(
        allowed_categories, clauses, params, commodity_expr="commodity.instrument.commodity_id"
    ):
        return []
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    # Predicates assembled strictly from validated internal clauses; all values bound via params.
    with engine.connect() as conn:
        rows = conn.execute(text(f"""
            SELECT * FROM commodity.instrument {where}
            ORDER BY commodity_id
            LIMIT :lim OFFSET :off
        """), params).mappings().all()  # nosec B608
    return [dict(r) for r in rows]


def list_quotes(
    engine: Engine,
    *,
    commodity_id: str | None = None,
    status: str | None = None,
    allowed_categories: frozenset[str] | set[str] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    from infra.scoping import append_sql_commodity_category_clause

    clauses: list[str] = []
    params: dict[str, Any] = {"lim": limit, "off": offset}
    if not append_sql_commodity_category_clause(
        allowed_categories, clauses, params, commodity_expr="commodity.market_quote.commodity_id"
    ):
        return []
    if commodity_id:
        clauses.append("commodity_id = :cid"); params["cid"] = commodity_id
    if status:
        clauses.append("status = :st"); params["st"] = status
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    # Predicates assembled strictly from validated internal clauses; all values bound via params.
    with engine.connect() as conn:
        rows = conn.execute(text(f"""
            SELECT * FROM commodity.market_quote {where}
            ORDER BY effective_at DESC, source_revision DESC, quote_id
            LIMIT :lim OFFSET :off
        """), params).mappings().all()  # nosec B608
    return [dict(r) for r in rows]


def list_exposures(
    engine: Engine,
    *,
    sku: str | None = None,
    commodity_id: str | None = None,
    allowed_categories: frozenset[str] | set[str] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    from infra.scoping import append_sql_sku_category_clause

    clauses: list[str] = []
    params: dict[str, Any] = {"lim": limit, "off": offset}
    if not append_sql_sku_category_clause(
        allowed_categories, clauses, params, sku_expr="commodity.product_exposure.sku"
    ):
        return []
    if sku:
        clauses.append("sku = :sku"); params["sku"] = sku
    if commodity_id:
        clauses.append("commodity_id = :cid"); params["cid"] = commodity_id
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    # Predicates assembled strictly from validated internal clauses; all values bound via params.
    with engine.connect() as conn:
        rows = conn.execute(text(f"""
            SELECT * FROM commodity.product_exposure {where}
            ORDER BY sku, commodity_id, exposure_id
            LIMIT :lim OFFSET :off
        """), params).mappings().all()  # nosec B608
    return [dict(r) for r in rows]


def list_forecasts(
    engine: Engine, *, commodity_id: str | None = None, limit: int = 50, offset: int = 0
) -> list[dict[str, Any]]:
    where = "WHERE commodity_id = :cid" if commodity_id else ""
    params: dict[str, Any] = {"lim": limit, "off": offset}
    if commodity_id:
        params["cid"] = commodity_id
    # Static filter toggle only; all filter values bound via params.
    with engine.connect() as conn:
        rows = conn.execute(text(f"""
            SELECT * FROM commodity.forecast_run {where}
            ORDER BY origin_date DESC, created_at DESC, run_id
            LIMIT :lim OFFSET :off
        """), params).mappings().all()  # nosec B608
    return [dict(r) for r in rows]


def list_cost_estimates(
    engine: Engine,
    *,
    sku: str | None = None,
    commodity_id: str | None = None,
    allowed_categories: frozenset[str] | set[str] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    from infra.scoping import append_sql_sku_category_clause

    clauses: list[str] = []
    params: dict[str, Any] = {"lim": limit, "off": offset}
    if not append_sql_sku_category_clause(
        allowed_categories, clauses, params, sku_expr="commodity.cost_estimate.sku"
    ):
        return []
    if sku:
        clauses.append("sku = :sku"); params["sku"] = sku
    if commodity_id:
        clauses.append("commodity_id = :cid"); params["cid"] = commodity_id
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    # Predicates assembled strictly from validated internal clauses; all values bound via params.
    with engine.connect() as conn:
        rows = conn.execute(text(f"""
            SELECT * FROM commodity.cost_estimate {where}
            ORDER BY as_of_date DESC, created_at DESC, estimate_id
            LIMIT :lim OFFSET :off
        """), params).mappings().all()  # nosec B608
    return [dict(r) for r in rows]
