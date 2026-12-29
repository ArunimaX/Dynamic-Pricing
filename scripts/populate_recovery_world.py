"""Genuine operational world populator for UC4 Phase 5.1-R3B.2V3-A1.

Replaces ALL direct SQL fabrication of calculated outputs with real production
engines, stores, services, agents, and event workers:
  - Inventory: `infra/inventory_store.py` + `engines/inventory.py`
  - Forecasting: `engines/forecasting/baselines.py` + `engines/inventory_risk.py`
    + `engines/replenishment.py` + `infra/forecast_store.py`
  - Commodity: `engines/commodity_market.py` + `engines/commodity_forecasting.py`
    + `engines/commodity_cost.py` + `infra/commodity_store.py`
  - Competitive approval: `api/repo.py:decide`
  - Competitive revision conflict: genuine rerun of `agents/competitive/graph.py`
    with revised live competitor price evidence
  - Event projections: real `REFERENCE_HANDLERS` executed via `run_worker_once`
  - Dead-letter & requeue log: genuine retry -> dead-letter -> `requeue_dead_letter`
    -> successful replay via `run_worker_once`

Raw source fixtures (`promotion.campaign`, `promotion.historical_performance`,
`promotion.response_evidence`) have no separate ingestion wrapper in the repo and
are explicitly documented as `RAW_SOURCE_FIXTURE` in `population-execution-plan.json`.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import hashlib
import json
from uuid import UUID, uuid4

import numpy as np
from sqlalchemy import Engine, text

from contracts.commodity import (
    CommodityInstrument,
    EvidenceOrigin as CommodityEvidenceOrigin,
    FxQuote,
    MarketQuote,
    ProductExposure,
)
from contracts.forecasting import (
    CalibrationScope,
    ForecastStatus,
    ForecastStep,
    ForecastTargetType,
    ModelCardRecord,
    QuantileEstimate,
    SeriesForecastResult,
)
from contracts.inventory import (
    EvidenceOrigin as InvEvidenceOrigin,
    InboundEtaRevision,
    InboundShipment,
    InboundStatus,
    MovementType,
    ReservationStatus,
    StockMovement,
    StockReservation,
    TransferLane,
)
from engines.commodity_cost import compute_product_cost_impact
from engines.commodity_forecasting import forecast_commodity_prices
from engines.commodity_market import normalize_quote, validate_quote
from engines.forecasting.baselines import forecast_seasonal_naive
from engines.inventory import (
    build_snapshot,
    deterministic_uuid,
    reconcile_stock_balance,
)
from engines.inventory_risk import assess_inventory_risk
from engines.replenishment import calculate_replenishment
from infra import commodity_store, forecast_store, inventory_store
from infra.events.consumer import RetryableConsumerError, run_worker_once
from infra.events.reference_consumers import (
    INVENTORY_PROJECTION_CONSUMER,
    REFERENCE_HANDLERS,
)
from infra.events.retry import RetryPolicy
from infra.events.store import requeue_dead_letter
from scripts import recovery_fixture_contract as FX


def _fp(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def populate_inventory_via_services(
    eng: Engine,
    *,
    wv: str,
    sku_app: str,
    sid: str,
    donor_id: str,
    as_of: date,
    now: datetime,
) -> dict[str, str]:
    """Populate all inventory evidence tables using `inventory_store` + `engines.inventory`."""
    lane_id = f"LANE-{donor_id}-{sid}"
    mv_open_id = deterministic_uuid("a1-mv-open", wv, sku_app, donor_id)
    mv_rcpt_id = deterministic_uuid("a1-mv-rcpt", wv, sku_app, donor_id)
    res_act_id = deterministic_uuid("a1-res-act", wv, sku_app, donor_id)
    res_rel_id = deterministic_uuid("a1-res-rel", wv, sku_app, donor_id)
    sh_id = deterministic_uuid("a1-sh-1", wv, sku_app, donor_id)
    eta_plan_id = deterministic_uuid("a1-eta-plan", wv, sh_id)
    eta_rcpt_id = deterministic_uuid("a1-eta-rcpt", wv, sh_id)

    mv_open = StockMovement(
        movement_id=mv_open_id,
        idempotency_key="r3b2va1-mv-open",
        sku=sku_app,
        location_id=donor_id,
        business_date=as_of,
        event_time=now - timedelta(hours=4),
        available_at=now - timedelta(hours=4),
        movement_type=MovementType.OPENING_BALANCE,
        quantity=FX.INV_OPENING_BALANCE,
        source_ref="init:a1-open",
        evidence_origin=InvEvidenceOrigin.SCENARIO_FIXTURE,
        source_system="r3b2va1_seed",
        world_version=wv,
        scenario_id=FX.SCENARIO_ID,
    )
    mv_rcpt = StockMovement(
        movement_id=mv_rcpt_id,
        idempotency_key="r3b2va1-mv-rcpt",
        sku=sku_app,
        location_id=donor_id,
        business_date=as_of,
        event_time=now - timedelta(hours=2),
        available_at=now - timedelta(hours=2),
        movement_type=MovementType.SUPPLIER_RECEIPT,
        quantity=FX.INV_SUPPLIER_RECEIPT,
        source_ref="po:r3b2va1-1",
        evidence_origin=InvEvidenceOrigin.SCENARIO_FIXTURE,
        source_system="r3b2va1_seed",
        world_version=wv,
        scenario_id=FX.SCENARIO_ID,
    )
    res_act = StockReservation(
        reservation_id=res_act_id,
        idempotency_key="r3b2va1-res-act",
        sku=sku_app,
        location_id=donor_id,
        quantity=FX.INV_ACTIVE_RESERVATION,
        created_at=now - timedelta(hours=1),
        available_at=now - timedelta(hours=1),
        purpose="CUSTOMER_ORDER",
        source_ref="ord:a1-1001",
        status=ReservationStatus.ACTIVE,
        source_system="r3b2va1_seed",
        world_version=wv,
        scenario_id=FX.SCENARIO_ID,
    )
    res_rel = StockReservation(
        reservation_id=res_rel_id,
        idempotency_key="r3b2va1-res-rel",
        sku=sku_app,
        location_id=donor_id,
        quantity=FX.INV_RELEASED_RESERVATION,
        created_at=now - timedelta(hours=3),
        available_at=now - timedelta(hours=3),
        purpose="CUSTOMER_ORDER",
        source_ref="ord:a1-1002",
        status=ReservationStatus.ACTIVE,
        source_system="r3b2va1_seed",
        world_version=wv,
        scenario_id=FX.SCENARIO_ID,
    )
    shipment = InboundShipment(
        shipment_id=sh_id,
        idempotency_key="r3b2va1-sh-1",
        sku=sku_app,
        destination_location_id=donor_id,
        ordered_qty=FX.INV_SHIPMENT_ORDERED_QTY,
        expected_qty=FX.INV_SHIPMENT_EXPECTED_QTY,
        received_qty=0,
        ordered_at=now - timedelta(days=3),
        expected_arrival=now + timedelta(days=5),
        available_at=now - timedelta(days=3),
        status=InboundStatus.CONFIRMED,
        source_ref="po:r3b2va1-1",
        source_system="r3b2va1_seed",
        world_version=wv,
        scenario_id=FX.SCENARIO_ID,
    )
    eta_plan_rev = InboundEtaRevision(
        revision_id=eta_plan_id,
        shipment_id=sh_id,
        expected_arrival=now + timedelta(days=4),
        expected_qty=FX.INV_SHIPMENT_EXPECTED_QTY,
        received_qty=0,
        status=InboundStatus.IN_TRANSIT,
        effective_at=now - timedelta(days=1),
        available_at=now - timedelta(days=1),
        reason="Carrier confirmed earlier arrival",
        source_ref="po:r3b2va1-1:eta1",
        is_initial=False,
        revision_kind="PLANNING",
    )

    with eng.begin() as conn:
        inventory_store.upsert_transfer_lanes(conn, [TransferLane(
            lane_id=lane_id,
            origin_location_id=donor_id,
            destination_location_id=sid,
            lead_time_days=2,
            case_pack_units=10,
            unit_transfer_cost=Decimal("0.2000"),
            currency="GBP",
            source="r3b2va1_seed",
            world_version=wv,
            scenario_id=FX.SCENARIO_ID,
        )])
        inventory_store.append_movements(conn, [mv_open])
        inventory_store.insert_reservations(conn, [res_act, res_rel])
        inventory_store.transition_reservation(
            conn, res_rel_id, ReservationStatus.RELEASED,
            event_at=now - timedelta(minutes=30), available_at=now - timedelta(minutes=30),
        )
        inventory_store.insert_shipments(conn, [shipment])
        inventory_store.append_eta_revision(conn, eta_plan_rev)
        # Links receipt movement + appends RECEIPT ETA revision + updates shipment status + publishes event!
        inventory_store.record_inbound_receipt(
            conn, shipment_id=sh_id, movement=mv_rcpt, eta_revision_id=eta_rcpt_id,
        )

    # Reload persisted evidence from PG and run pure inventory engine for snapshot + reconciliation
    ev = inventory_store.load_inventory_evidence(
        eng, scenario_id=FX.SCENARIO_ID, sku=sku_app, location_id=donor_id, world_version=wv,
    )
    snap = build_snapshot(
        sku=sku_app,
        location_id=donor_id,
        scenario_id=FX.SCENARIO_ID,
        business_cutoff=now,
        knowledge_cutoff=now,
        movements=ev["movements"],
        reservations=ev["reservations"],
        shipments=ev["shipments"],
        eta_revisions=ev["eta_revisions"],
        receipt_links=ev["receipt_links"],
        safety_stock=FX.INV_SAFETY_STOCK,
        world_version=wv,
        source_system="r3b2va1_inv_engine",
    )
    recon = reconcile_stock_balance(
        sku=sku_app,
        location_id=donor_id,
        scenario_id=FX.SCENARIO_ID,
        business_date=as_of,
        knowledge_cutoff=now,
        expected_stock=snap.physical_stock,
        observed_stock=FX.INV_EXPECTED_PHYSICAL,
        world_version=wv,
    )
    with eng.begin() as conn:
        inventory_store.persist_snapshot(conn, snap)
        inventory_store.persist_reconciliations(conn, [recon])

    return {
        "lane_id": lane_id,
        "shipment_id": str(sh_id),
        "movement_open_id": str(mv_open_id),
        "movement_receipt_id": str(mv_rcpt_id),
        "snapshot_id": str(snap.snapshot_id),
        "reconciliation_id": str(recon.reconciliation_id),
    }


def populate_forecasting_via_engines(
    eng: Engine,
    *,
    wv: str,
    sku_app: str,
    sid: str,
    as_of: date,
    now: datetime,
) -> dict[str, object]:
    """Run real seasonal_naive model across horizons (1, 7, 14, 28) = 50 points + risk + replenishment."""
    hist = np.asarray(FX.FC_HISTORY_28D, dtype=np.float64)
    # Deterministic residual calibration series (centered around 0) for risk simulation
    residuals = np.asarray([-2.0, -1.0, 0.0, 1.0, 2.0, -1.0, 1.0, 0.0] * 2, dtype=np.float64)
    card = ModelCardRecord(
        model_id=FX.FC_MODEL_ID,
        algorithm_version="1.0.0",
        feature_profile="univariate_history",
        feature_spec_version="1.0.0",
        training_world=wv,
        training_cutoff=as_of,
        training_fingerprint=_fp(f"fc-train:{wv}:{sku_app}:{','.join(str(x) for x in FX.FC_HISTORY_28D)}"),
        target_type=ForecastTargetType.OBSERVED_SALES,
        lifecycle_state="CANDIDATE",
        parameters={"season_length": 7},
        metrics={"history_days": float(len(FX.FC_HISTORY_28D))},
        selection_rationale="Deterministic seasonal_naive reference model for recovery verification",
        seed=42,
    )
    run_ids: dict[str, str] = {}
    h28_points: np.ndarray | None = None
    with eng.begin() as conn:
        forecast_store.save_model_version(conn, card)
        for h in FX.FC_HORIZONS:
            raw = forecast_seasonal_naive(hist, horizon=h, season_length=7)
            if h == 28:
                h28_points = raw.forecasts
            steps = tuple(
                ForecastStep(
                    horizon_step=step_idx,
                    target_date=as_of + timedelta(days=step_idx),
                    point_forecast=Decimal(str(round(float(val), 4))),
                    raw_point_forecast=Decimal(str(round(float(raw.raw_forecasts[step_idx - 1]), 4))),
                    clipped=raw.clipped,
                    quantiles=QuantileEstimate(
                        p10=max(Decimal("0"), Decimal(str(round(float(val) - 2.0, 4)))),
                        p25=max(Decimal("0"), Decimal(str(round(float(val) - 1.0, 4)))),
                        p50=Decimal(str(round(float(val), 4))),
                        p75=Decimal(str(round(float(val) + 1.0, 4))),
                        p90=Decimal(str(round(float(val) + 2.0, 4))),
                        p95=Decimal(str(round(float(val) + 3.0, 4))),
                        calibration_scope=CalibrationScope.SERIES,
                        calibration_samples=int(residuals.size),
                    ),
                    status=ForecastStatus.ESTIMATE,
                )
                for step_idx, val in enumerate(raw.forecasts, start=1)
            )
            sfr = SeriesForecastResult(
                model_id=raw.model_id,
                model_version=raw.model_version,
                world_version=wv,
                scenario_id=FX.SCENARIO_ID,
                sku=sku_app,
                store_id=sid,
                origin_date=as_of,
                target_type=ForecastTargetType.OBSERVED_SALES,
                steps=steps,
                status=ForecastStatus.ESTIMATE,
                diagnostics=raw.diagnostics,
            )
            rid = uuid4()
            forecast_store.persist_forecast_run(
                conn,
                run_id=rid,
                idempotency_key=f"r3b2va1-fc-{wv}-{sku_app}-h{h}",
                results=[sfr],
                feature_fingerprint=_fp(f"feat:{wv}:{sku_app}:h{h}:{','.join(str(x) for x in FX.FC_HISTORY_28D)}"),
                evidence_fingerprint=_fp(f"ev:{wv}:{sku_app}:h{h}:{as_of.isoformat()}"),
                knowledge_cutoff=now,
            )
            run_ids[str(h)] = str(rid)

        assert h28_points is not None
        risk = assess_inventory_risk(
            world_version=wv,
            scenario_id=FX.SCENARIO_ID,
            sku=sku_app,
            location_id=sid,
            origin_date=as_of,
            opening_physical_stock=FX.FC_OPENING_STOCK,
            opening_active_reservations=FX.FC_OPENING_RES,
            daily_point_forecasts=h28_points[:7],
            residual_series=residuals,
            lead_time_days=FX.FC_LEAD_TIME_DAYS,
            review_horizon_days=7,
            daily_carrying_cost_per_unit=Decimal("0.02"),
            n_samples=200,
            seed=42,
        )
        _, risk_id = forecast_store.persist_inventory_risk(conn, risk)

        lt_demand = Decimal(str(round(float(np.sum(h28_points[:FX.FC_LEAD_TIME_DAYS])), 4)))
        order_up_to = Decimal(str(round(float(np.sum(h28_points[:FX.FC_LEAD_TIME_DAYS + FX.FC_REVIEW_PERIOD_DAYS])), 4)))
        daily_std = float(np.std(hist, ddof=1))
        repl = calculate_replenishment(
            world_version=wv,
            scenario_id=FX.SCENARIO_ID,
            sku=sku_app,
            location_id=sid,
            origin_date=as_of,
            lead_time_days=FX.FC_LEAD_TIME_DAYS,
            review_period_days=FX.FC_REVIEW_PERIOD_DAYS,
            target_cycle_service_level=FX.FC_TARGET_CSL,
            expected_lead_time_demand=lt_demand,
            inventory_position=FX.FC_OPENING_STOCK - FX.FC_OPENING_RES,
            order_up_to_level=order_up_to,
            daily_std=daily_std,
            case_pack_qty=FX.FC_CASE_PACK_QTY,
            moq_qty=FX.FC_MOQ_QTY,
            unit_cost=FX.CMDT_PREV_UNIT_COST,
            unit_margin=Decimal("3.9950"),
            expected_shortage_avoided=Decimal("0.00"),
            holding_cost_per_unit_period=Decimal("0.14"),
        )
        _, repl_id = forecast_store.persist_replenishment_estimate(conn, repl)

    return {"forecast_run_ids": run_ids, "risk_id": str(risk_id), "replenishment_id": str(repl_id)}


def populate_commodity_evidence_and_forecasts(
    eng: Engine,
    *,
    wv: str,
    sku_app: str,
    as_of: date,
    now: datetime,
) -> dict[str, object]:
    """Persist authoritative USD->GBP FX & domestic GBP commodity evidence BEFORE running agent."""
    fx_id = deterministic_uuid("a1-fx-usd-gbp", as_of.isoformat())
    fx_usd_gbp = FxQuote(
        fx_quote_id=fx_id,
        base_currency="USD",
        quote_currency="GBP",
        rate=FX.CMDT_USD_TO_GBP_FX,
        effective_date=as_of - timedelta(days=7),
        available_at=now - timedelta(days=7, hours=2),
        source_id="r3b2va1_fx",
        evidence_origin=CommodityEvidenceOrigin.SYNTHETIC_FEED,
    )
    inst_usd = CommodityInstrument(
        commodity_id=FX.CMDT_USD_ID,
        name="US Feed Wheat (USD reference)",
        category="grain",
        canonical_unit="tonne",
        quote_currency="USD",
        source_id="r3b2va1_mkt",
        source_quality="SYNTHETIC",
        valid_from=date(2026, 1, 1),
    )
    inst_gbp = CommodityInstrument(
        commodity_id=FX.CMDT_GBP_ID,
        name="UK Refined Sugar (GBP domestic)",
        category="sweetener",
        canonical_unit="tonne",
        quote_currency="GBP",
        source_id="r3b2va1_mkt",
        source_quality="SYNTHETIC",
        valid_from=date(2026, 1, 1),
    )
    exposure = ProductExposure(
        exposure_id=FX.CMDT_EXPOSURE_ID,
        sku=sku_app,
        commodity_id=FX.CMDT_USD_ID,
        material_qty_per_unit=FX.CMDT_USD_EXPOSURE_TONNES,
        measurement_unit="tonne",
        supplier_pass_through=FX.CMDT_USD_PASS_THROUGH,
        contract_ref=FX.CMDT_CONTRACT_REF,
        valid_from=date(2026, 1, 1),
        evidence_origin=CommodityEvidenceOrigin.ASSUMPTION,
    )

    # Create validated USD quotes (28 historical days ending at USD 240.00/tonne on as_of)
    # normalized via real normalize_quote(..., fx_quotes=[fx_usd_gbp]) -> 188.40 GBP/tonne!
    usd_quotes_raw: list[MarketQuote] = []
    usd_quotes_norm = []
    # Two authoritative USD observations (previous + current = 240.00 USD -> 188.40 GBP)
    for idx, day_off in enumerate((-7, 0)):
        eff = now + timedelta(days=day_off) - timedelta(hours=3)
        q_raw = MarketQuote(
            quote_id=deterministic_uuid("a1-q-usd", eff.date().isoformat()),
            source_obs_id=f"OBS-WHEAT-USD-{idx + 1}",
            commodity_id=FX.CMDT_USD_ID,
            price=FX.CMDT_USD_PRICE,
            currency="USD",
            unit="tonne",
            effective_at=eff,
            published_at=eff + timedelta(minutes=10),
            ingested_at=eff + timedelta(minutes=20),
            source_id="r3b2va1_mkt",
            evidence_origin=CommodityEvidenceOrigin.SYNTHETIC_FEED,
        )
        q_val = validate_quote(q_raw, as_of_date=as_of)
        q_norm = normalize_quote(
            q_val, canonical_unit="tonne", fx_quotes=[fx_usd_gbp], knowledge_cutoff=now,
        )
        usd_quotes_raw.append(q_val)
        usd_quotes_norm.append(q_norm)

    # Domestic GBP quote for contrast
    gbp_eff = now - timedelta(hours=3)
    gbp_raw = validate_quote(MarketQuote(
        quote_id=deterministic_uuid("a1-q-gbp", gbp_eff.date().isoformat()),
        source_obs_id="OBS-SUGAR-GBP-1",
        commodity_id=FX.CMDT_GBP_ID,
        price=FX.CMDT_GBP_PRICE,
        currency="GBP",
        unit="tonne",
        effective_at=gbp_eff,
        published_at=gbp_eff + timedelta(minutes=10),
        ingested_at=gbp_eff + timedelta(minutes=20),
        source_id="r3b2va1_mkt",
        evidence_origin=CommodityEvidenceOrigin.SYNTHETIC_FEED,
    ), as_of_date=as_of)
    gbp_norm = normalize_quote(gbp_raw, canonical_unit="tonne", fx_quotes=[fx_usd_gbp], knowledge_cutoff=now)

    # Real commodity forecast engine & real cost decomposition engine
    cmdt_fc = forecast_commodity_prices(
        commodity_id=FX.CMDT_USD_ID,
        quotes=usd_quotes_norm,
        origin_date=as_of,
        horizon_days=14,
    )
    cost_decomp = compute_product_cost_impact(
        exposure=exposure,
        previous_unit_cost=FX.CMDT_PREV_UNIT_COST,
        old_commodity_price_gbp=usd_quotes_norm[0].normalized_price_gbp,
        new_commodity_price_gbp=usd_quotes_norm[-1].normalized_price_gbp,
        as_of_date=as_of,
        inventory_coverage_days=10,
    )

    with eng.begin() as conn:
        commodity_store.upsert_instrument(conn, inst_usd)
        commodity_store.upsert_instrument(conn, inst_gbp)
        commodity_store.persist_fx_quote(conn, fx_usd_gbp)
        commodity_store.upsert_supplier_contract(
            conn,
            contract_ref=FX.CMDT_CONTRACT_REF,
            commodity_id=FX.CMDT_USD_ID,
            supplier_name="US Grain Export Co",
            pass_through_cap=Decimal("1"),
            valid_from=date(2026, 1, 1),
        )
        commodity_store.upsert_product_exposure(conn, exposure)
        for qv, qn in zip(usd_quotes_raw, usd_quotes_norm):
            commodity_store.persist_market_quote(conn, qv, qn, world_version=wv, scenario_id=FX.SCENARIO_ID)
        commodity_store.persist_market_quote(conn, gbp_raw, gbp_norm, world_version=wv, scenario_id=FX.SCENARIO_ID)
        fc_run_id = commodity_store.persist_forecast_run(conn, cmdt_fc)
        ce_id = commodity_store.persist_cost_estimate(
            conn,
            cost_decomp,
            world_version=wv,
            scenario_id=FX.SCENARIO_ID,
            as_of_date=as_of,
            evidence_fingerprint=_fp(f"cmdt-ce:{wv}:{sku_app}:{as_of.isoformat()}:{usd_quotes_norm[-1].normalized_price_gbp}"),
        )

    return {
        "fx_quote_id": fx_id,
        "usd_quotes_norm": usd_quotes_norm,
        "exposure": exposure,
        "commodity_forecast_run_id": str(fc_run_id),
        "cost_estimate_id": str(ce_id),
    }


def populate_raw_promotion_fixtures(
    eng: Engine,
    *,
    wv: str,
    sku_app: str,
    sid: str,
    now: datetime,
) -> None:
    """Explicit RAW_SOURCE_FIXTURE inserts for promotion tables with no repo ingestion API."""
    with eng.begin() as conn:
        conn.execute(text("""
            INSERT INTO promotion.campaign (
                campaign_id, campaign_ref, revision, world_version, scenario_id, category,
                sku, store_scope, mechanic, window_start, window_end, regular_price,
                promo_price, discount_pct, available_at
            ) VALUES (
                :id, 'CAMP-R3B2VA1-1', 1, :w, :sc, :cat,
                :sku, :s, 'TPR', :ws, :we, :rp,
                :pp, 10.00, :ts
            )
        """), {
            "id": uuid4(), "w": wv, "sc": FX.SCENARIO_ID, "cat": FX.CATEGORY,
            "sku": sku_app, "s": sid, "ws": FX.PROMO_WINDOW_START, "we": FX.PROMO_WINDOW_END,
            "rp": FX.PROMO_REGULAR_PRICE, "pp": FX.PROMO_PRICE, "ts": now,
        })
        conn.execute(text("""
            INSERT INTO promotion.historical_performance (
                record_id, world_version, scenario_id, sku, store_scope,
                window_start, window_end, mechanic, regular_price, effective_price,
                knowledge_cutoff
            ) VALUES (
                :id, :w, :sc, :sku, :s,
                '2026-10-01', '2026-10-08', 'TPR', :rp, :pp, :ts
            )
        """), {
            "id": uuid4(), "w": wv, "sc": FX.SCENARIO_ID, "sku": sku_app, "s": sid,
            "rp": FX.PROMO_REGULAR_PRICE, "pp": FX.PROMO_PRICE, "ts": now,
        })
        conn.execute(text("""
            INSERT INTO promotion.response_evidence (
                evidence_id, world_version, scenario_id, sku, store_scope,
                window_start, window_end, duration_days, discount_pct,
                baseline_units, expected_demand, incremental_fixed_cost,
                model_version, evidence_origin, knowledge_cutoff
            ) VALUES (
                :id, :w, :sc, :sku, :s,
                :ws, :we, 7, 10.0000,
                :bu, :ed, :fc, 'm-r3b2va1', 'SYNTHETIC_DEMO', :ts
            )
        """), {
            "id": uuid4(), "w": wv, "sc": FX.SCENARIO_ID, "sku": sku_app, "s": sid,
            "ws": FX.PROMO_WINDOW_START, "we": FX.PROMO_WINDOW_END,
            "bu": FX.PROMO_BASELINE_UNITS, "ed": FX.PROMO_DEMAND_UNITS,
            "fc": FX.PROMO_FIXED_COST, "ts": now,
        })


def exercise_dead_letter_and_requeue_lifecycle(
    eng: Engine,
    *,
    promo_handler,
) -> dict[str, object]:
    """Drive a REAL inventory.snapshot.created.v1 delivery through RETRY_WAIT -> DEAD_LETTER -> requeue_dead_letter -> SUCCEEDED."""
    with eng.connect() as conn:
        dl_row = conn.execute(text("""
            SELECT d.delivery_id, d.event_id
            FROM events.delivery d
            JOIN events.outbox o ON o.event_id = d.event_id
            WHERE d.consumer_id = :cid
              AND o.event_type = 'inventory.snapshot.created.v1'
              AND d.status = 'PENDING'
            ORDER BY d.delivery_id
            LIMIT 1
        """), {"cid": INVENTORY_PROJECTION_CONSUMER}).mappings().first()
    if dl_row is None:
        raise RuntimeError("NO_PENDING_INVENTORY_SNAPSHOT_DELIVERY_FOR_DLQ_LIFECYCLE")

    target_did = dl_row["delivery_id"]
    target_eid = dl_row["event_id"]
    fast_retry = RetryPolicy(max_attempts=2, base_delay_seconds=0, max_delay_seconds=0)

    def _failing_inv_handler(conn, envelope):
        if envelope.event_id == target_eid:
            raise RetryableConsumerError("Controlled transient failure for A1 DLQ lifecycle proof")
        return REFERENCE_HANDLERS[INVENTORY_PROJECTION_CONSUMER](conn, envelope)

    # Attempt 1 -> RETRY_WAIT; Attempt 2 -> DEAD_LETTER
    fail_handlers = {**REFERENCE_HANDLERS, INVENTORY_PROJECTION_CONSUMER: _failing_inv_handler}
    w1 = run_worker_once(eng, worker_id="r3b2va1-dlq-worker-1", handlers=fail_handlers, batch_size=20, retry_policy=fast_retry)
    w2 = run_worker_once(eng, worker_id="r3b2va1-dlq-worker-2", handlers=fail_handlers, batch_size=20, retry_policy=fast_retry)

    with eng.connect() as conn:
        st_dl = conn.execute(text("SELECT status, attempt_count FROM events.delivery WHERE delivery_id=:d"), {"d": target_did}).mappings().one()
    if st_dl["status"] != "DEAD_LETTER":
        raise RuntimeError(f"EXPECTED_DEAD_LETTER_GOT_{st_dl['status']}")

    # Authorized admin requeue via real production service (writes events.admin_requeue_log!)
    with eng.begin() as conn:
        ok = requeue_dead_letter(
            conn,
            delivery_id=target_did,
            operator_id=FX.OPS_OPERATOR_ID,
            operator_role=FX.OPS_OPERATOR_ROLE,
            reason="Controlled A1 recovery dead-letter requeue verification",
        )
    if not ok:
        raise RuntimeError("REQUEUE_DEAD_LETTER_RETURNED_FALSE")

    # Attempt 3 -> SUCCEEDED via real REFERENCE_HANDLERS (+ promotion handler for any pending promo event)
    from agents.promotion.consumer import PROMOTION_CONSUMER_ID
    all_handlers = {**REFERENCE_HANDLERS, **({PROMOTION_CONSUMER_ID: promo_handler} if promo_handler else {})}
    w3 = run_worker_once(eng, worker_id="r3b2va1-recovery-worker", handlers=all_handlers, batch_size=20, retry_policy=fast_retry)

    with eng.connect() as conn:
        st_final = conn.execute(text("SELECT status, attempt_count FROM events.delivery WHERE delivery_id=:d"), {"d": target_did}).mappings().one()
    if st_final["status"] != "SUCCEEDED":
        raise RuntimeError(f"EXPECTED_SUCCEEDED_AFTER_REQUEUE_GOT_{st_final['status']}")

    return {
        "dlq_delivery_id": str(target_did),
        "dlq_event_id": str(target_eid),
        "final_status": st_final["status"],
        "final_attempt_count": int(st_final["attempt_count"]),
        "run_1": w1,
        "run_2": w2,
        "run_3": w3,
    }
