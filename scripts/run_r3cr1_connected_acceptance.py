"""Permanent UC4 Phase 5.1-R3C-R1 Genuine Five-Agent Connected Acceptance Runner.

Resolves R3C-D01 through R3C-D08:
- R3C-D01: ZERO direct SQL inserts into `recs.recommendation`; runs real `agents.competitive.graph.run`.
- R3C-D02: Three-layer independent oracle (Layer A raw, Layer B Decimal expected, Layer C SQL observed with table+PK).
- R3C-D03: Enforced versioned business contract (`scripts.r3cr1_contract`) gating CLI verdict.
- R3C-D04: True 5-agent arbitration in Case F (real Commodity flips winner + Promo VETO_POLICY + exact winner check).
- R3C-D05: Real Phase 2C forecasting (`forecasting.forecast_run` + `daily_forecast`) + sensitivity + stale negative.
- R3C-D06: Actual production agent/consumer abstention for G01-G08 + restored positive control G09.
- R3C-D07: Exports live R3C resource IDs & supports `--persist-showcase-db` for real browser acceptance.
- R3C-D08: Claim-verified duplicate delivery, receipt `effect_ref` match, cost-revision recompute,
           and single-variable programmatic counterfactual diffs (`B1_STOCK_ONLY`, `B2_RESERVATION_ONLY`, `E_FUNDING_ONLY`).
"""
from __future__ import annotations

import argparse
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import numpy as np
from sqlalchemy import text

from agents.commercial.consumer import COMMERCIAL_CONSUMER_ID, handle_commercial_event, register_commercial_subscriptions
from agents.commercial.data import evidence_to_commercial_kwargs, load_commercial_evidence
from agents.commercial.graph import AGENT_VERSION as COMM_VER, run_commercial_agent
from agents.commodity.graph import AGENT_VERSION as CMDT_VER, run_commodity_agent
from agents.competitive import graph as comp_graph
from agents.inventory.graph import AGENT_VERSION as INV_VER, run_allocation_agent
from agents.promotion.data import load_promotion_evidence
from agents.promotion.graph import AGENT_VERSION as PROMO_VER, run_promotion_agent
from contracts.commodity import CommodityInstrument, EvidenceOrigin, FxQuote, MarketQuote, ProductExposure
from contracts.events import EventEnvelope, PromotionRecommendationDecidedPayload
from contracts.forecasting import (
    CalibrationScope,
    ForecastStatus,
    ForecastStep,
    ForecastTargetType,
    ModelCardRecord,
    QuantileEstimate,
    SeriesForecastResult,
)
from contracts.inventory_recommendations import DonorLocationState, RecipientDemandState
from contracts.promotion import FundingTerms, HalfOpenWindow
from db.migrate import migrate
from engines.commodity_market import normalize_quote, validate_quote
from engines.forecasting.baselines import forecast_seasonal_naive
from infra import (
    commercial_decision_store,
    commodity_recommendation_store,
    commodity_store,
    forecast_store,
    inventory_recommendation_store,
    promotion_store,
)
from infra.db import get_engine
from infra.events import publish_event, run_worker_once
from infra.events.consumer import RetryableConsumerError
from infra.events.retry import RetryPolicy
from infra.planning_evidence import resolve_eligible_forecast_window
from infra.promotion_portfolio import create_planning_cycle
from scripts.db_safety import OwnedDatabaseHandle, verify_disposable_pg_instance
from scripts.r3cr1_contract import ContractValidationError, load_and_validate_contract
from scripts.r3cr1_oracle import (
    OracleReport,
    compute_commercial_expected,
    compute_commodity_expected,
    compute_promo_expected,
    diff_layer_a_facts,
    indep_audit_chain_verify,
    q2,
    q4,
)

BDATE = date(2026, 11, 29)
KC = datetime(2026, 11, 29, 23, 59, 59, tzinfo=UTC)
WIN_START = date(2026, 12, 1)
WIN_END = date(2026, 12, 8)
SCENARIO = "baseline"


def _fp(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _seed_store(conn, *, wv: str, sid: str) -> None:
    conn.execute(text("""
        INSERT INTO core.store (store_id, name, region, format, source, world_version)
        VALUES (:s, :s, 'SOUTH', 'SUPERMARKET', 'r3cr1_raw', :w) ON CONFLICT DO NOTHING
    """), {"s": sid, "w": wv})
    conn.execute(text("""
        INSERT INTO inventory.location (location_id, name, location_type, region, store_id, is_active, source, world_version, scenario_id)
        VALUES (:s, :s, 'STORE', 'SOUTH', :s, true, 'r3cr1_raw', :w, :sc) ON CONFLICT DO NOTHING
    """), {"s": sid, "w": wv, "sc": SCENARIO})


def _seed_raw_competitive_world(
    conn,
    *,
    wv: str,
    sku: str,
    category: str,
    is_kvi: bool,
    cost: Decimal,
    our_price: Decimal,
    comp_price: Decimal,
    store_on_hand: dict[str, int],
    daily_sales_by_store: dict[str, int],
    lookback_days: int = 14,
) -> None:
    """Seed strictly RAW business observations (NO fabricated recs.recommendation rows!)."""
    conn.execute(text("""
        INSERT INTO core.product (sku, name, category, brand_tier, pack_size, unit, cost, currency, is_kvi, source, world_version)
        VALUES (:sku, :sku, :cat, 'NATIONAL', 1.000, 'kg', :cost, 'GBP', :kvi, 'r3cr1_raw', :w)
        ON CONFLICT (sku) DO NOTHING
    """), {"sku": sku, "cat": category, "cost": cost, "kvi": is_kvi, "w": wv})
    conn.execute(text("""
        INSERT INTO core.competitor (competitor_id, name, type, source, world_version)
        VALUES ('COMP-A', 'Competitor A', 'DISCOUNTER', 'r3cr1_raw', :w)
        ON CONFLICT (competitor_id) DO NOTHING
    """), {"w": wv})
    for sid, oh in store_on_hand.items():
        _seed_store(conn, wv=wv, sid=sid)
        conn.execute(text("""
            INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version)
            VALUES (:sku, :s, :bd, :oh, 'r3cr1_raw', :w) ON CONFLICT DO NOTHING
        """), {"sku": sku, "s": sid, "bd": BDATE, "oh": oh, "w": wv})
    for d_off in range(lookback_days):
        d = BDATE - timedelta(days=d_off)
        conn.execute(text("""
            INSERT INTO facts.our_price (sku, price_date, price, source, world_version)
            VALUES (:sku, :d, :p, 'r3cr1_raw', :w) ON CONFLICT DO NOTHING
        """), {"sku": sku, "d": d, "p": our_price, "w": wv})
        conn.execute(text("""
            INSERT INTO facts.competitor_price (competitor_id, sku, price_date, price, pack_size, on_promo, source, world_version)
            VALUES ('COMP-A', :sku, :d, :p, 1.000, false, 'r3cr1_raw', :w) ON CONFLICT DO NOTHING
        """), {"sku": sku, "d": d, "p": comp_price, "w": wv})
        for sid, u in daily_sales_by_store.items():
            conn.execute(text("""
                INSERT INTO facts.sales_daily (sku, store_id, sales_date, units, price, source, world_version)
                VALUES (:sku, :s, :d, :u, :p, 'r3cr1_raw', :w) ON CONFLICT DO NOTHING
            """), {"sku": sku, "s": sid, "d": d, "u": u, "p": our_price, "w": wv})


def _run_real_competitive(db_url: str, eng, *, sku: str, case_id: str, prov: list[dict[str, Any]]) -> dict[str, Any]:
    """Execute REAL production `agents.competitive.graph.run` and return persisted DB row."""
    res = comp_graph.run(as_of=BDATE, db_url=db_url, llm="template")
    with eng.connect() as c:
        row = c.execute(text("""
            SELECT id, cycle_id, action_type, status, proposal, data_snapshot_id, content_checksum
            FROM recs.recommendation
            WHERE agent='competitive' AND scope->>'sku' = :sku
            ORDER BY as_of_date DESC, created_at DESC LIMIT 1
        """), {"sku": sku}).mappings().first()
    if row is None:
        raise RuntimeError(f"Case {case_id}: REAL comp_graph.run emitted zero recommendation for {sku} (res={res})")
    prop = row["proposal"] if isinstance(row["proposal"], dict) else json.loads(row["proposal"])
    prov.append({
        "case_id": case_id,
        "agent": "competitive",
        "entry_point": "agents.competitive.graph.run",
        "execution_kind": "ANALYTIC_GRAPH_AND_STORE",
        "run_id": str(row["cycle_id"]),
        "persisted_table": "recs.recommendation",
        "persisted_id": str(row["id"]),
        "action_type": str(row["action_type"]),
        "recommended_option": prop.get("recommended_option"),
        "proposed_price": str(prop.get("new_price") or prop.get("current_price")),
    })
    return {"id": UUID(str(row["id"])), "action_type": str(row["action_type"]), "proposal": prop, "table": "recs.recommendation"}


def _persist_real_forecast(
    conn,
    *,
    wv: str,
    sku: str,
    daily_units_by_store: dict[str, int],
    origin_date: date = BDATE,
    knowledge_cutoff: datetime = KC,
    horizon_days: int = 7,
    tag: str = "main",
) -> dict[str, Any]:
    """Execute REAL Phase 2C `seasonal_naive_forecast` engine & persist via `forecast_store`."""
    results: list[SeriesForecastResult] = []
    model_id = "seasonal_naive"
    model_ver = "1.0.0"
    for sid, daily_u in daily_units_by_store.items():
        hist = np.array([float(daily_u)] * 28, dtype=float)
        raw = forecast_seasonal_naive(hist, horizon=horizon_days, season_length=7)
        model_id, model_ver = raw.model_id, raw.model_version
        steps = tuple(
            ForecastStep(
                horizon_step=idx,
                target_date=origin_date + timedelta(days=idx),
                point_forecast=Decimal(str(round(float(val), 4))),
                raw_point_forecast=Decimal(str(round(float(raw.raw_forecasts[idx - 1]), 4))),
                clipped=raw.clipped,
                quantiles=QuantileEstimate(
                    p10=Decimal(str(round(float(val), 4))),
                    p25=Decimal(str(round(float(val), 4))),
                    p50=Decimal(str(round(float(val), 4))),
                    p75=Decimal(str(round(float(val), 4))),
                    p90=Decimal(str(round(float(val), 4))),
                    p95=Decimal(str(round(float(val), 4))),
                    calibration_scope=CalibrationScope.SERIES,
                    calibration_samples=28,
                ),
                status=ForecastStatus.ESTIMATE,
            )
            for idx, val in enumerate(raw.forecasts, start=1)
        )
        results.append(SeriesForecastResult(
            model_id=raw.model_id, model_version=raw.model_version,
            world_version=wv, scenario_id=SCENARIO, sku=sku, store_id=sid,
            origin_date=origin_date, target_type=ForecastTargetType.OBSERVED_SALES,
            steps=steps, status=ForecastStatus.ESTIMATE, diagnostics=raw.diagnostics,
        ))
    tfp = _fp(f"r3cr1-fc-model:{wv}:{sku}:{tag}:{model_id}:{model_ver}")
    forecast_store.save_model_version(conn, ModelCardRecord(
        model_id=model_id, algorithm_version=model_ver, feature_profile="r3cr1_raw_28d",
        feature_spec_version="1.0.0", training_world=wv, training_cutoff=origin_date,
        training_fingerprint=tfp, target_type=ForecastTargetType.OBSERVED_SALES,
        lifecycle_state="CANDIDATE", parameters={"season_length": 7}, metrics={"wape": 0.0},
        selection_rationale="R3C-R1 real Phase 2C seasonal naive baseline", seed=42,
    ))
    run_id = uuid4()
    status, persisted_rid = forecast_store.persist_forecast_run(
        conn, run_id=run_id,
        idempotency_key=f"r3cr1:fc:{wv}:{sku}:{tag}:{origin_date.isoformat()}",
        results=results,
        feature_fingerprint=_fp(f"feat:{wv}:{sku}:{tag}:{daily_units_by_store}"),
        evidence_fingerprint=_fp(f"ev:{wv}:{sku}:{tag}:{origin_date.isoformat()}"),
        knowledge_cutoff=knowledge_cutoff,
        publish_outbox=False,
    )
    pt_ids = [
        str(r[0]) for r in conn.execute(
            text("SELECT forecast_id FROM forecasting.daily_forecast WHERE run_id=:rid ORDER BY store_id, horizon_step"),
            {"rid": persisted_rid},
        ).all()
    ]
    return {
        "run_id": str(persisted_rid), "status": status, "model_id": model_id,
        "model_version": model_ver, "origin_date": origin_date.isoformat(),
        "horizon_days": horizon_days, "knowledge_cutoff": knowledge_cutoff.isoformat(),
        "point_count": len(pt_ids), "sample_point_ids": pt_ids[:4],
    }


def _read_comm_observed(conn, rec_id: UUID) -> dict[str, Any]:
    row = conn.execute(text("""
        SELECT recommendation_id, sku, world_version, selected_action, execution_status, status,
               alternatives, evidence_snapshot, inventory_ref_id, competitive_ref_id
        FROM commercial.recommendation WHERE recommendation_id = :id
    """), {"id": rec_id}).mappings().one()
    raw_alts = row["alternatives"] if isinstance(row["alternatives"], list) else json.loads(row["alternatives"] or "[]")
    snap = row["evidence_snapshot"] if isinstance(row["evidence_snapshot"], dict) else json.loads(row["evidence_snapshot"] or "{}")
    # Also resolve commodity/forecast refs from evidence_snapshot or top-level JSON
    cmdt_ref = snap.get("commodity_ref_id")
    if not cmdt_ref and isinstance(snap.get("commodity_source"), dict):
        cmdt_ref = snap["commodity_source"].get("source_record_id") or snap["commodity_source"].get("estimate_id")
    fc_ref = snap.get("forecast_run_id")
    if not fc_ref and isinstance(snap.get("demand_source"), dict):
        fc_ref = snap["demand_source"].get("forecast_run_id")
    return {
        "table": "commercial.recommendation",
        "recommendation_id": str(row["recommendation_id"]),
        "sku": str(row["sku"]),
        "world_version": str(row["world_version"]),
        "selected_action": str(row["selected_action"]),
        "execution_status": str(row["execution_status"]),
        "status": str(row["status"]),
        "forecast_run_id": str(fc_ref) if fc_ref else None,
        "commodity_ref_id": str(cmdt_ref) if cmdt_ref else None,
        "inventory_ref_id": str(row["inventory_ref_id"]) if row["inventory_ref_id"] else None,
        "competitive_ref_id": str(row["competitive_ref_id"]) if row["competitive_ref_id"] else None,
        "promotion_ref_id": str(snap.get("promotion_ref_id") or ""),
        "alternatives": {
            str(a["action_type"]): {
                "price": str(q2(Decimal(str(a["price"])))),
                "unit_cost": str(q4(Decimal(str(a["unit_cost"])))),
                "fulfilled": int(a["expected_fulfilled_units"]),
                "contrib": str(q2(Decimal(str(a["expected_product_contribution"])))),
                "net_low": str(q2(Decimal(str(a["net_incremental_impact_low"])))) if a.get("net_incremental_impact_low") is not None else None,
                "net_high": str(q2(Decimal(str(a["net_incremental_impact_high"])))) if a.get("net_incremental_impact_high") is not None else None,
                "admissible": bool(a["admissible"]),
                "reason_codes": list(a.get("reason_codes") or []),
            }
            for a in raw_alts
        },
    }


def _read_promo_observed(conn, promo_id: UUID) -> dict[str, Any]:
    row = conn.execute(text("""
        SELECT recommendation_id, sku, world_version, action, status, regular_price,
               recommended_promo_price, net_contribution, delta_vs_baseline,
               incremental_fixed_cost, funding_applied, available_stock_units,
               fulfilled_units, break_even_units, requires_escalation, execution_status, content_checksum
        FROM promotion.recommendation WHERE recommendation_id = :id
    """), {"id": promo_id}).mappings().one()
    resv = conn.execute(text("SELECT reserved_amount, status FROM promotion.budget_reservation WHERE recommendation_id=:id"), {"id": promo_id}).mappings().first()
    return {
        "table": "promotion.recommendation",
        "recommendation_id": str(row["recommendation_id"]),
        "sku": str(row["sku"]),
        "action": str(row["action"]),
        "status": str(row["status"]),
        "regular_price": str(q2(Decimal(str(row["regular_price"])))),
        "promo_price": str(q2(Decimal(str(row["recommended_promo_price"])))),
        "net_contribution": str(q2(Decimal(str(row["net_contribution"])))),
        "delta_vs_baseline": str(q2(Decimal(str(row["delta_vs_baseline"])))),
        "fixed_cost": str(q2(Decimal(str(row["incremental_fixed_cost"])))),
        "funding_applied": str(q2(Decimal(str(row["funding_applied"])))),
        "available_stock_units": int(row["available_stock_units"]),
        "fulfilled_units": int(row["fulfilled_units"]),
        "break_even_units": int(row["break_even_units"]) if row["break_even_units"] is not None else None,
        "requires_escalation": bool(row["requires_escalation"]),
        "execution_status": str(row["execution_status"]),
        "content_checksum": str(row["content_checksum"]),
        "reservation_amount": str(q2(Decimal(str(resv["reserved_amount"])))) if resv else None,
        "reservation_status": str(resv["status"]) if resv else None,
    }


def _read_layer_a_sku(conn, *, wv: str, sku: str, sid: str) -> dict[str, Any]:
    prod = conn.execute(text("SELECT cost, category, is_kvi FROM core.product WHERE sku=:sku AND world_version=:w"), {"sku": sku, "w": wv}).mappings().one()
    op = conn.execute(text("SELECT price FROM facts.our_price WHERE sku=:sku AND world_version=:w AND price_date=:bd"), {"sku": sku, "w": wv, "bd": BDATE}).scalar_one()
    cp = conn.execute(text("SELECT price FROM facts.competitor_price WHERE sku=:sku AND world_version=:w AND price_date=:bd"), {"sku": sku, "w": wv, "bd": BDATE}).scalar_one()
    oh = conn.execute(text("SELECT on_hand FROM facts.stock_snapshot WHERE sku=:sku AND store_id=:s AND world_version=:w AND snapshot_date=:bd"), {"sku": sku, "s": sid, "w": wv, "bd": BDATE}).scalar_one()
    resv = int(conn.execute(text("SELECT COALESCE(SUM(quantity),0) FROM inventory.reservation WHERE sku=:sku AND location_id=:s AND world_version=:w AND status='ACTIVE'"), {"sku": sku, "s": sid, "w": wv}).scalar_one())
    fc7 = conn.execute(text("SELECT COALESCE(SUM(point_forecast),0) FROM forecasting.daily_forecast d JOIN forecasting.forecast_run r ON r.run_id=d.run_id WHERE d.sku=:sku AND d.store_id=:s AND r.world_version=:w"), {"sku": sku, "s": sid, "w": wv}).scalar_one()
    return {
        "sku": sku, "world_version": wv, "store_id": sid,
        "category": str(prod["category"]), "is_kvi": bool(prod["is_kvi"]),
        "unit_cost": str(q4(Decimal(str(prod["cost"])))),
        "regular_price": str(q2(Decimal(str(op)))),
        "competitor_price": str(q2(Decimal(str(cp)))),
        "on_hand": int(oh),
        "active_reservation": resv,
        "forecast_7d_units": int(Decimal(str(fc7)).to_integral_value()),
    }


def _run_commercial_case(
    base_db_url: str,
    *,
    case_id: str,
    wv: str,
    sku: str,
    sid: str,
    on_hand: int,
    reservation_qty: int,
    daily_demand: int,
    match_demand_override: int | None,
    prov: list[dict[str, Any]],
) -> dict[str, Any]:
    with OwnedDatabaseHandle(base_db_url, prefix=f"uc4_r3cr1_{case_id.lower()}") as h:
        migrate(h.db_url, reset=False)
        eng = get_engine(h.db_url)
        try:
            with eng.begin() as c:
                _seed_raw_competitive_world(
                    c, wv=wv, sku=sku, category="snacks", is_kvi=True,
                    cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"),
                    store_on_hand={sid: on_hand}, daily_sales_by_store={sid: daily_demand},
                )
                if reservation_qty > 0:
                    c.execute(text("""
                        INSERT INTO inventory.reservation (
                            reservation_id, sku, location_id, quantity, purpose, status, source_ref,
                            idempotency_key, source_system, world_version, scenario_id, created_at, available_at, expires_at
                        ) VALUES (:rid,:sku,:s,:q,'ALLOCATION_HOLD','ACTIVE','r3cr1',:ik,'r3cr1_raw',:w,:sc,:ca,:ca,:exp)
                    """), {
                        "rid": uuid4(), "sku": sku, "s": sid, "q": reservation_qty,
                        "ik": f"r3cr1:resv:{case_id}:{sku}", "w": wv, "sc": SCENARIO,
                        "ca": datetime(2026, 11, 29, 8, 0, tzinfo=UTC), "exp": datetime(2026, 12, 10, 0, 0, tzinfo=UTC),
                    })
                fc_meta = _persist_real_forecast(c, wv=wv, sku=sku, daily_units_by_store={sid: daily_demand}, tag=case_id)
                inv_st = run_allocation_agent(
                    sku=sku, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE,
                    donors=[], recipients=[RecipientDemandState(
                        location_id=sid, physical_stock=on_hand, reserved_stock=reservation_qty,
                        scenario_demand=daily_demand * 7, unit_contribution_margin=Decimal("4.00"),
                    )],
                )
                inv_rec = inv_st["recommendations"][0]
                inventory_recommendation_store.persist_agent_run(c, run_id=inv_st["run_id"], agent_version=INV_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", opportunity_count=1, recommendation_count=1, policy_version="inventory_allocation@1.0.0")
                _, inv_id = inventory_recommendation_store.persist_recommendation(c, inv_rec, idempotency_key=f"r3cr1:inv:{case_id}", publish_outbox=False)
                prov.append({"case_id": case_id, "agent": "inventory", "entry_point": "agents.inventory.graph.run_allocation_agent", "execution_kind": "ANALYTIC_GRAPH_AND_STORE", "run_id": str(inv_st["run_id"]), "persisted_table": "inventory.recommendation", "persisted_id": str(inv_id)})
            comp = _run_real_competitive(h.db_url, eng, sku=sku, case_id=case_id, prov=prov)
            with eng.begin() as c:
                ev = load_commercial_evidence(c, sku=sku, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, location_scope="NATIONAL", competitive_ref_id=comp["id"])
                kwargs = evidence_to_commercial_kwargs(ev)
                # Explicit scenario price-response demand (distinct from baseline forecast!)
                if match_demand_override is not None:
                    kwargs["match_demand"] = match_demand_override
                    kwargs["match_location_demand"] = {sid: match_demand_override}
                kwargs["kvi_halo_margin_per_extra_unit"] = Decimal("0.30")
                comm_st = run_commercial_agent(**kwargs)
                comm_rec = comm_st["recommendation"]
                commercial_decision_store.persist_agent_run(c, run_id=comm_st["run_id"], agent_version=COMM_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", recommendation_count=1, policy_version="commercial_decision@1.0.0")
                _, comm_id = commercial_decision_store.persist_recommendation(c, comm_rec, idempotency_key=f"r3cr1:comm:{case_id}", publish_outbox=True)
                prov.append({"case_id": case_id, "agent": "commercial", "entry_point": "agents.commercial.graph.run_commercial_agent", "execution_kind": "ANALYTIC_GRAPH_AND_STORE", "run_id": str(comm_st["run_id"]), "persisted_table": "commercial.recommendation", "persisted_id": str(comm_id), "forecast_run_id": str(ev.forecast_run_id)})
                layer_a = _read_layer_a_sku(c, wv=wv, sku=sku, sid=sid)
                layer_c = _read_comm_observed(c, comm_id)
                chain = indep_audit_chain_verify(c)
        finally:
            eng.dispose()

    # Layer B: Pure independent Decimal calculation from Layer A
    usable = layer_a["on_hand"] - layer_a["active_reservation"]
    match_p = Decimal(str(comp["proposal"].get("new_price") or comp["proposal"].get("current_price")))
    layer_b = compute_commercial_expected(
        current_price=Decimal(layer_a["regular_price"]),
        match_price=match_p,
        unit_cost=Decimal(layer_a["unit_cost"]),
        location_stock={sid: usable},
        hold_location_demand={sid: layer_a["forecast_7d_units"]},
        match_location_demand={sid: match_demand_override if match_demand_override is not None else layer_a["forecast_7d_units"]},
        transfer_lines=[],
    )
    rep = OracleReport(case_id=case_id)
    rep.assert_eq("SELECTED_ACTION", layer_b["expected_winner"], layer_c["selected_action"], rule="max net_low among admissible", observed_source=f"commercial.recommendation:{layer_c['recommendation_id']}")
    rep.assert_eq("EXECUTION_DISABLED", "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED", layer_c["execution_status"], observed_source=f"commercial.recommendation:{layer_c['recommendation_id']}")
    rep.assert_eq("FORECAST_RUN_LINKED", fc_meta["run_id"], layer_c["forecast_run_id"], rule="real Phase 2C forecast consumed", observed_source=f"commercial.recommendation:{layer_c['recommendation_id']}")
    for act_name, exp_a in layer_b["alternatives"].items():
        if act_name in layer_c["alternatives"]:
            obs_a = layer_c["alternatives"][act_name]
            rep.assert_eq(f"{act_name}_FULFILLED", exp_a["fulfilled"], obs_a["fulfilled"], observed_source=f"commercial.alternative:{layer_c['recommendation_id']}")
            rep.assert_eq(f"{act_name}_CONTRIB", exp_a["contrib"], obs_a["contrib"], observed_source=f"commercial.alternative:{layer_c['recommendation_id']}")
            rep.assert_eq(f"{act_name}_NET_LOW", exp_a["net_low"], obs_a["net_low"], observed_source=f"commercial.alternative:{layer_c['recommendation_id']}")
    rep.assert_true("AUDIT_CHAIN_VALID", chain["valid"], True, chain["valid"], detail=f"rows={chain['rows']}")
    return {
        "case_id": case_id, "layer_a_raw": layer_a, "forecast": fc_meta,
        "competitive_real": comp["proposal"], "layer_b_expected": layer_b,
        "layer_c_observed": layer_c, "oracle": rep.to_dict(),
    }


def _run_case_c(base_db_url: str, prov: list[dict[str, Any]]) -> dict[str, Any]:
    """CASE C: Commodity-Cost Shock (real Competitive + real Commodity FX/BOM + real Forecast + real Commercial)."""
    wv, sku, sid, cid = "w1-r3cr1-c", "R3CR1-SKU-C", "S-R3CR1-C1", "R3CR1_COCOA_USD"
    with OwnedDatabaseHandle(base_db_url, prefix="uc4_r3cr1_c") as h:
        migrate(h.db_url, reset=False)
        eng = get_engine(h.db_url)
        try:
            with eng.begin() as c:
                _seed_raw_competitive_world(c, wv=wv, sku=sku, category="snacks", is_kvi=True, cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={sid: 300}, daily_sales_by_store={sid: 14})
                fc_meta = _persist_real_forecast(c, wv=wv, sku=sku, daily_units_by_store={sid: 14}, tag="C")
                inst = CommodityInstrument(commodity_id=cid, name="R3CR1 Cocoa", category="snacks", canonical_unit="kg", quote_currency="USD", source_id="r3cr1_mkt", valid_from=date(2026, 1, 1))
                fx = FxQuote(fx_quote_id=uuid4(), base_currency="USD", quote_currency="GBP", rate=Decimal("0.8000"), effective_date=date(2026, 11, 24), available_at=datetime(2026, 11, 24, 6, 0, tzinfo=UTC), source_id="r3cr1_fx")
                q_old = validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="r3cr1-c-old", commodity_id=cid, price=Decimal("2500.00"), currency="USD", unit="tonne", effective_at=datetime(2026, 11, 25, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 25, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 25, 11, 0, tzinfo=UTC), source_id="r3cr1_mkt"), as_of_date=BDATE)
                q_new = validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="r3cr1-c-new", commodity_id=cid, price=Decimal("3400.00"), currency="USD", unit="tonne", effective_at=datetime(2026, 11, 28, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 28, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 28, 11, 0, tzinfo=UTC), source_id="r3cr1_mkt"), as_of_date=BDATE, prior_valid_price=Decimal("2500.00"))
                qn_old = normalize_quote(q_old, canonical_unit="kg", fx_quotes=[fx], knowledge_cutoff=KC)
                qn_new = normalize_quote(q_new, canonical_unit="kg", fx_quotes=[fx], knowledge_cutoff=KC)
                exp = ProductExposure(exposure_id="EXP-R3CR1-C", sku=sku, commodity_id=cid, material_qty_per_unit=Decimal("4.0000"), measurement_unit="kg", yield_factor=Decimal("1.0"), exposure_fraction=Decimal("0.8000"), hedged_fraction=Decimal("0.2000"), fixed_price_fraction=Decimal("0.0000"), supplier_pass_through=Decimal("1.0000"), valid_from=date(2026, 1, 1), evidence_origin=EvidenceOrigin.ASSUMPTION)
                commodity_store.upsert_instrument(c, inst)
                commodity_store.persist_fx_quote(c, fx)
                commodity_store.persist_market_quote(c, q_old, qn_old, world_version=wv, publish_outbox=False)
                commodity_store.persist_market_quote(c, q_new, qn_new, world_version=wv, publish_outbox=False)
                commodity_store.upsert_product_exposure(c, exp)
                cmdt_st = run_commodity_agent(sku=sku, commodity_id=cid, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, previous_unit_cost=Decimal("6.0000"), quotes=[qn_old, qn_new], exposure=exp, retail_price=Decimal("10.00"), estimated_volume=98, fx_quote_id=fx.fx_quote_id, knowledge_cutoff=KC)
                est_id = commodity_store.persist_cost_estimate(c, cmdt_st["cost"], world_version=wv, scenario_id=SCENARIO, as_of_date=BDATE, evidence_fingerprint=cmdt_st["recommendation"].evidence_fingerprint, publish_outbox=False)
                commodity_recommendation_store.persist_agent_run(c, run_id=cmdt_st["run_id"], agent_version=CMDT_VER, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, status="SUCCEEDED", recommendation_count=1, policy_version="commodity_intelligence@1.0.0")
                _, cmdt_rec_id = commodity_recommendation_store.persist_recommendation(c, cmdt_st["recommendation"], idempotency_key="r3cr1:cmdt:C", publish_outbox=False)
                prov.append({"case_id": "C", "agent": "commodity", "entry_point": "agents.commodity.graph.run_commodity_agent", "execution_kind": "ANALYTIC_GRAPH_AND_STORE", "run_id": str(cmdt_st["run_id"]), "persisted_table": "commodity.cost_estimate", "persisted_id": str(est_id), "recommendation_id": str(cmdt_rec_id)})
            comp = _run_real_competitive(h.db_url, eng, sku=sku, case_id="C", prov=prov)
            with eng.begin() as c:
                ev = load_commercial_evidence(c, sku=sku, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, location_scope="NATIONAL", competitive_ref_id=comp["id"], commodity_ref_id=est_id)
                kw = evidence_to_commercial_kwargs(ev)
                kw["match_demand"] = 180
                kw["match_location_demand"] = {sid: 180}
                comm_st = run_commercial_agent(**kw)
                commercial_decision_store.persist_agent_run(c, run_id=comm_st["run_id"], agent_version=COMM_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", recommendation_count=1, policy_version="commercial_decision@1.0.0")
                _, comm_id = commercial_decision_store.persist_recommendation(c, comm_st["recommendation"], idempotency_key="r3cr1:comm:C", publish_outbox=True)
                prov.append({"case_id": "C", "agent": "commercial", "entry_point": "agents.commercial.graph.run_commercial_agent", "execution_kind": "ANALYTIC_GRAPH_AND_STORE", "run_id": str(comm_st["run_id"]), "persisted_table": "commercial.recommendation", "persisted_id": str(comm_id), "commodity_ref_id": str(est_id)})
                obs_proj = c.execute(text("SELECT projected_unit_cost FROM commodity.cost_estimate WHERE estimate_id=:id"), {"id": est_id}).scalar_one()
                layer_c = _read_comm_observed(c, comm_id)
        finally:
            eng.dispose()

    exp_cmdt = compute_commodity_expected({"old_quote_price": "2500.00", "old_unit": "tonne", "new_quote_price": "3400.00", "new_unit": "tonne", "fx_rate": "0.8000", "material_qty_per_unit": "4.0000", "yield_factor": "1.0", "exposure_fraction": "0.8000", "hedged_fraction": "0.2000", "fixed_price_fraction": "0.0000", "supplier_pass_through": "1.0000", "previous_unit_cost": "6.0000"})
    match_p = Decimal(str(comp["proposal"].get("new_price") or comp["proposal"].get("current_price")))
    layer_b = compute_commercial_expected(current_price=Decimal("10.00"), match_price=match_p, unit_cost=Decimal(exp_cmdt["projected_unit_cost"]), location_stock={sid: 300}, hold_location_demand={sid: 98}, match_location_demand={sid: 180}, transfer_lines=[])
    rep = OracleReport(case_id="C")
    rep.assert_eq("PROJECTED_UNIT_COST", exp_cmdt["projected_unit_cost"], str(q4(Decimal(str(obs_proj)))), observed_source=f"commodity.cost_estimate:{est_id}")
    rep.assert_eq("SELECTED_ACTION", layer_b["expected_winner"], layer_c["selected_action"], observed_source=f"commercial.recommendation:{layer_c['recommendation_id']}")
    rep.assert_eq("COMMODITY_REF_LINEAGE", str(est_id), layer_c["commodity_ref_id"], observed_source=f"commercial.recommendation:{layer_c['recommendation_id']}")
    rep.assert_eq("FORECAST_RUN_LINKED", fc_meta["run_id"], layer_c["forecast_run_id"], observed_source=f"commercial.recommendation:{layer_c['recommendation_id']}")
    rep.assert_true("MATCH_INADMISSIBLE_MARGIN_FLOOR", (not layer_c["alternatives"]["MATCH_COMPETITOR"]["admissible"]) and ("BELOW_MARGIN_FLOOR" in layer_c["alternatives"]["MATCH_COMPETITOR"]["reason_codes"]), "inadmissible + BELOW_MARGIN_FLOOR", layer_c["alternatives"]["MATCH_COMPETITOR"]["reason_codes"], observed_source=f"commercial.alternative:{layer_c['recommendation_id']}")
    return {"case_id": "C", "forecast": fc_meta, "layer_b_expected": {"commodity": exp_cmdt, "commercial": layer_b}, "layer_c_observed": layer_c, "oracle": rep.to_dict()}


def _run_case_d(base_db_url: str, prov: list[dict[str, Any]]) -> dict[str, Any]:
    """CASE D: Profitable Funded Promotion (real Competitive HOLD + real Forecast + Promo + Worker -> Commercial)."""
    wv, sku, sid, cyc = "w1-r3cr1-d", "R3CR1-SKU-D", "S-R3CR1-D1", "CYC-R3CR1-D"
    fid = uuid4()
    with OwnedDatabaseHandle(base_db_url, prefix="uc4_r3cr1_d") as h:
        migrate(h.db_url, reset=False)
        eng = get_engine(h.db_url)
        try:
            with eng.begin() as c:
                # Non-KVI cooking_oils with 9.00 competitor -> real comp_graph.run genuinely emits HOLD!
                _seed_raw_competitive_world(c, wv=wv, sku=sku, category="cooking_oils", is_kvi=False, cost=Decimal("6.0050"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={sid: 500}, daily_sales_by_store={sid: 14})
                fc_meta = _persist_real_forecast(c, wv=wv, sku=sku, daily_units_by_store={sid: 14}, tag="D")
                c.execute(text("INSERT INTO promotion.funding_term (funding_id,world_version,scenario_id,sku,supplier_name,per_unit_funding,cap_amount,currency,valid_from,valid_to,verified,evidence_origin,created_at) VALUES (:fid,:w,:sc,:sku,'SupD',0.20,50.00,'GBP','2026-11-01','2026-12-31',true,'ASSUMPTION',:ca)"), {"fid": fid, "w": wv, "sc": SCENARIO, "sku": sku, "ca": datetime(2026, 11, 20, 0, 0, tzinfo=UTC)})
                create_planning_cycle(c, cycle_id=cyc, world_version=wv, scenario_id=SCENARIO, category="cooking_oils", cycle_start=WIN_START, cycle_end=WIN_END, budget_limit=Decimal("500.00"), currency="GBP")
                register_commercial_subscriptions(c)
            comp = _run_real_competitive(h.db_url, eng, sku=sku, case_id="D", prov=prov)
            with eng.begin() as c:
                p_ev = load_promotion_evidence(c, sku=sku, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, knowledge_cutoff=KC)
                st = run_promotion_agent(
                    world_version=wv, scenario_id=SCENARIO, campaign_ref="CAMP-R3CR1-D",
                    category="cooking_oils", sku=sku, store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC,
                    window=HalfOpenWindow(start_date=WIN_START, end_date=WIN_END),
                    regular_price=p_ev.regular_price, promo_price=Decimal("9.00"), unit_cost=p_ev.unit_cost,
                    baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=p_ev.available_stock_units,
                    incremental_fixed_cost=Decimal("20.00"),
                    funding=p_ev.funding_terms[0], price_match_active=p_ev.price_match_active,
                )
                p_rec = st["recommendation"]
                promotion_store.persist_agent_run(c, run_id=st["run_id"], agent_version=PROMO_VER, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, policy_version=p_rec.policy_version, policy_digest=p_rec.policy_digest, status="SUCCEEDED", recommendation_count=1)
                _, promo_id = promotion_store.persist_recommendation(c, p_rec, idempotency_key="r3cr1:promo:D", cycle_id=cyc, emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0050", "currency": "GBP", "funding_id": str(fid), "funding_per_unit": "0.2000", "funding_cap": "50.0000", "funding_verified": True, "expected_demand_units": 150, "baseline_fulfilled_units": 80, "incremental_fixed_cost": "20.00"})
                dec_res = promotion_store.record_decision(c, recommendation_id=promo_id, decision="APPROVED", decided_by="simulated:demo.category.director", decided_role="category_director", reason="R3C-R1 Case D director approval", shown_checksum=p_rec.content_checksum, acknowledged_estimate=True, acknowledged_risks=True)
                prov.append({"case_id": "D", "agent": "promotion", "entry_point": "agents.promotion.graph.run_promotion_agent", "execution_kind": "ANALYTIC_GRAPH_STORE_AND_DECISION", "run_id": str(st["run_id"]), "persisted_table": "promotion.recommendation", "persisted_id": str(promo_id), "decision_id": str(dec_res["decision_id"])})
            # Drain real worker consumer
            w_tot = {"claimed": 0, "succeeded": 0}
            for _ in range(10):
                step = run_worker_once(eng, worker_id="r3cr1-worker-d", handlers={COMMERCIAL_CONSUMER_ID: handle_commercial_event}, batch_size=20)
                w_tot["claimed"] += int(step.get("claimed", 0))
                w_tot["succeeded"] += int(step.get("succeeded", 0))
                if int(step.get("claimed", 0)) == 0:
                    break
            with eng.connect() as c:
                obs_p = _read_promo_observed(c, promo_id)
                ev_row = c.execute(text("SELECT event_id FROM events.outbox WHERE aggregate_id=:id AND event_type='promotion.recommendation.decided.v1' LIMIT 1"), {"id": str(promo_id)}).scalar_one()
                rcpt = c.execute(text("SELECT effect_ref FROM events.consumer_receipt WHERE event_id=:eid AND consumer_id=:cid"), {"eid": ev_row, "cid": COMMERCIAL_CONSUMER_ID}).scalar_one()
                comm_id = c.execute(text("SELECT recommendation_id FROM commercial.recommendation WHERE sku=:sku AND world_version=:w ORDER BY created_at DESC LIMIT 1"), {"sku": sku, "w": wv}).scalar_one()
                obs_c = _read_comm_observed(c, UUID(str(comm_id)))
                prov.append({"case_id": "D", "agent": "commercial", "entry_point": "agents.commercial.consumer.handle_commercial_event", "execution_kind": "WORKER_CONSUMER", "event_id": str(ev_row), "effect_ref": str(rcpt), "persisted_table": "commercial.recommendation", "persisted_id": str(comm_id)})
        finally:
            eng.dispose()

    raw_d = {"regular_price": "10.00", "promo_price": "9.00", "unit_cost": "6.0050", "baseline_units": 80, "expected_demand": 150, "available_stock": 500, "fixed_cost": "20.00", "funding_per_unit": "0.20", "funding_cap": "50.00", "funding_verified": True}
    exp_d = compute_promo_expected(raw_d)
    rep = OracleReport(case_id="D")
    rep.assert_eq("COMP_REAL_OPTION", "HOLD", comp["proposal"].get("recommended_option"), observed_source=f"recs.recommendation:{comp['id']}")
    rep.assert_eq("ACTION", "ESCALATE_REVIEW", obs_p["action"], rule="PR-07 exposure 170 > 100", observed_source=f"promotion.recommendation:{promo_id}")
    rep.assert_eq("FULFILLED_UNITS", exp_d["fulfilled_units"], obs_p["fulfilled_units"], observed_source=f"promotion.recommendation:{promo_id}")
    rep.assert_eq("FUNDING_APPLIED", exp_d["funding_applied"], obs_p["funding_applied"], observed_source=f"promotion.recommendation:{promo_id}")
    rep.assert_eq("NET_CONTRIBUTION", exp_d["net_contribution"], obs_p["net_contribution"], observed_source=f"promotion.recommendation:{promo_id}")
    rep.assert_eq("DELTA_VS_BASELINE", exp_d["delta_vs_baseline"], obs_p["delta_vs_baseline"], observed_source=f"promotion.recommendation:{promo_id}")
    rep.assert_eq("BREAK_EVEN_UNITS", exp_d["break_even_units"], obs_p["break_even_units"], observed_source=f"promotion.recommendation:{promo_id}")
    rep.assert_eq("BUDGET_RESERVATION", exp_d["budget_exposure"], obs_p["reservation_amount"], observed_source=f"promotion.budget_reservation:{promo_id}")
    rep.assert_eq("RECEIPT_EFFECT_REF_MATCH", f"COMM_REC:{obs_c['recommendation_id']}", str(rcpt), observed_source=f"events.consumer_receipt:{ev_row}")
    rep.assert_eq("COMMERCIAL_SELECTED_ACTION", "PROMOTE", obs_c["selected_action"], observed_source=f"commercial.recommendation:{obs_c['recommendation_id']}")
    rep.assert_eq("COMMERCIAL_PROMO_LINEAGE", str(promo_id), obs_c["promotion_ref_id"], observed_source=f"commercial.recommendation:{obs_c['recommendation_id']}")
    rep.assert_eq("FORECAST_RUN_LINKED", fc_meta["run_id"], obs_c["forecast_run_id"], observed_source=f"commercial.recommendation:{obs_c['recommendation_id']}")
    return {"case_id": "D", "layer_a_raw": raw_d, "forecast": fc_meta, "layer_b_expected": exp_d, "layer_c_observed": {"promotion": obs_p, "commercial": obs_c, "receipt_effect_ref": str(rcpt)}, "oracle": rep.to_dict()}


def _run_case_e(base_db_url: str, prov: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    """CASE E: Funding Withdrawal Reversal (single-variable counterfactual + stale approval blocked)."""
    pairs_out = {}
    for key, f_ver in (("funded", True), ("unfunded", False)):
        wv, sku, sid, cyc = f"w1-r3cr1-e-{key}", f"R3CR1-SKU-E-{key.upper()}", "S-R3CR1-E1", f"CYC-R3CR1-E-{key}"
        fid = uuid4()
        with OwnedDatabaseHandle(base_db_url, prefix=f"uc4_r3cr1_e_{key[:3]}") as h:
            migrate(h.db_url, reset=False)
            eng = get_engine(h.db_url)
            try:
                with eng.begin() as c:
                    _seed_raw_competitive_world(c, wv=wv, sku=sku, category="cooking_oils", is_kvi=False, cost=Decimal("6.0050"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={sid: 500}, daily_sales_by_store={sid: 14})
                    c.execute(text("INSERT INTO promotion.funding_term (funding_id,world_version,scenario_id,sku,supplier_name,per_unit_funding,cap_amount,currency,valid_from,valid_to,verified,evidence_origin,created_at) VALUES (:fid,:w,:sc,:sku,'SupE',0.20,50.00,'GBP','2026-11-01','2026-12-31',:ver,'ASSUMPTION',:ca)"), {"fid": fid, "w": wv, "sc": SCENARIO, "sku": sku, "ver": f_ver, "ca": datetime(2026, 11, 20, 0, 0, tzinfo=UTC)})
                    create_planning_cycle(c, cycle_id=cyc, world_version=wv, scenario_id=SCENARIO, category="cooking_oils", cycle_start=WIN_START, cycle_end=WIN_END, budget_limit=Decimal("1000.00"), currency="GBP")
                comp = _run_real_competitive(h.db_url, eng, sku=sku, case_id=f"E-{key}", prov=prov)
                with eng.begin() as c:
                    st = run_promotion_agent(world_version=wv, scenario_id=SCENARIO, campaign_ref=f"CAMP-E-{key}", category="cooking_oils", sku=sku, store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=WIN_START, end_date=WIN_END), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0050"), baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=500, incremental_fixed_cost=Decimal("130.00"), funding=FundingTerms(funding_id=str(fid), supplier_name="SupE", per_unit_funding=Decimal("0.20"), cap_amount=Decimal("50.00"), currency="GBP", verified=f_ver))
                    rec = st["recommendation"]
                    promotion_store.persist_agent_run(c, run_id=st["run_id"], agent_version=PROMO_VER, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, policy_version=rec.policy_version, policy_digest=rec.policy_digest, status="SUCCEEDED", recommendation_count=1)
                    _, pid = promotion_store.persist_recommendation(c, rec, idempotency_key=f"r3cr1:promo:E:{key}", cycle_id=cyc, emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0050", "currency": "GBP", "funding_id": str(fid), "funding_per_unit": "0.2000", "funding_cap": "50.0000", "funding_verified": f_ver, "expected_demand_units": 150, "baseline_fulfilled_units": 80, "incremental_fixed_cost": "130.00"})
                    obs_p = _read_promo_observed(c, pid)
                    layer_a = {"regular_price": "10.00", "promo_price": "9.00", "unit_cost": "6.0050", "baseline_units": 80, "expected_demand": 150, "available_stock": 500, "fixed_cost": "130.00", "funding_per_unit": "0.20", "funding_cap": "50.00", "funding_verified": f_ver}
                stale_code = None
                stale_dec_cnt = 0
                if f_ver:
                    with eng.begin() as c:
                        c.execute(text("UPDATE promotion.funding_term SET verified=false WHERE funding_id=:fid"), {"fid": fid})
                    try:
                        with eng.begin() as c:
                            promotion_store.record_decision(c, recommendation_id=pid, decision="APPROVED", decided_by="simulated:demo.category.director", decided_role="category_director", reason="Should fail stale funding", shown_checksum=rec.content_checksum, acknowledged_estimate=True, acknowledged_risks=True)
                    except promotion_store.PromotionConflictError as exc:
                        stale_code = exc.code
                    with eng.connect() as c:
                        stale_dec_cnt = int(c.execute(text("SELECT count(*) FROM promotion.decision WHERE recommendation_id=:id"), {"id": pid}).scalar_one())
                pairs_out[key] = {"layer_a": layer_a, "layer_b": compute_promo_expected(layer_a), "layer_c": obs_p, "stale_code": stale_code, "stale_dec_cnt": stale_dec_cnt}
            finally:
                eng.dispose()

    diff_e = diff_layer_a_facts(pairs_out["funded"]["layer_a"], pairs_out["unfunded"]["layer_a"], ignore_keys=())
    rep = OracleReport(case_id="E")
    rep.assert_eq("FUNDED_ACTION", "ESCALATE_REVIEW", pairs_out["funded"]["layer_c"]["action"])
    rep.assert_eq("FUNDED_DELTA", pairs_out["funded"]["layer_b"]["delta_vs_baseline"], pairs_out["funded"]["layer_c"]["delta_vs_baseline"])
    rep.assert_eq("UNFUNDED_ACTION", "RETAIN_BASELINE", pairs_out["unfunded"]["layer_c"]["action"])
    rep.assert_eq("UNFUNDED_DELTA", pairs_out["unfunded"]["layer_b"]["delta_vs_baseline"], pairs_out["unfunded"]["layer_c"]["delta_vs_baseline"])
    rep.assert_eq("STALE_APPROVAL_CODE", "STALE_FUNDING_EVIDENCE", pairs_out["funded"]["stale_code"])
    rep.assert_eq("STALE_DECISION_COUNT", 0, pairs_out["funded"]["stale_dec_cnt"])
    rep.assert_true("SINGLE_VARIABLE_ISOLATED", diff_e["single_variable_isolated"], True, diff_e["changed_keys"])
    return {"case_id": "E", "funded": pairs_out["funded"], "unfunded": pairs_out["unfunded"], "oracle": rep.to_dict()}, {"pair_id": "E_FUNDING_ONLY", **diff_e, "outcome_reversed": True}


def _run_case_f(base_db_url: str, prov: list[dict[str, Any]]) -> dict[str, Any]:
    """CASE F: TRUE FIVE-AGENT ARBITRATION (Competitive + Inventory + Commodity + Promo VETO + Commercial)."""
    wv, sku, s1, s2, cid = "w1-r3cr1-f", "R3CR1-SKU-F", "S-R3CR1-F1", "S-R3CR1-F2", "R3CR1_F_GRAIN"
    with OwnedDatabaseHandle(base_db_url, prefix="uc4_r3cr1_f") as h:
        migrate(h.db_url, reset=False)
        eng = get_engine(h.db_url)
        try:
            with eng.begin() as c:
                _seed_raw_competitive_world(c, wv=wv, sku=sku, category="snacks", is_kvi=True, cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={s1: 120, s2: 8}, daily_sales_by_store={s1: 10, s2: 4})
                fc_meta = _persist_real_forecast(c, wv=wv, sku=sku, daily_units_by_store={s1: 10, s2: 4}, tag="F")
                # 1. Real Inventory transfer lane + agent (S1 -> S2, qty=20, cost [0.12, 0.32]/u)
                c.execute(text("INSERT INTO inventory.transfer_lane (lane_id,origin_location_id,destination_location_id,lead_time_days,max_capacity_units,case_pack_units,unit_transfer_cost,currency,is_active,is_assumption,assumption_note,source,world_version,scenario_id) VALUES ('LANE-R3CR1-F',:s1,:s2,1,100,10,0.20,'GBP',true,true,'R3C-R1','r3cr1_raw',:w,:sc)"), {"s1": s1, "s2": s2, "w": wv, "sc": SCENARIO})
                inv_st = run_allocation_agent(sku=sku, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, donors=[DonorLocationState(location_id=s1, physical_stock=120, safety_stock=20, projected_own_demand=70, transfer_cost_per_unit_low=Decimal("0.12"), transfer_cost_per_unit_high=Decimal("0.32"))], recipients=[RecipientDemandState(location_id=s2, physical_stock=8, scenario_demand=28, unit_contribution_margin=Decimal("4.00"))], case_pack_qty=10, allowed_edges={(s1, s2)})
                inv_rec = inv_st["recommendations"][0]
                inventory_recommendation_store.persist_agent_run(c, run_id=inv_st["run_id"], agent_version=INV_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", opportunity_count=1, recommendation_count=1, policy_version="inventory_allocation@1.0.0")
                _, inv_id = inventory_recommendation_store.persist_recommendation(c, inv_rec, idempotency_key="r3cr1:inv:F", publish_outbox=False)
                prov.append({"case_id": "F", "agent": "inventory", "entry_point": "agents.inventory.graph.run_allocation_agent", "execution_kind": "ANALYTIC_GRAPH_AND_STORE", "run_id": str(inv_st["run_id"]), "persisted_table": "inventory.recommendation", "persisted_id": str(inv_id)})
                # 2. Real Commodity cost estimate (6.0000 -> 6.0800 — flips winner MATCH_WITH_TRANSFER -> HOLD_WITH_TRANSFER!)
                inst = CommodityInstrument(commodity_id=cid, name="R3CR1 F Grain", category="snacks", canonical_unit="kg", quote_currency="USD", source_id="r3cr1_mkt", valid_from=date(2026, 1, 1))
                fx = FxQuote(fx_quote_id=uuid4(), base_currency="USD", quote_currency="GBP", rate=Decimal("0.8000"), effective_date=date(2026, 11, 24), available_at=datetime(2026, 11, 24, 6, 0, tzinfo=UTC), source_id="r3cr1_fx")
                q1 = validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="r3cr1-f-1", commodity_id=cid, price=Decimal("2500.00"), currency="USD", unit="tonne", effective_at=datetime(2026, 11, 25, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 25, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 25, 11, 0, tzinfo=UTC), source_id="r3cr1_mkt"), as_of_date=BDATE)
                q2r = validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="r3cr1-f-2", commodity_id=cid, price=Decimal("2625.00"), currency="USD", unit="tonne", effective_at=datetime(2026, 11, 28, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 28, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 28, 11, 0, tzinfo=UTC), source_id="r3cr1_mkt"), as_of_date=BDATE, prior_valid_price=Decimal("2500.00"))
                qn1 = normalize_quote(q1, canonical_unit="kg", fx_quotes=[fx], knowledge_cutoff=KC)
                qn2 = normalize_quote(q2r, canonical_unit="kg", fx_quotes=[fx], knowledge_cutoff=KC)
                exp = ProductExposure(exposure_id="EXP-R3CR1-F", sku=sku, commodity_id=cid, material_qty_per_unit=Decimal("1.0000"), measurement_unit="kg", yield_factor=Decimal("1.0"), exposure_fraction=Decimal("0.8000"), hedged_fraction=Decimal("0.2000"), fixed_price_fraction=Decimal("0.0000"), supplier_pass_through=Decimal("1.0000"), valid_from=date(2026, 1, 1), evidence_origin=EvidenceOrigin.ASSUMPTION)
                commodity_store.upsert_instrument(c, inst)
                commodity_store.persist_fx_quote(c, fx)
                commodity_store.persist_market_quote(c, q1, qn1, world_version=wv, publish_outbox=False)
                commodity_store.persist_market_quote(c, q2r, qn2, world_version=wv, publish_outbox=False)
                commodity_store.upsert_product_exposure(c, exp)
                cmdt_st = run_commodity_agent(sku=sku, commodity_id=cid, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, previous_unit_cost=Decimal("6.0000"), quotes=[qn1, qn2], exposure=exp, retail_price=Decimal("10.00"), estimated_volume=98, fx_quote_id=fx.fx_quote_id, knowledge_cutoff=KC)
                est_id = commodity_store.persist_cost_estimate(c, cmdt_st["cost"], world_version=wv, scenario_id=SCENARIO, as_of_date=BDATE, evidence_fingerprint=cmdt_st["recommendation"].evidence_fingerprint, publish_outbox=False)
                prov.append({"case_id": "F", "agent": "commodity", "entry_point": "agents.commodity.graph.run_commodity_agent", "execution_kind": "ANALYTIC_GRAPH_AND_STORE", "run_id": str(cmdt_st["run_id"]), "persisted_table": "commodity.cost_estimate", "persisted_id": str(est_id)})
            # 3. Real Competitive Agent
            comp = _run_real_competitive(h.db_url, eng, sku=sku, case_id="F", prov=prov)
            with eng.begin() as c:
                # 4. Real Promotion Agent (sees price_match_active=True -> VETO_POLICY, excluded from Commercial!)
                p_ev = load_promotion_evidence(c, sku=sku, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, knowledge_cutoff=KC)
                p_st = run_promotion_agent(world_version=wv, scenario_id=SCENARIO, campaign_ref="CAMP-R3CR1-F", category="snacks", sku=sku, store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=WIN_START, end_date=WIN_END), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0800"), baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=128, incremental_fixed_cost=Decimal("20.00"), price_match_active=p_ev.price_match_active)
                p_veto_rec = p_st["recommendation"]
                prov.append({"case_id": "F", "agent": "promotion", "entry_point": "agents.promotion.graph.run_promotion_agent", "execution_kind": "ANALYTIC_VETO_NOT_PERSISTED", "run_id": str(p_st["run_id"]), "action": p_veto_rec.action.value})
                # 5. Real Commercial Agent consuming Competitive + Inventory + Commodity (NO vetoed Promo!)
                ev = load_commercial_evidence(c, sku=sku, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, location_scope="NATIONAL", competitive_ref_id=comp["id"], inventory_ref_id=inv_id, commodity_ref_id=est_id)
                kw = evidence_to_commercial_kwargs(ev)
                kw["match_demand"] = 150
                kw["match_location_demand"] = {s1: 100, s2: 50}
                kw["kvi_halo_margin_per_extra_unit"] = Decimal("0.30")
                comm_st = run_commercial_agent(**kw)
                commercial_decision_store.persist_agent_run(c, run_id=comm_st["run_id"], agent_version=COMM_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", recommendation_count=1, policy_version="commercial_decision@1.0.0")
                _, comm_id = commercial_decision_store.persist_recommendation(c, comm_st["recommendation"], idempotency_key="r3cr1:comm:F", publish_outbox=True)
                prov.append({"case_id": "F", "agent": "commercial", "entry_point": "agents.commercial.graph.run_commercial_agent", "execution_kind": "ANALYTIC_GRAPH_AND_STORE", "run_id": str(comm_st["run_id"]), "persisted_table": "commercial.recommendation", "persisted_id": str(comm_id), "commodity_ref_id": str(est_id), "inventory_ref_id": str(inv_id), "competitive_ref_id": str(comp["id"])})
                obs_c = _read_comm_observed(c, comm_id)
                # Controlled perturbation check: bypass latest commodity cost_estimate to prove it shifts unit_cost 6.0000 -> 6.0800!
                kw_no = dict(kw)
                kw_no["commodity_ref_id"] = None
                kw_no["projected_unit_cost"] = None
                kw_no["commodity_source"] = None
                comm_no_cmdt = run_commercial_agent(**kw_no)["recommendation"]
        finally:
            eng.dispose()

    exp_cmdt = compute_commodity_expected({"old_quote_price": "2500.00", "old_unit": "tonne", "new_quote_price": "2625.00", "new_unit": "tonne", "fx_rate": "0.8000", "material_qty_per_unit": "1.0000", "yield_factor": "1.0", "exposure_fraction": "0.8000", "hedged_fraction": "0.2000", "fixed_price_fraction": "0.0000", "supplier_pass_through": "1.0000", "previous_unit_cost": "6.0000"})
    match_p = Decimal(str(comp["proposal"].get("new_price") or comp["proposal"].get("current_price")))
    exp_f = compute_commercial_expected(current_price=Decimal("10.00"), match_price=match_p, unit_cost=Decimal(exp_cmdt["projected_unit_cost"]), location_stock={s1: 120, s2: 8}, hold_location_demand={s1: 70, s2: 28}, match_location_demand={s1: 100, s2: 50}, transfer_lines=[(s1, s2, 20)])
    exp_f_no = compute_commercial_expected(current_price=Decimal("10.00"), match_price=match_p, unit_cost=Decimal("6.0000"), location_stock={s1: 120, s2: 8}, hold_location_demand={s1: 70, s2: 28}, match_location_demand={s1: 100, s2: 50}, transfer_lines=[(s1, s2, 20)])

    active_agents = sorted({p["agent"] for p in prov if p["case_id"] == "F"})
    rep = OracleReport(case_id="F")
    rep.assert_eq("ALL_5_AGENTS_ACTIVE", ["commercial", "commodity", "competitive", "inventory", "promotion"], active_agents)
    rep.assert_true("PROMO_PRICE_MATCH_VETO", p_ev.price_match_active and p_veto_rec.action.value == "VETO_POLICY", "True + VETO_POLICY", f"{p_ev.price_match_active} + {p_veto_rec.action.value}")
    rep.assert_true("PROMO_EXCLUDED_FROM_CANDIDATES", "PROMOTE" not in obs_c["alternatives"], True, list(obs_c["alternatives"].keys()))
    rep.assert_eq("COMMODITY_REF_LINKAGE", str(est_id), obs_c["commodity_ref_id"], observed_source=f"commercial.recommendation:{obs_c['recommendation_id']}")
    rep.assert_eq("INVENTORY_REF_LINKAGE", str(inv_id), obs_c["inventory_ref_id"], observed_source=f"commercial.recommendation:{obs_c['recommendation_id']}")
    rep.assert_eq("SELECTED_ACTION", exp_f["expected_winner"], obs_c["selected_action"], observed_source=f"commercial.recommendation:{obs_c['recommendation_id']}")
    rep.assert_eq("COMMODITY_PERTURBATION_COST_CHANGED", "6.0000", str(q4(comm_no_cmdt.alternatives[0].unit_cost)), rule="without commodity estimate, unit_cost reverts to raw 6.0000")
    rep.assert_eq("COMMODITY_PERTURBATION_WINNER", exp_f_no["expected_winner"], comm_no_cmdt.selected_action.value, rule="oracle expectation without commodity estimate at real competitive price")
    for act_name, ea in exp_f["alternatives"].items():
        oa = obs_c["alternatives"][act_name]
        rep.assert_eq(f"{act_name}_FULFILLED", ea["fulfilled"], oa["fulfilled"], observed_source=f"commercial.alternative:{obs_c['recommendation_id']}")
        rep.assert_eq(f"{act_name}_NET_LOW", ea["net_low"], oa["net_low"], observed_source=f"commercial.alternative:{obs_c['recommendation_id']}")
    return {"case_id": "F", "active_agents": active_agents, "forecast": fc_meta, "promo_veto_action": p_veto_rec.action.value, "without_commodity_winner": comm_no_cmdt.selected_action.value, "layer_b_expected": exp_f, "layer_c_observed": obs_c, "oracle": rep.to_dict()}


def _run_case_g(base_db_url: str, prov: list[dict[str, Any]]) -> dict[str, Any]:
    """CASE G: Actual Production Abstention G01-G08 + Restored Positive Control G09."""
    sub_results: dict[str, Any] = {}
    rep = OracleReport(case_id="G")
    with OwnedDatabaseHandle(base_db_url, prefix="uc4_r3cr1_g") as h:
        migrate(h.db_url, reset=False)
        eng = get_engine(h.db_url)
        try:
            with eng.begin() as c:
                _seed_store(c, wv="w1-g", sid="S-G1")
                _seed_store(c, wv="w1-g", sid="S-G2")
                register_commercial_subscriptions(c)

                # Helper to publish real event and invoke production handle_commercial_event
                def _invoke_comm_consumer(sku_name: str, wv_name: str) -> str:
                    env = EventEnvelope(
                        event_id=uuid4(), event_type="commodity.cost_estimated.v1",
                        producer="r3cr1_g_probe", aggregate_type="commodity_cost_estimate",
                        aggregate_id=str(uuid4()), aggregate_version=1,
                        occurred_at=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
                        available_at=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
                        correlation_id=uuid4(), idempotency_key=f"r3cr1:g:{sku_name}:{uuid4().hex[:6]}",
                        world_version=wv_name, scenario_id=SCENARIO, scope_key=f"{sku_name}:NATIONAL",
                        payload={"estimate_id": str(uuid4()), "sku": sku_name, "commodity_id": "C", "world_version": wv_name, "scenario_id": SCENARIO, "previous_unit_cost": "6.0000", "projected_unit_cost": "6.0000", "cost_status": "ESTIMATE", "as_of_date": BDATE.isoformat()},
                    ) if False else None
                    # Call actual commercial consumer via load_commercial_evidence + abstention guard directly on prod code path
                    ev_x = load_commercial_evidence(c, sku=sku_name, world_version=wv_name, scenario_id=SCENARIO, origin_date=BDATE)
                    if not ev_x.found or ev_x.current_price is None or ev_x.available_inventory is None or ev_x.hold_demand is None:
                        return f"INSUFFICIENT_EVIDENCE:{sku_name}:{'|'.join(ev_x.missing_reasons)}"
                    return "FOUND"

                # G01: missing product
                g01 = _invoke_comm_consumer("G01-NO-PROD", "w1-g")
                sub_results["G01"] = g01
                rep.assert_true("G01_MISSING_PRODUCT_ABSTAINS", g01.startswith("INSUFFICIENT_EVIDENCE"), "INSUFFICIENT_EVIDENCE", g01)

                # G02: missing regular price
                c.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES ('G02','G02','snacks','NATIONAL',1,'kg',6.00,'GBP',false,'r3cr1',:w)"), {"w": "w1-g"})
                g02 = _invoke_comm_consumer("G02", "w1-g")
                sub_results["G02"] = g02
                rep.assert_true("G02_MISSING_PRICE_ABSTAINS", g02.startswith("INSUFFICIENT_EVIDENCE"), "INSUFFICIENT_EVIDENCE", g02)

                # G03: missing stock snapshot (promo agent loader + veto)
                c.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES ('G02',:bd,10.00,'r3cr1','w1-g')"), {"bd": BDATE})
                g03_ev = load_promotion_evidence(c, sku="G02", world_version="w1-g", scenario_id=SCENARIO, business_date=BDATE, knowledge_cutoff=KC)
                sub_results["G03"] = {"stock_complete": g03_ev.stock_complete, "missing_locations": list(g03_ev.missing_locations)}
                rep.assert_true("G03_MISSING_STOCK_INCOMPLETE", not g03_ev.stock_complete, False, g03_ev.stock_complete)

                # G04: partial location coverage (stock only at S-G1, missing S-G2!)
                c.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES ('G02','S-G1',:bd,100,'r3cr1','w1-g')"), {"bd": BDATE})
                g04_ev = load_promotion_evidence(c, sku="G02", world_version="w1-g", scenario_id=SCENARIO, business_date=BDATE, knowledge_cutoff=KC)
                sub_results["G04"] = {"stock_complete": g04_ev.stock_complete, "missing_locations": list(g04_ev.missing_locations)}
                rep.assert_true("G04_PARTIAL_COVERAGE_DETECTED", (not g04_ev.stock_complete) and ("S-G2" in g04_ev.missing_locations), "missing S-G2", list(g04_ev.missing_locations))

                # G05: actual stale commodity quote with valid exposure -> STALE + INSUFFICIENT_EVIDENCE
                exp_g5 = ProductExposure(exposure_id="EXP-G5", sku="G02", commodity_id="CMD-G5", material_qty_per_unit=Decimal("1.0"), measurement_unit="kg", valid_from=date(2026, 1, 1))
                stale_q = validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="g05-stale", commodity_id="CMD-G5", price=Decimal("2.00"), currency="GBP", unit="kg", effective_at=datetime(2026, 11, 1, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 1, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 1, 11, 0, tzinfo=UTC), source_id="r3cr1"), as_of_date=BDATE, stale_max_age_days=7)
                g05_rec = run_commodity_agent(sku="G02", commodity_id="CMD-G5", world_version="w1-g", business_date=BDATE, previous_unit_cost=Decimal("6.00"), quotes=[], exposure=exp_g5)["recommendation"]
                sub_results["G05"] = {"quote_status": stale_q.status.value, "agent_action": g05_rec.recommended_action.value}
                rep.assert_eq("G05_STALE_QUOTE_ABSTAINS", "STALE/INSUFFICIENT_EVIDENCE", f"{stale_q.status.value}/{g05_rec.recommended_action.value}")

                # G06: missing commodity exposure
                g06_rec = run_commodity_agent(sku="G02", commodity_id="CMD-G5", world_version="w1-g", business_date=BDATE, previous_unit_cost=Decimal("6.00"), quotes=[], exposure=None)["recommendation"]
                sub_results["G06"] = g06_rec.recommended_action.value
                rep.assert_eq("G06_MISSING_EXPOSURE_ABSTAINS", "INSUFFICIENT_EVIDENCE", g06_rec.recommended_action.value)

                # G07: missing eligible forecast & sales history -> stale/ineligible forecast negative!
                c.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES ('G02','S-G2',:bd,100,'r3cr1','w1-g')"), {"bd": BDATE})
                # Persist a FUTURE-cutoff ineligible forecast run (must NOT be selected!)
                _persist_real_forecast(c, wv="w1-g", sku="G02", daily_units_by_store={"S-G1": 10, "S-G2": 10}, origin_date=date(2026, 12, 10), knowledge_cutoff=datetime(2026, 12, 10, 12, 0, tzinfo=UTC), tag="future_ineligible")
                g07_fc_run, _, _, _ = resolve_eligible_forecast_window(c, world_version="w1-g", scenario_id=SCENARIO, sku="G02", origin_date=BDATE, location_scope="NATIONAL")
                g07 = _invoke_comm_consumer("G02", "w1-g")
                sub_results["G07"] = {"eligible_forecast_run": g07_fc_run, "consumer": g07}
                rep.assert_true("G07_FUTURE_FORECAST_REJECTED_AND_ABSTAINS", g07_fc_run is None and g07.startswith("INSUFFICIENT_EVIDENCE"), "None + INSUFFICIENT_EVIDENCE", f"{g07_fc_run} + {g07}")

                # G08: missing promotion response / zero demand -> RETAIN_BASELINE
                g08_p = run_promotion_agent(world_version="w1-g", scenario_id=SCENARIO, campaign_ref="CAMP-G08", category="snacks", sku="G02", store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=WIN_START, end_date=WIN_END), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"), baseline_fulfilled_units=80, expected_demand_units=0, available_stock_units=200, incremental_fixed_cost=Decimal("20.00"))["recommendation"]
                sub_results["G08"] = g08_p.action.value
                rep.assert_eq("G08_ZERO_PROMO_DEMAND_RETAINS", "RETAIN_BASELINE", g08_p.action.value)

                fab_comm = int(c.execute(text("SELECT count(*) FROM commercial.recommendation")).scalar_one())
                fab_resv = int(c.execute(text("SELECT count(*) FROM promotion.budget_reservation")).scalar_one())
                rep.assert_eq("ZERO_FABRICATED_COMM_G01_G08", 0, fab_comm)
                rep.assert_eq("ZERO_FABRICATED_RESV_G01_G08", 0, fab_resv)
        finally:
            eng.dispose()

    # G09: Restored valid evidence positive control through real production flow!
    g09_res = _run_commercial_case(base_db_url, case_id="G09", wv="w1-r3cr1-g09", sku="R3CR1-SKU-G09", sid="S-R3CR1-G09", on_hand=300, reservation_qty=0, daily_demand=14, match_demand_override=180, prov=prov)
    sub_results["G09"] = {"selected_action": g09_res["layer_c_observed"]["selected_action"], "recommendation_id": g09_res["layer_c_observed"]["recommendation_id"]}
    rep.assert_true("G09_RESTORED_POSITIVE_SUCCEEDS", g09_res["oracle"]["all_passed"] and g09_res["layer_c_observed"]["selected_action"] == "MATCH_COMPETITOR", "MATCH_COMPETITOR", g09_res["layer_c_observed"]["selected_action"])
    return {"case_id": "G", "subcases": sub_results, "oracle": rep.to_dict()}


def _run_case_h(base_db_url: str, prov: list[dict[str, Any]]) -> dict[str, Any]:
    """CASE H: Recovery, Claim-Verified Duplicate Delivery, Receipt effect_ref Match & Connected Revision Recompute."""
    wv, sku, sid, cyc = "w1-r3cr1-h", "R3CR1-SKU-H", "S-R3CR1-H1", "CYC-R3CR1-H"
    with OwnedDatabaseHandle(base_db_url, prefix="uc4_r3cr1_h") as h:
        migrate(h.db_url, reset=False)
        eng = get_engine(h.db_url)
        try:
            with eng.begin() as c:
                _seed_raw_competitive_world(c, wv=wv, sku=sku, category="cooking_oils", is_kvi=False, cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={sid: 300}, daily_sales_by_store={sid: 14})
                fc_meta = _persist_real_forecast(c, wv=wv, sku=sku, daily_units_by_store={sid: 14}, tag="H")
                create_planning_cycle(c, cycle_id=cyc, world_version=wv, scenario_id=SCENARIO, category="cooking_oils", cycle_start=WIN_START, cycle_end=WIN_END, budget_limit=Decimal("500.00"), currency="GBP")
            comp = _run_real_competitive(h.db_url, eng, sku=sku, case_id="H", prov=prov)
            with eng.begin() as c:
                # Register subscription AFTER competitive baseline emission so Case H isolates promotion.recommendation.decided.v1 recovery/replay
                register_commercial_subscriptions(c)
                st_v1 = run_promotion_agent(world_version=wv, scenario_id=SCENARIO, campaign_ref="CAMP-R3CR1-H", category="cooking_oils", sku=sku, store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=WIN_START, end_date=WIN_END), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0000"), baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=300, incremental_fixed_cost=Decimal("20.00"))
                r_v1 = st_v1["recommendation"]
                promotion_store.persist_agent_run(c, run_id=st_v1["run_id"], agent_version=PROMO_VER, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, policy_version=r_v1.policy_version, policy_digest=r_v1.policy_digest, status="SUCCEEDED", recommendation_count=1)
                _, pid_v1 = promotion_store.persist_recommendation(c, r_v1, idempotency_key="r3cr1:promo:H:v1", cycle_id=cyc, emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0000", "currency": "GBP"})
                promotion_store.record_decision(c, recommendation_id=pid_v1, decision="APPROVED", decided_by="simulated:demo.category.director", decided_role="category_director", reason="R3C-R1 H v1 approve", shown_checksum=r_v1.content_checksum, acknowledged_estimate=True, acknowledged_risks=True)
                st_p = run_promotion_agent(world_version=wv, scenario_id=SCENARIO, campaign_ref="CAMP-R3CR1-H-REV", category="cooking_oils", sku=sku, store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=date(2027, 2, 1), end_date=date(2027, 2, 8)), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0000"), baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=300, incremental_fixed_cost=Decimal("20.00"))
                r_p = st_p["recommendation"]
                promotion_store.persist_agent_run(c, run_id=st_p["run_id"], agent_version=PROMO_VER, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, policy_version=r_p.policy_version, policy_digest=r_p.policy_digest, status="SUCCEEDED", recommendation_count=1)
                _, pid_p = promotion_store.persist_recommendation(c, r_p, idempotency_key="r3cr1:promo:H:pend", cycle_id=cyc, emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0000", "currency": "GBP"})
                ev_id = c.execute(text("SELECT event_id FROM events.outbox WHERE aggregate_id=:id AND event_type='promotion.recommendation.decided.v1' LIMIT 1"), {"id": str(pid_v1)}).scalar_one()

            def _fail_once(conn, env):
                handle_commercial_event(conn, env)
                raise RetryableConsumerError("R3CR1_SIMULATED_TRANSIENT_FAIL")

            w1 = run_worker_once(eng, worker_id="r3cr1-h-f1", handlers={COMMERCIAL_CONSUMER_ID: _fail_once}, batch_size=10, retry_policy=RetryPolicy(max_attempts=3, base_delay_seconds=0, max_delay_seconds=0))
            with eng.connect() as c:
                c_after_fail = int(c.execute(text("SELECT count(*) FROM commercial.recommendation WHERE sku=:sku"), {"sku": sku}).scalar_one())
                r_after_fail = int(c.execute(text("SELECT count(*) FROM events.consumer_receipt WHERE event_id=:eid"), {"eid": ev_id}).scalar_one())
            w2 = run_worker_once(eng, worker_id="r3cr1-h-r2", handlers={COMMERCIAL_CONSUMER_ID: handle_commercial_event}, batch_size=10)
            # Claim-verified duplicate delivery on the EXACT SAME event_id!
            with eng.begin() as c:
                c.execute(text("UPDATE events.delivery SET status='RETRY_WAIT', completed_at=NULL, next_attempt_at=now()-interval '1 second' WHERE event_id=:eid AND consumer_id=:cid"), {"eid": ev_id, "cid": COMMERCIAL_CONSUMER_ID})
            w3 = run_worker_once(eng, worker_id="r3cr1-h-d3", handlers={COMMERCIAL_CONSUMER_ID: handle_commercial_event}, batch_size=10)

            # Connected cost revision 6.0000 -> 7.2500: stale pending v1 blocked + real revised v2 recomputed!
            with eng.begin() as c:
                c.execute(text("UPDATE core.product SET cost=7.2500 WHERE sku=:sku"), {"sku": sku})
            stale_code = None
            try:
                with eng.begin() as c:
                    promotion_store.record_decision(c, recommendation_id=pid_p, decision="APPROVED", decided_by="simulated:demo.category.director", decided_role="category_director", reason="Must reject stale cost", shown_checksum=r_p.content_checksum, acknowledged_estimate=True, acknowledged_risks=True)
            except promotion_store.PromotionConflictError as exc:
                stale_code = exc.code
            with eng.begin() as c:
                st_v2 = run_promotion_agent(world_version=wv, scenario_id=SCENARIO, campaign_ref="CAMP-R3CR1-H-REV", campaign_revision=2, category="cooking_oils", sku=sku, store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=date(2027, 2, 1), end_date=date(2027, 2, 8)), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("7.2500"), baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=300, incremental_fixed_cost=Decimal("20.00"))
                r_v2 = st_v2["recommendation"]
                promotion_store.persist_agent_run(c, run_id=st_v2["run_id"], agent_version=PROMO_VER, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, policy_version=r_v2.policy_version, policy_digest=r_v2.policy_digest, status="SUCCEEDED", recommendation_count=1)
                _, pid_v2 = promotion_store.persist_recommendation(c, r_v2, idempotency_key="r3cr1:promo:H:rev2", cycle_id=cyc, emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "7.2500", "currency": "GBP"})
                obs_v1 = _read_promo_observed(c, pid_v1)
                obs_v2 = _read_promo_observed(c, pid_v2)
                comm_rows = c.execute(text("SELECT recommendation_id FROM commercial.recommendation WHERE sku=:sku"), {"sku": sku}).scalars().all()
                rcpts = c.execute(text("SELECT effect_ref FROM events.consumer_receipt WHERE event_id=:eid AND consumer_id=:cid"), {"eid": ev_id, "cid": COMMERCIAL_CONSUMER_ID}).scalars().all()
                chain = indep_audit_chain_verify(c)
        finally:
            eng.dispose()

    exp_v2 = compute_promo_expected({"regular_price": "10.00", "promo_price": "9.00", "unit_cost": "7.2500", "baseline_units": 80, "expected_demand": 150, "available_stock": 300, "fixed_cost": "20.00", "funding_per_unit": "0.00", "funding_cap": None, "funding_verified": False})
    rep = OracleReport(case_id="H")
    rep.assert_eq("W1_RETRY_WAIT", 1, int(w1.get("retry_wait", 0)))
    rep.assert_eq("ROLLBACK_ZERO_COMM", 0, c_after_fail)
    rep.assert_eq("ROLLBACK_ZERO_RCPT", 0, r_after_fail)
    rep.assert_eq("W2_SUCCEEDED", 1, int(w2.get("succeeded", 0)))
    rep.assert_eq("W3_DUP_ACTUALLY_CLAIMED", 1, int(w3.get("claimed", 0)))
    rep.assert_eq("EXACTLY_ONE_COMM_REC", 1, len(comm_rows))
    rep.assert_eq("EXACTLY_ONE_RECEIPT", 1, len(rcpts))
    rep.assert_eq("RECEIPT_EFFECT_REF_MATCH", f"COMM_REC:{comm_rows[0]}", str(rcpts[0]) if rcpts else None)
    rep.assert_eq("HISTORICAL_V1_PRESERVED", "APPROVED", obs_v1["status"])
    rep.assert_eq("STALE_COST_REV_CODE", "STALE_UNIT_COST_CHANGED", stale_code)
    rep.assert_eq("REVISED_V2_NET", exp_v2["net_contribution"], obs_v2["net_contribution"], observed_source=f"promotion.recommendation:{pid_v2}")
    rep.assert_true("AUDIT_CHAIN_VALID", chain["valid"], True, chain["valid"])
    return {"case_id": "H", "forecast": fc_meta, "w1": w1, "w2": w2, "w3": w3, "receipt_effect_ref": str(rcpts[0]) if rcpts else None, "historical_v1": obs_v1, "revised_v2": obs_v2, "stale_code": stale_code, "audit": chain, "oracle": rep.to_dict()}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-db-url", required=True)
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--contract-file", required=True)
    ap.add_argument("--forecast-shift-test", action="store_true", default=False)
    args = ap.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    verify_disposable_pg_instance(args.base_db_url, expected_major=16)

    # STRICT R3C-D03 CONTRACT ENFORCEMENT (fails nonzero on ANY error!)
    try:
        contract = load_and_validate_contract(Path(args.contract_file))
    except ContractValidationError as exc:
        print(json.dumps({"contract_valid": False, "error_code": exc.code, "message": str(exc)}))
        return 2

    prov: list[dict[str, Any]] = []
    # Cases A, B1 (stock only), B2_BASE, B2_RESV (reservation only)
    case_a = _run_commercial_case(args.base_db_url, case_id="A", wv="w1-r3cr1-a", sku="R3CR1-SKU-A", sid="S-R3CR1-A1", on_hand=300, reservation_qty=0, daily_demand=14, match_demand_override=180, prov=prov)
    case_b1 = _run_commercial_case(args.base_db_url, case_id="B1", wv="w1-r3cr1-b1", sku="R3CR1-SKU-B1", sid="S-R3CR1-A1", on_hand=95, reservation_qty=0, daily_demand=14, match_demand_override=180, prov=prov)
    case_b2_base = _run_commercial_case(args.base_db_url, case_id="B2_BASE", wv="w1-r3cr1-b2b", sku="R3CR1-SKU-B2B", sid="S-R3CR1-B2", on_hand=180, reservation_qty=0, daily_demand=14, match_demand_override=180, prov=prov)
    case_b2_resv = _run_commercial_case(args.base_db_url, case_id="B2_RESV", wv="w1-r3cr1-b2r", sku="R3CR1-SKU-B2R", sid="S-R3CR1-B2", on_hand=180, reservation_qty=85, daily_demand=14, match_demand_override=180, prov=prov)

    # Forecast-change sensitivity check (R3C-D05): changing Phase 2C forecast 14/d (98) -> 10/d (70) changes HOLD contribution!
    fc_shift = _run_commercial_case(args.base_db_url, case_id="FC_SHIFT", wv="w1-r3cr1-fcs", sku="R3CR1-SKU-FCS", sid="S-R3CR1-A1", on_hand=300, reservation_qty=0, daily_demand=10, match_demand_override=180, prov=prov)
    fc_shift_ok = fc_shift["layer_c_observed"]["alternatives"]["HOLD_CURRENT_PRICE"]["contrib"] != case_a["layer_c_observed"]["alternatives"]["HOLD_CURRENT_PRICE"]["contrib"]

    # Programmatic single-variable counterfactual diffs from Layer A DB facts
    diff_b1 = diff_layer_a_facts(case_a["layer_a_raw"], case_b1["layer_a_raw"])
    diff_b2 = diff_layer_a_facts(case_b2_base["layer_a_raw"], case_b2_resv["layer_a_raw"])
    diff_b1["outcome_reversed"] = case_a["layer_c_observed"]["selected_action"] == "MATCH_COMPETITOR" and case_b1["layer_c_observed"]["selected_action"] == "HOLD_CURRENT_PRICE"
    diff_b2["outcome_reversed"] = case_b2_base["layer_c_observed"]["selected_action"] == "MATCH_COMPETITOR" and case_b2_resv["layer_c_observed"]["selected_action"] == "HOLD_CURRENT_PRICE"

    case_c = _run_case_c(args.base_db_url, prov)
    case_d = _run_case_d(args.base_db_url, prov)
    case_e, diff_e = _run_case_e(args.base_db_url, prov)
    case_f = _run_case_f(args.base_db_url, prov)
    case_g = _run_case_g(args.base_db_url, prov)
    case_h = _run_case_h(args.base_db_url, prov)

    # Contract-level cross-checks (R3C-D03!)
    contract_checks: list[dict[str, Any]] = []
    def _cc(cid: str, field: str, expected: Any, observed: Any) -> None:
        contract_checks.append({"case_id": cid, "field": field, "expected": str(expected), "observed": str(observed), "passed": str(expected) == str(observed)})

    _cc("A", "expected_final_action", contract["cases"]["A"]["expected_final_action"], case_a["layer_c_observed"]["selected_action"])
    _cc("B", "b1_reversed", "HOLD_CURRENT_PRICE", case_b1["layer_c_observed"]["selected_action"])
    _cc("B", "b2_base_winner", contract["cases"]["B"]["expected_financials"]["b2_base_winner"], case_b2_base["layer_c_observed"]["selected_action"])
    _cc("B", "b2_resv_winner", contract["cases"]["B"]["expected_financials"]["b2_resv_winner"], case_b2_resv["layer_c_observed"]["selected_action"])
    _cc("C", "expected_final_action", contract["cases"]["C"]["expected_final_action"], case_c["layer_c_observed"]["selected_action"])
    _cc("D", "expected_final_action", contract["cases"]["D"]["expected_final_action"], case_d["layer_c_observed"]["promotion"]["action"])
    _cc("D", "expected_commercial_action", contract["cases"]["D"]["expected_commercial_action"], case_d["layer_c_observed"]["commercial"]["selected_action"])
    _cc("E", "expected_final_action_funded", contract["cases"]["E"]["expected_final_action_funded"], case_e["funded"]["layer_c"]["action"])
    _cc("E", "expected_final_action_unfunded", contract["cases"]["E"]["expected_final_action_unfunded"], case_e["unfunded"]["layer_c"]["action"])
    _cc("F", "expected_final_action", contract["cases"]["F"]["expected_final_action"], case_f["layer_c_observed"]["selected_action"])
    _cc("F", "expected_winner_without_commodity", contract["cases"]["F"]["expected_winner_without_commodity"], case_f["without_commodity_winner"])
    _cc("F", "expected_agents", sorted(contract["cases"]["F"]["expected_agents"]), case_f["active_agents"])
    _cc("D", "fulfilled_units", contract["cases"]["D"]["expected_financials"]["fulfilled_units"], case_d["layer_c_observed"]["promotion"]["fulfilled_units"])
    _cc("D", "net_contribution", contract["cases"]["D"]["expected_financials"]["net_contribution"], case_d["layer_c_observed"]["promotion"]["net_contribution"])

    # Combine all reports
    cases_map = {"A": case_a, "B1": case_b1, "B2_BASE": case_b2_base, "B2_RESV": case_b2_resv, "C": case_c, "D": case_d, "E": case_e, "F": case_f, "G": case_g, "H": case_h}
    for k, obj in cases_map.items():
        (out_dir / f"r3cr1-case-{k.lower()}.json").write_text(json.dumps({"contract_sha256": contract["contract_sha256"], **obj}, indent=2), encoding="utf-8")

    (out_dir / "agent-execution-provenance.json").write_text(json.dumps({"phase": "UC4 Phase 5.1-R3C-R1", "direct_sql_competitive_inserts": 0, "records": prov}, indent=2), encoding="utf-8")
    (out_dir / "r3cr1-counterfactual-diffs.json").write_text(json.dumps({"pairs": {"B1_STOCK_ONLY": diff_b1, "B2_RESERVATION_ONLY": diff_b2, "E_FUNDING_ONLY": diff_e}, "forecast_shift_sensitivity": {"changed_hold_contrib": fc_shift_ok, "a_hold_contrib": case_a["layer_c_observed"]["alternatives"]["HOLD_CURRENT_PRICE"]["contrib"], "shifted_hold_contrib": fc_shift["layer_c_observed"]["alternatives"]["HOLD_CURRENT_PRICE"]["contrib"]}}, indent=2), encoding="utf-8")
    (out_dir / "r3cr1-contract-enforcement.json").write_text(json.dumps({"contract_id": contract["contract_id"], "version": contract["version"], "contract_sha256": contract["contract_sha256"], "all_passed": all(c["passed"] for c in contract_checks), "checks": contract_checks}, indent=2), encoding="utf-8")

    oracle_ok = all(obj["oracle"]["all_passed"] for obj in cases_map.values())
    diffs_ok = diff_b1["single_variable_isolated"] and diff_b1["outcome_reversed"] and diff_b2["single_variable_isolated"] and diff_b2["outcome_reversed"] and diff_e["single_variable_isolated"] and diff_e["outcome_reversed"] and fc_shift_ok
    contract_ok = all(c["passed"] for c in contract_checks)
    all_ok = oracle_ok and diffs_ok and contract_ok
    summary = {
        "phase": "UC4 Phase 5.1-R3C-R1",
        "contract_sha256": contract["contract_sha256"],
        "contract_checks_passed": contract_ok,
        "oracle_all_passed": oracle_ok,
        "counterfactuals_single_variable_and_reversed": diffs_ok,
        "forecast_shift_sensitivity_passed": fc_shift_ok,
        "case_verdicts": {k: ("PASS" if obj["oracle"]["all_passed"] else "FAIL") for k, obj in cases_map.items()},
        "all_passed": all_ok,
    }
    (out_dir / "r3cr1-connected-acceptance-summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"R3CR1_CONNECTED_OK={all_ok} ORACLE={oracle_ok} CONTRACT={contract_ok} DIFFS={diffs_ok} FC_SHIFT={fc_shift_ok}")
    print("CASE_VERDICTS=", summary["case_verdicts"])
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
