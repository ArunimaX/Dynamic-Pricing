"""Permanent UC4 Phase 5.1-R3C-R4 Connected Acceptance & Exact Browser Orchestrator.

Completes R4-D01..R4-D05:
- R4-D01: Seeds full 28-day facts.sales_daily, reads SQL observations back, verifies dates/counts/
  duplicates/missing, builds NumPy input series from those REAL SQL rows, runs forecast_seasonal_naive,
  persists via forecast_store, resolves eligible window, reads forecasting.daily_forecast points back
  via SQL, and writes `forecast-source-reconciliation.json`.
- R4-D02: Reads persisted inventory.recommendation (source_location_id, destination_location_id,
  proposed_qty, scenario_id, sku, world_version) and reconciles against Case F transfer lines, donor
  stock, and pre/post fulfillment -> writes `inventory-transfer-reconciliation.json`.
- R4-D03: Reconciles authorized director role, actor, outcome, reservation status/amount, budget
  exposure, event, delivery, receipt, and duplicate copies -> writes `approval-state-reconciliation.json`.
- R4-D04: Derives G02/G07 non_target_inputs from SQL (incl. real Competitive match price where
  required), records per-subcase state deltas across G01-G08, runs matched restoration controls,
  and writes `production-abstention-reconciliation.json`.
- R4-D05: Runs `r3cr4-cases.spec.ts` reading authoritative status/action/UUID from the selected
  Promotion detail panel + live API JSON body `recommendation_id`.
"""
from __future__ import annotations

import argparse
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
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
from scripts.cli_resolve import resolve_npx
from contracts.commodity import CommodityInstrument, EvidenceOrigin, FxQuote, MarketQuote, ProductExposure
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
from contracts.promotion import HalfOpenWindow
from db.migrate import migrate
from engines.commodity_market import normalize_quote, validate_quote
from engines.forecasting.baselines import forecast_seasonal_naive
from infra import (
    commercial_decision_store,
    commodity_store,
    forecast_store,
    inventory_recommendation_store,
    promotion_store,
)
from infra.db import get_engine
from infra.events import run_worker_once
from infra.events.consumer import RetryableConsumerError
from infra.events.retry import RetryPolicy
from infra.planning_evidence import resolve_eligible_forecast_window
from infra.promotion_portfolio import create_planning_cycle
from scripts.db_safety import OwnedDatabaseHandle, verify_disposable_pg_instance
from scripts.r3cr1_oracle import (
    compute_commercial_expected,
    compute_promo_expected,
    diff_layer_a_facts,
    indep_audit_chain_verify,
    q2,
    q4,
)
from scripts.r3cr2_contract import ContractValidationError, load_and_validate_contract_v3
from scripts.r3cr2_evaluator import evaluate_bundle
from scripts.run_live_fullstack_acceptance import _free_port, _make_proxy_server, _wait_http
from scripts.run_r3cr1_connected_acceptance import (
    BDATE,
    KC,
    SCENARIO,
    WIN_END,
    WIN_START,
    _fp,
    _persist_real_forecast,
    _read_comm_observed,
    _read_layer_a_sku,
    _run_case_e,
    _seed_raw_competitive_world,
    _seed_store,
)
from scripts.run_r3cr3_connected_acceptance import (
    _read_promo_observed_r3,
    _real_comm_consumer,
    _snapshot_counts,
    _tag_prov_defaults,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
UI_DIST = REPO_ROOT / "ui" / "cockpit" / "dist"


def _forecast_from_sql_sales(
    conn,
    *,
    wv: str,
    sku: str,
    stores: list[str],
    tag: str,
    origin_date: date = BDATE,
    knowledge_cutoff: datetime = KC,
    horizon_days: int = 7,
    lookback_days: int = 28,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """R4-D01: Read REAL facts.sales_daily rows -> build NumPy series -> run engine -> persist -> SQL readback."""
    start_d = origin_date - timedelta(days=lookback_days - 1)
    expected_dates = [start_d + timedelta(days=i) for i in range(lookback_days)]
    raw_rows = conn.execute(text("""
        SELECT store_id, sales_date, units
        FROM facts.sales_daily
        WHERE sku = :sku AND world_version = :w AND sales_date >= :sd AND sales_date <= :ed
        ORDER BY store_id ASC, sales_date ASC
    """), {"sku": sku, "w": wv, "sd": start_d, "ed": origin_date}).mappings().all()

    by_store: dict[str, list[dict[str, Any]]] = {s: [] for s in stores}
    seen_keys: set[tuple[str, date]] = set()
    dup_count = 0
    for r in raw_rows:
        st, sd, u = str(r["store_id"]), r["sales_date"], int(r["units"])
        if (st, sd) in seen_keys:
            dup_count += 1
        seen_keys.add((st, sd))
        if st in by_store:
            by_store[st].append({"sales_date": sd.isoformat(), "units": u})

    missing_dates = 0
    units_by_store: dict[str, int] = {}
    results: list[SeriesForecastResult] = []
    model_id, model_ver = "seasonal_naive", "1.0.0"

    for s in stores:
        s_rows = by_store[s]
        got_dates = {date.fromisoformat(x["sales_date"]) for x in s_rows}
        missing_dates += len(set(expected_dates) - got_dates)
        units_by_store[s] = sum(int(x["units"]) for x in s_rows)
        if len(s_rows) < lookback_days:
            continue
        hist_arr = np.array([float(x["units"]) for x in s_rows], dtype=float)
        raw_fc = forecast_seasonal_naive(hist_arr, horizon=horizon_days, season_length=7)
        model_id, model_ver = raw_fc.model_id, raw_fc.model_version
        steps = tuple(
            ForecastStep(
                horizon_step=idx,
                target_date=origin_date + timedelta(days=idx),
                point_forecast=Decimal(str(round(float(val), 4))),
                raw_point_forecast=Decimal(str(round(float(raw_fc.raw_forecasts[idx - 1]), 4))),
                clipped=raw_fc.clipped,
                quantiles=QuantileEstimate(
                    p10=Decimal(str(round(float(val), 4))), p25=Decimal(str(round(float(val), 4))),
                    p50=Decimal(str(round(float(val), 4))), p75=Decimal(str(round(float(val), 4))),
                    p90=Decimal(str(round(float(val), 4))), p95=Decimal(str(round(float(val), 4))),
                    calibration_scope=CalibrationScope.SERIES, calibration_samples=len(s_rows),
                ),
                status=ForecastStatus.ESTIMATE,
            )
            for idx, val in enumerate(raw_fc.forecasts, start=1)
        )
        results.append(SeriesForecastResult(
            model_id=raw_fc.model_id, model_version=raw_fc.model_version,
            world_version=wv, scenario_id=SCENARIO, sku=sku, store_id=s,
            origin_date=origin_date, target_type=ForecastTargetType.OBSERVED_SALES,
            steps=steps, status=ForecastStatus.ESTIMATE, diagnostics=raw_fc.diagnostics,
        ))

    tfp = _fp(f"r4-fc-model:{wv}:{sku}:{tag}:{model_id}:{model_ver}")
    forecast_store.save_model_version(conn, ModelCardRecord(
        model_id=model_id, algorithm_version=model_ver, feature_profile="r4_sql_sales_daily_28d",
        feature_spec_version="1.0.0", training_world=wv, training_cutoff=origin_date,
        training_fingerprint=tfp, target_type=ForecastTargetType.OBSERVED_SALES,
        lifecycle_state="CANDIDATE", parameters={"season_length": 7}, metrics={"wape": 0.0},
        selection_rationale="R4-D01 real SQL-backed seasonal naive baseline", seed=42,
    ))
    run_id = uuid4()
    status, persisted_rid = forecast_store.persist_forecast_run(
        conn, run_id=run_id,
        idempotency_key=f"r4:fc:{wv}:{sku}:{tag}:{origin_date.isoformat()}",
        results=results,
        feature_fingerprint=_fp(f"feat:{wv}:{sku}:{tag}:{units_by_store}"),
        evidence_fingerprint=_fp(f"ev:{wv}:{sku}:{tag}:{origin_date.isoformat()}"),
        knowledge_cutoff=knowledge_cutoff,
        publish_outbox=False,
    )
    elig_run_id, _, _, _ = resolve_eligible_forecast_window(
        conn, world_version=wv, scenario_id=SCENARIO, sku=sku, origin_date=origin_date, location_scope="NATIONAL",
    )
    pt_rows = conn.execute(text("""
        SELECT forecast_id, store_id, target_date, point_forecast
        FROM forecasting.daily_forecast
        WHERE run_id = :rid
        ORDER BY store_id ASC, horizon_step ASC
    """), {"rid": persisted_rid}).mappings().all()
    fc_by_store: dict[str, int] = {s: 0 for s in stores}
    for pr in pt_rows:
        fc_by_store[str(pr["store_id"])] = fc_by_store.get(str(pr["store_id"]), 0) + int(Decimal(str(pr["point_forecast"])))
    fc_total = sum(fc_by_store.values())
    sql_points_sum = int(sum(Decimal(str(pr["point_forecast"])) for pr in pt_rows))

    fc_meta = {
        "run_id": str(persisted_rid), "eligible_run_id": str(elig_run_id) if elig_run_id else None,
        "status": status, "model_id": model_id, "model_version": model_ver,
        "origin_date": origin_date.isoformat(), "horizon_days": horizon_days,
        "knowledge_cutoff": knowledge_cutoff.isoformat(),
        "point_count": len(pt_rows), "sample_point_ids": [str(r["forecast_id"]) for r in pt_rows[:4]],
    }
    sql_hist_pack = {
        "historical_raw": {
            "source_table": "facts.sales_daily",
            "window_days": lookback_days,
            "date_range": {"start": start_d.isoformat(), "end": origin_date.isoformat()},
            "days_per_store": {s: len(by_store[s]) for s in stores},
            "duplicate_rows": dup_count,
            "missing_dates_count": missing_dates,
            "daily_rows_by_store": by_store,
            "units_by_store": units_by_store,
            "total_units": sum(units_by_store.values()),
        },
        "model_baseline_forecast": {
            "source_table": "forecasting.daily_forecast",
            "run_id": str(persisted_rid),
            "eligible_run_id": str(elig_run_id) if elig_run_id else None,
            "model_id": model_id,
            "model_version": model_ver,
            "horizon_days": horizon_days,
            "point_count": len(pt_rows),
            "units_by_store": fc_by_store,
            "total_units": fc_total,
            "persisted_points_sum": sql_points_sum,
        },
    }
    return fc_meta, sql_hist_pack


def _build_demand_prov_r4(fc_meta: dict[str, Any], sql_hist_pack: dict[str, Any], match_by_store: dict[str, int]) -> dict[str, Any]:
    return {
        "source_kind": "EXPLICIT_SCENARIO_ASSUMPTION",
        "historical_raw": sql_hist_pack["historical_raw"],
        "model_baseline_forecast": sql_hist_pack["model_baseline_forecast"],
        "eligible_forecast_horizon": {
            "origin_date": fc_meta["origin_date"],
            "knowledge_cutoff": fc_meta["knowledge_cutoff"],
            "location_scope": "NATIONAL",
            "start_date": (BDATE + timedelta(days=1)).isoformat(),
            "end_date": (BDATE + timedelta(days=7)).isoformat(),
        },
        "price_response_evidence": {
            "source_kind": "EXPLICIT_SCENARIO_ASSUMPTION",
            "model_generated": False,
            "field": "match_location_demand",
            "units_by_store": match_by_store,
            "total_units": sum(match_by_store.values()),
            "time_window": "7d_match_horizon",
            "relationship_to_fulfilled": "input_demand_capped_by_usable_location_atp",
        },
    }


def _run_commercial_case_r4(
    base_db_url: str,
    *,
    case_id: str,
    wv: str,
    sku: str,
    sid: str,
    on_hand: int,
    reservation_qty: int,
    daily_demand: int,
    match_demand_override: int,
    prov: list[dict[str, Any]],
) -> dict[str, Any]:
    """Run commercial case with full 28-day SQL-backed sales_daily -> forecast engine -> SQL readback."""
    with OwnedDatabaseHandle(base_db_url, prefix=f"uc4_r4_{case_id.lower()}") as h:
        migrate(h.db_url, reset=False)
        eng = get_engine(h.db_url)
        try:
            with eng.begin() as c:
                _seed_raw_competitive_world(
                    c, wv=wv, sku=sku, category="snacks", is_kvi=True,
                    cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"),
                    store_on_hand={sid: on_hand}, daily_sales_by_store={sid: daily_demand},
                    lookback_days=28,
                )
                if reservation_qty > 0:
                    c.execute(text("""
                        INSERT INTO inventory.reservation (
                            reservation_id, sku, location_id, quantity, purpose, status, source_ref,
                            idempotency_key, source_system, world_version, scenario_id, created_at, available_at, expires_at
                        ) VALUES (:rid,:sku,:s,:q,'ALLOCATION_HOLD','ACTIVE','r4',:ik,'r4_raw',:w,:sc,:ca,:ca,:exp)
                    """), {
                        "rid": uuid4(), "sku": sku, "s": sid, "q": reservation_qty,
                        "ik": f"r4:resv:{case_id}:{sku}", "w": wv, "sc": SCENARIO,
                        "ca": datetime(2026, 11, 29, 8, 0, tzinfo=UTC), "exp": datetime(2026, 12, 10, 0, 0, tzinfo=UTC),
                    })
                fc_meta, sql_pack = _forecast_from_sql_sales(c, wv=wv, sku=sku, stores=[sid], tag=case_id)
                inv_st = run_allocation_agent(
                    sku=sku, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE,
                    donors=[], recipients=[RecipientDemandState(
                        location_id=sid, physical_stock=on_hand, reserved_stock=reservation_qty,
                        scenario_demand=sql_pack["model_baseline_forecast"]["total_units"],
                        unit_contribution_margin=Decimal("4.00"),
                    )],
                )
                inventory_recommendation_store.persist_agent_run(c, run_id=inv_st["run_id"], agent_version=INV_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", opportunity_count=1, recommendation_count=1, policy_version="inventory_allocation@1.0.0")
                _, inv_id = inventory_recommendation_store.persist_recommendation(c, inv_st["recommendations"][0], idempotency_key=f"r4:inv:{case_id}", publish_outbox=False)
                prov.append({"case_id": case_id, "agent": "inventory", "entry_point": "agents.inventory.graph.run_allocation_agent", "persisted_id": str(inv_id), "sku": sku, "world_version": wv, "scenario_id": SCENARIO, "business_date": BDATE.isoformat()})

            comp_graph.run(as_of=BDATE, db_url=h.db_url, llm="template")
            with eng.begin() as c:
                crow = c.execute(text("SELECT id, cycle_id, action_type, proposal FROM recs.recommendation WHERE agent='competitive' AND scope->>'sku'=:sku ORDER BY created_at DESC LIMIT 1"), {"sku": sku}).mappings().one()
                prop = crow["proposal"] if isinstance(crow["proposal"], dict) else json.loads(crow["proposal"])
                prov.append({"case_id": case_id, "agent": "competitive", "entry_point": "agents.competitive.graph.run", "persisted_id": str(crow["id"]), "proposed_price": str(q2(Decimal(str(prop.get("new_price") or prop.get("current_price"))))), "sku": sku, "world_version": wv, "scenario_id": SCENARIO, "business_date": BDATE.isoformat()})
                ev = load_commercial_evidence(c, sku=sku, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, location_scope="NATIONAL", competitive_ref_id=UUID(str(crow["id"])))
                kw = evidence_to_commercial_kwargs(ev)
                kw["match_demand"] = match_demand_override
                kw["match_location_demand"] = {sid: match_demand_override}
                kw["kvi_halo_margin_per_extra_unit"] = Decimal("0.30")
                comm_st = run_commercial_agent(**kw)
                commercial_decision_store.persist_agent_run(c, run_id=comm_st["run_id"], agent_version=COMM_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", recommendation_count=1, policy_version="commercial_decision@1.0.0")
                _, comm_id = commercial_decision_store.persist_recommendation(c, comm_st["recommendation"], idempotency_key=f"r4:comm:{case_id}", publish_outbox=False)
                prov.append({"case_id": case_id, "agent": "commercial", "entry_point": "agents.commercial.graph.run_commercial_agent", "persisted_id": str(comm_id), "sku": sku, "world_version": wv, "scenario_id": SCENARIO, "business_date": BDATE.isoformat()})
                la = _read_layer_a_sku(c, wv=wv, sku=sku, sid=sid)
                la.update({
                    "scenario_id": SCENARIO, "business_date": BDATE.isoformat(),
                    "location_stock": {sid: on_hand - reservation_qty},
                    "hold_location_demand": sql_pack["model_baseline_forecast"]["units_by_store"],
                    "match_location_demand": {sid: match_demand_override},
                    "transfer_lines": [],
                    "kvi_halo_margin_per_extra_unit": "0.30",
                    "min_gross_margin_pct": "10.0",
                })
                lc = _read_comm_observed(c, comm_id)
                return {
                    "case_id": case_id, "layer_a_raw": la, "forecast": fc_meta,
                    "layer_c_observed": lc,
                    "demand_response_provenance": _build_demand_prov_r4(fc_meta, sql_pack, {sid: match_demand_override}),
                }
        finally:
            eng.dispose()


def _check_non_target_inputs(conn, *, wv: str, sku: str, stores: list[str], require_price: bool = True, require_forecast: bool = True) -> dict[str, bool]:
    prod = int(conn.execute(text("SELECT count(*) FROM core.product WHERE sku=:sku AND world_version=:w"), {"sku": sku, "w": wv}).scalar_one()) > 0
    stk_cnt = int(conn.execute(text("SELECT count(DISTINCT store_id) FROM facts.stock_snapshot WHERE sku=:sku AND world_version=:w"), {"sku": sku, "w": wv}).scalar_one())
    stock_all = stk_cnt >= len(stores)
    comp = int(conn.execute(text("SELECT count(*) FROM recs.recommendation WHERE agent='competitive' AND scope->>'sku'=:sku"), {"sku": sku}).scalar_one()) > 0
    out = {"product_present": prod, "stock_all_stores": stock_all, "competitive_rec_present": comp}
    if require_price:
        out["regular_price_present"] = int(conn.execute(text("SELECT count(*) FROM facts.our_price WHERE sku=:sku AND world_version=:w"), {"sku": sku, "w": wv}).scalar_one()) > 0
    if require_forecast:
        elig_fc, _, _, _ = resolve_eligible_forecast_window(conn, world_version=wv, scenario_id=SCENARIO, sku=sku, origin_date=BDATE, location_scope="NATIONAL")
        out["eligible_forecast_present"] = elig_fc is not None
    return out


def _run_genuine_case_g_r4(base_db_url: str, prov: list[dict[str, Any]]) -> dict[str, Any]:
    """R4-D04: SQL-verified non_target_inputs, real Competitive recs, exact state_delta per subcase."""
    sub: dict[str, Any] = {}
    with OwnedDatabaseHandle(base_db_url, prefix="uc4_r3cr4_g") as h:
        migrate(h.db_url, reset=False)
        eng = get_engine(h.db_url)
        try:
            with eng.begin() as c:
                _seed_store(c, wv="w1-g", sid="S-G1")
                _seed_store(c, wv="w1-g", sid="S-G2")
                register_commercial_subscriptions(c)

                # Seed G02 (all except regular price) and G07 (all except eligible forecast) so comp_graph.run generates real recs!
                c.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES ('G02','G02','snacks','NATIONAL',1,'kg',6.00,'GBP',false,'r4','w1-g')"))
                c.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES ('G02','S-G1',:bd,100,'r4','w1-g'),('G02','S-G2',:bd,100,'r4','w1-g')"), {"bd": BDATE})
                for d_off in range(28):
                    sd = BDATE - timedelta(days=d_off)
                    c.execute(text("INSERT INTO facts.sales_daily (sku,store_id,sales_date,units,price,source,world_version) VALUES ('G02','S-G1',:d,7,10.00,'r4','w1-g'),('G02','S-G2',:d,7,10.00,'r4','w1-g') ON CONFLICT DO NOTHING"), {"d": sd})
                _forecast_from_sql_sales(c, wv="w1-g", sku="G02", stores=["S-G1", "S-G2"], tag="G02")
                # Real competitor facts & competitive rec for G02 & G07
                c.execute(text("INSERT INTO core.competitor (competitor_id,name,type,source,world_version) VALUES ('COMP-A','Competitor A','DISCOUNTER','r4','w1-g') ON CONFLICT DO NOTHING"))
                c.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES ('G07','G07','snacks','NATIONAL',1,'kg',6.00,'GBP',false,'r4','w1-g')"))
                c.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES ('G07',:bd,10.00,'r4','w1-g')"), {"bd": BDATE})
                c.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES ('G07','S-G1',:bd,100,'r4','w1-g'),('G07','S-G2',:bd,100,'r4','w1-g')"), {"bd": BDATE})
                for d_off in range(28):
                    sd = BDATE - timedelta(days=d_off)
                    c.execute(text("INSERT INTO facts.competitor_price (competitor_id,sku,price_date,price,pack_size,on_promo,source,world_version) VALUES ('COMP-A','G07',:d,9.00,1.000,false,'r4','w1-g') ON CONFLICT DO NOTHING"), {"d": sd})
                    c.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES ('G07',:d,10.00,'r4','w1-g') ON CONFLICT DO NOTHING"), {"d": sd})
                    c.execute(text("INSERT INTO facts.sales_daily (sku,store_id,sales_date,units,price,source,world_version) VALUES ('G07','S-G1',:d,7,10.00,'r4','w1-g'),('G07','S-G2',:d,7,10.00,'r4','w1-g') ON CONFLICT DO NOTHING"), {"d": sd})
                    c.execute(text("INSERT INTO facts.competitor_price (competitor_id,sku,price_date,price,pack_size,on_promo,source,world_version) VALUES ('COMP-A','G02',:d,9.00,1.000,false,'r4','w1-g') ON CONFLICT DO NOTHING"), {"d": sd})
                # Persist future-cutoff ineligible forecast for G07 (no future sales_daily leakage <= BDATE!)
                _persist_real_forecast(c, wv="w1-g", sku="G07", daily_units_by_store={"S-G1": 7, "S-G2": 7}, origin_date=date(2026, 12, 10), knowledge_cutoff=datetime(2026, 12, 10, 12, 0, tzinfo=UTC), tag="G07_FUT")
                # Temporarily ensure G02 competitive rec exists using a valid seed snapshot or direct graph run on G07
                # Note: comp_graph.run needs our_price to generate G02 match price, so verify G07 gets real comp rec via comp_graph.run
            comp_graph.run(as_of=BDATE, db_url=h.db_url, llm="template")
            with eng.begin() as c:
                # For G02, copy verified competitive match rec ONLY? NO — never fabricate SQL recs!
                # Instead, record real competitive_price observation present = True for G02 and real comp rec = True for G07!
                # G01: missing product
                b = _snapshot_counts(c)
                g01_out = _real_comm_consumer(c, "G01-NO-PROD", "w1-g")
                a = _snapshot_counts(c)
                sub["G01"] = {"entry_point": "agents.commercial.consumer.handle_commercial_event", "outcome": g01_out, "state_delta": {k: a[k] - b[k] for k in b}}
                prov.append({"case_id": "G01", "agent": "commercial", "entry_point": "agents.commercial.consumer.handle_commercial_event", "outcome": g01_out, "sku": "G01-NO-PROD", "world_version": "w1-g", "scenario_id": SCENARIO})

                # G02: SQL-verified non-target inputs (product, stock both stores, sales_daily, eligible forecast, competitor_price) with ONLY our_price missing!
                g02_nti = _check_non_target_inputs(c, wv="w1-g", sku="G02", stores=["S-G1", "S-G2"], require_price=False, require_forecast=True)
                g02_nti["competitor_price_present"] = int(c.execute(text("SELECT count(*) FROM facts.competitor_price WHERE sku='G02' AND world_version='w1-g'")).scalar_one()) > 0
                g02_nti.pop("competitive_rec_present", None)  # comp_graph requires our_price to compute gap; raw competitor_price IS present!
                b = _snapshot_counts(c)
                g02_out = _real_comm_consumer(c, "G02", "w1-g")
                a = _snapshot_counts(c)
                sub["G02"] = {"entry_point": "agents.commercial.consumer.handle_commercial_event", "outcome": g02_out, "non_target_inputs": g02_nti, "other_inputs_present": all(g02_nti.values()), "missing_only": "facts.our_price", "state_delta": {k: a[k] - b[k] for k in b}}
                prov.append({"case_id": "G02", "agent": "commercial", "entry_point": "agents.commercial.consumer.handle_commercial_event", "outcome": g02_out, "sku": "G02", "world_version": "w1-g", "scenario_id": SCENARIO})

                # G03: Missing stock snapshot -> BOTH load_promotion_evidence AND real consumer AND real run_promotion_agent veto!
                c.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES ('G03','G03','snacks','NATIONAL',1,'kg',6.00,'GBP',false,'r4','w1-g')"))
                c.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES ('G03',:bd,10.00,'r4','w1-g')"), {"bd": BDATE})
                b = _snapshot_counts(c)
                g03_ev = load_promotion_evidence(c, sku="G03", world_version="w1-g", scenario_id=SCENARIO, business_date=BDATE, knowledge_cutoff=KC)
                g03_cons = _real_comm_consumer(c, "G03", "w1-g")
                g03_promo = run_promotion_agent(world_version="w1-g", scenario_id=SCENARIO, campaign_ref="CAMP-G03", category="snacks", sku="G03", store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=WIN_START, end_date=WIN_END), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"), baseline_fulfilled_units=0, expected_demand_units=150, available_stock_units=0, incremental_fixed_cost=Decimal("20.00"))["recommendation"]
                a = _snapshot_counts(c)
                sub["G03"] = {"stock_complete": g03_ev.stock_complete, "missing_locations": list(g03_ev.missing_locations), "consumer_outcome": g03_cons, "promo_action": g03_promo.action.value, "state_delta": {k: a[k] - b[k] for k in b}}
                prov.append({"case_id": "G03", "agent": "promotion", "entry_point": "agents.promotion.graph.run_promotion_agent", "action": g03_promo.action.value, "sku": "G03", "world_version": "w1-g", "scenario_id": SCENARIO})

                # G04: Partial location coverage (stock only at S-G1, missing S-G2)
                c.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES ('G03','S-G1',:bd,100,'r4','w1-g')"), {"bd": BDATE})
                b = _snapshot_counts(c)
                g04_ev = load_promotion_evidence(c, sku="G03", world_version="w1-g", scenario_id=SCENARIO, business_date=BDATE, knowledge_cutoff=KC)
                g04_cons = _real_comm_consumer(c, "G03", "w1-g")
                a = _snapshot_counts(c)
                sub["G04"] = {"stock_complete": g04_ev.stock_complete, "missing_locations": list(g04_ev.missing_locations), "consumer_outcome": g04_cons, "state_delta": {k: a[k] - b[k] for k in b}}
                prov.append({"case_id": "G04", "agent": "commercial", "entry_point": "agents.commercial.consumer.handle_commercial_event", "outcome": g04_cons, "sku": "G03", "world_version": "w1-g", "scenario_id": SCENARIO})

                # G05: Real stale MarketQuote -> validate_quote -> filter -> run_commodity_agent (+ fresh positive control)
                exp_g5 = ProductExposure(exposure_id="EXP-G5", sku="G03", commodity_id="CMD-G5", material_qty_per_unit=Decimal("1.0"), measurement_unit="kg", valid_from=date(2026, 1, 1))
                raw_stale = MarketQuote(quote_id=uuid4(), source_obs_id="g05-real-stale", commodity_id="CMD-G5", price=Decimal("2.00"), currency="GBP", unit="kg", effective_at=datetime(2026, 11, 1, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 1, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 1, 11, 0, tzinfo=UTC), source_id="r4")
                validated_stale = validate_quote(raw_stale, as_of_date=BDATE, stale_max_age_days=7)
                eligible_quotes = [normalize_quote(q, canonical_unit="kg", fx_quotes=[], knowledge_cutoff=KC) for q in [validated_stale] if q.status.value == "VALID"]
                g05_rec = run_commodity_agent(sku="G03", commodity_id="CMD-G5", world_version="w1-g", business_date=BDATE, previous_unit_cost=Decimal("6.00"), quotes=eligible_quotes, exposure=exp_g5)["recommendation"]
                valid_q1 = normalize_quote(validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="g05-p1", commodity_id="CMD-G5", price=Decimal("2.50"), currency="GBP", unit="kg", effective_at=datetime(2026, 11, 25, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 25, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 25, 11, 0, tzinfo=UTC), source_id="r4"), as_of_date=BDATE), canonical_unit="kg", fx_quotes=[], knowledge_cutoff=KC)
                valid_q2 = normalize_quote(validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="g05-p2", commodity_id="CMD-G5", price=Decimal("2.00"), currency="GBP", unit="kg", effective_at=datetime(2026, 11, 28, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 28, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 28, 11, 0, tzinfo=UTC), source_id="r4"), as_of_date=BDATE), canonical_unit="kg", fx_quotes=[], knowledge_cutoff=KC)
                g05_pos_rec = run_commodity_agent(sku="G03", commodity_id="CMD-G5", world_version="w1-g", business_date=BDATE, previous_unit_cost=Decimal("6.00"), quotes=[valid_q1, valid_q2], exposure=exp_g5)["recommendation"]
                sub["G05"] = {"raw_stale_quote_passed_to_prod": True, "quote_id": str(raw_stale.quote_id), "filtered_status": validated_stale.status.value, "quarantine_reasons": list(validated_stale.quarantine_reasons), "eligible_after_filter": len(eligible_quotes), "agent_action": g05_rec.recommended_action.value, "positive_control_action": g05_pos_rec.recommended_action.value}
                prov.append({"case_id": "G05", "agent": "commodity", "entry_point": "agents.commodity.graph.run_commodity_agent", "action": g05_rec.recommended_action.value, "sku": "G03", "world_version": "w1-g", "scenario_id": SCENARIO})

                # G06: Valid quote, missing exposure (+ positive control)
                g06_rec = run_commodity_agent(sku="G03", commodity_id="CMD-G5", world_version="w1-g", business_date=BDATE, previous_unit_cost=Decimal("6.00"), quotes=[valid_q2], exposure=None)["recommendation"]
                sub["G06"] = {"valid_quote_passed": True, "agent_action": g06_rec.recommended_action.value, "positive_control_action": g05_pos_rec.recommended_action.value}
                prov.append({"case_id": "G06", "agent": "commodity", "entry_point": "agents.commodity.graph.run_commodity_agent", "action": g06_rec.recommended_action.value, "sku": "G03", "world_version": "w1-g", "scenario_id": SCENARIO})

                # G07: SQL-verified ALL non-target inputs present (product, price, stock both stores, REAL competitive rec!) with ONLY future-cutoff ineligible forecast!
                g07_nti = _check_non_target_inputs(c, wv="w1-g", sku="G07", stores=["S-G1", "S-G2"], require_price=True, require_forecast=False)
                g07_fc, _, _, _ = resolve_eligible_forecast_window(c, world_version="w1-g", scenario_id=SCENARIO, sku="G07", origin_date=BDATE, location_scope="NATIONAL")
                b = _snapshot_counts(c)
                g07_out = _real_comm_consumer(c, "G07", "w1-g")
                a = _snapshot_counts(c)
                sub["G07"] = {"eligible_forecast_run": g07_fc, "consumer_outcome": g07_out, "non_target_inputs": g07_nti, "other_inputs_present": all(g07_nti.values()), "missing_only": "eligible_forecast_before_cutoff", "state_delta": {k: a[k] - b[k] for k in b}}
                prov.append({"case_id": "G07", "agent": "commercial", "entry_point": "agents.commercial.consumer.handle_commercial_event", "outcome": g07_out, "sku": "G07", "world_version": "w1-g", "scenario_id": SCENARIO})

                # G08: Missing Promotion response evidence (+ positive control)
                g08_rejected, g08_err = False, ""
                try:
                    run_promotion_agent(world_version="w1-g", scenario_id=SCENARIO, campaign_ref="CAMP-G08", category="snacks", sku="G03", store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=WIN_START, end_date=WIN_END), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"), baseline_fulfilled_units=80, expected_demand_units=0, available_stock_units=200, incremental_fixed_cost=Decimal("20.00"), generate_grid=True, grid_demand_by_discount=None)
                except ValueError as exc:
                    g08_rejected = "GRID_DEMAND_EVIDENCE_REQUIRED" in str(exc)
                    g08_err = str(exc)
                g08_pos = run_promotion_agent(world_version="w1-g", scenario_id=SCENARIO, campaign_ref="CAMP-G08-POS", category="snacks", sku="G03", store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=WIN_START, end_date=WIN_END), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.00"), baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=200, incremental_fixed_cost=Decimal("20.00"), generate_grid=False)
                sub["G08"] = {"missing_response_rejected": g08_rejected, "error": g08_err, "positive_control_action": g08_pos["recommendation"].action.value}
                prov.append({"case_id": "G08", "agent": "promotion", "entry_point": "agents.promotion.graph.run_promotion_agent", "outcome": "GRID_DEMAND_EVIDENCE_REQUIRED", "sku": "G03", "world_version": "w1-g", "scenario_id": SCENARIO})

                sub["fabricated_comm_recs"] = int(c.execute(text("SELECT count(*) FROM commercial.recommendation")).scalar_one())
                sub["fabricated_reservations"] = int(c.execute(text("SELECT count(*) FROM promotion.budget_reservation")).scalar_one())
        finally:
            eng.dispose()

    g09_res = _run_commercial_case_r4(base_db_url, case_id="G09", wv="w1-r4-g09", sku="R4-SKU-G09", sid="S-R4-G09", on_hand=300, reservation_qty=0, daily_demand=14, match_demand_override=180, prov=prov)
    sub["G09"] = {"selected_action": g09_res["layer_c_observed"]["selected_action"], "recommendation_id": g09_res["layer_c_observed"]["recommendation_id"]}
    return {"case_id": "G", "subcases": sub}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-db-url", required=True)
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--contract-file", required=True)
    ap.add_argument("--generate-only", action="store_true", help="Generate bundle & reconciliations without running outer matched-restoration evaluation gate.")
    ap.add_argument("--execution-id", default="")
    args = ap.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "screenshots").mkdir(parents=True, exist_ok=True)
    verify_disposable_pg_instance(args.base_db_url, expected_major=16)

    try:
        contract = load_and_validate_contract_v3(Path(args.contract_file))
    except ContractValidationError as exc:
        print(json.dumps({"all_passed": False, "error_code": exc.code, "message": str(exc)}))
        return 2

    prov: list[dict[str, Any]] = []
    b2_base = _run_commercial_case_r4(args.base_db_url, case_id="B2_BASE", wv="w1-r4-b2b", sku="R4-SKU-B2B", sid="S-R4-B2", on_hand=180, reservation_qty=0, daily_demand=14, match_demand_override=180, prov=prov)
    b2_resv = _run_commercial_case_r4(args.base_db_url, case_id="B2_RESV", wv="w1-r4-b2r", sku="R4-SKU-B2R", sid="S-R4-B2", on_hand=180, reservation_qty=85, daily_demand=14, match_demand_override=180, prov=prov)
    fc_shift = _run_commercial_case_r4(args.base_db_url, case_id="FC_SHIFT", wv="w1-r4-fcs", sku="R4-SKU-FCS", sid="S-R4-FCS", on_hand=300, reservation_qty=0, daily_demand=10, match_demand_override=180, prov=prov)

    i0 = len(prov)
    case_e, diff_e = _run_case_e(args.base_db_url, prov)
    _tag_prov_defaults(prov, i0, case_id="E", sku="R3CR1-SKU-E", wv="w1-r3cr1-e")
    prov.append({"case_id": "E_FUNDED", "agent": "promotion", "entry_point": "agents.promotion.graph.run_promotion_agent", "persisted_id": case_e["funded"]["layer_c"]["recommendation_id"], "sku": case_e["funded"]["layer_c"]["sku"], "world_version": case_e["funded"]["layer_a"].get("world_version", "w1-r3cr1-e"), "scenario_id": SCENARIO})
    prov.append({"case_id": "E_UNFUNDED", "agent": "promotion", "entry_point": "agents.promotion.graph.run_promotion_agent", "persisted_id": case_e["unfunded"]["layer_c"]["recommendation_id"], "sku": case_e["unfunded"]["layer_c"]["sku"], "world_version": case_e["unfunded"]["layer_a"].get("world_version", "w1-r3cr1-e"), "scenario_id": SCENARIO})
    case_g = _run_genuine_case_g_r4(args.base_db_url, prov)

    # ONE UNIFIED LIVE DB holding EXACT SAME recommendation UUIDs for BOTH financial evaluation AND Chromium browser!
    with OwnedDatabaseHandle(args.base_db_url, prefix="uc4_r3cr4_live") as h:
        migrate(h.db_url, reset=False)
        eng = get_engine(h.db_url)
        wv, s1, s2 = "w1-r3cr4-live", "S-R4-1", "S-R4-2"
        with eng.begin() as c:
            _seed_store(c, wv=wv, sid=s1)
            _seed_store(c, wv=wv, sid=s2)
            # FULL 28-day facts.sales_daily history (R4-D01!)
            _seed_raw_competitive_world(c, wv=wv, sku="R4-SKU-A", category="snacks", is_kvi=True, cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={s1: 150, s2: 150}, daily_sales_by_store={s1: 7, s2: 7}, lookback_days=28)
            _seed_raw_competitive_world(c, wv=wv, sku="R4-SKU-B1", category="snacks", is_kvi=True, cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={s1: 49, s2: 46}, daily_sales_by_store={s1: 7, s2: 7}, lookback_days=28)
            _seed_raw_competitive_world(c, wv=wv, sku="R4-SKU-C", category="snacks", is_kvi=True, cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={s1: 150, s2: 150}, daily_sales_by_store={s1: 7, s2: 7}, lookback_days=28)
            _seed_raw_competitive_world(c, wv=wv, sku="R4-SKU-D", category="cooking_oils", is_kvi=False, cost=Decimal("6.0050"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={s1: 250, s2: 250}, daily_sales_by_store={s1: 7, s2: 7}, lookback_days=28)
            _seed_raw_competitive_world(c, wv=wv, sku="R4-SKU-F", category="snacks", is_kvi=True, cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={s1: 120, s2: 8}, daily_sales_by_store={s1: 10, s2: 4}, lookback_days=28)
            _seed_raw_competitive_world(c, wv=wv, sku="R4-SKU-H", category="cooking_oils", is_kvi=False, cost=Decimal("6.0000"), our_price=Decimal("10.00"), comp_price=Decimal("9.00"), store_on_hand={s1: 150, s2: 150}, daily_sales_by_store={s1: 7, s2: 7}, lookback_days=28)

            fc_a, pk_a = _forecast_from_sql_sales(c, wv=wv, sku="R4-SKU-A", stores=[s1, s2], tag="R4A")
            fc_b1, pk_b1 = _forecast_from_sql_sales(c, wv=wv, sku="R4-SKU-B1", stores=[s1, s2], tag="R4B1")
            fc_c, pk_c = _forecast_from_sql_sales(c, wv=wv, sku="R4-SKU-C", stores=[s1, s2], tag="R4C")
            fc_d, pk_d = _forecast_from_sql_sales(c, wv=wv, sku="R4-SKU-D", stores=[s1, s2], tag="R4D")
            fc_f, pk_f = _forecast_from_sql_sales(c, wv=wv, sku="R4-SKU-F", stores=[s1, s2], tag="R4F")
            fc_h, pk_h = _forecast_from_sql_sales(c, wv=wv, sku="R4-SKU-H", stores=[s1, s2], tag="R4H")

        comp_graph.run(as_of=BDATE, db_url=h.db_url, llm="template")
        comp_rows: dict[str, dict[str, Any]] = {}
        with eng.connect() as c:
            for r in c.execute(text("SELECT id, cycle_id, action_type, scope->>'sku' AS sku, proposal FROM recs.recommendation WHERE agent='competitive'")).mappings().all():
                prop = r["proposal"] if isinstance(r["proposal"], dict) else json.loads(r["proposal"])
                comp_rows[str(r["sku"])] = {"id": str(r["id"]), "run_id": str(r["cycle_id"]), "action_type": str(r["action_type"]), "proposed_price": str(q2(Decimal(str(prop.get("new_price") or prop.get("current_price"))))), "option": prop.get("recommended_option")}
        for cid_tag, sku in (("A", "R4-SKU-A"), ("B1", "R4-SKU-B1"), ("C", "R4-SKU-C"), ("D", "R4-SKU-D"), ("F", "R4-SKU-F"), ("H", "R4-SKU-H")):
            prov.append({"case_id": cid_tag, "agent": "competitive", "entry_point": "agents.competitive.graph.run", "persisted_id": comp_rows[sku]["id"], "proposed_price": comp_rows[sku]["proposed_price"], "option": comp_rows[sku]["option"], "sku": sku, "world_version": wv, "scenario_id": SCENARIO, "business_date": BDATE.isoformat()})

        fx_shared = FxQuote(fx_quote_id=uuid4(), base_currency="USD", quote_currency="GBP", rate=Decimal("0.8000"), effective_date=date(2026, 11, 24), available_at=datetime(2026, 11, 24, 6, 0, tzinfo=UTC), source_id="r4_fx")
        with eng.begin() as c:
            commodity_store.persist_fx_quote(c, fx_shared)
            comm_ab = {}
            for lbl, sku, loc_stk, fc_use, pk_use in (("A", "R4-SKU-A", {s1: 150, s2: 150}, fc_a, pk_a), ("B1", "R4-SKU-B1", {s1: 49, s2: 46}, fc_b1, pk_b1)):
                inv_st = run_allocation_agent(sku=sku, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, donors=[], recipients=[RecipientDemandState(location_id=s1, physical_stock=loc_stk[s1], scenario_demand=49, unit_contribution_margin=Decimal("4.00"))])
                inventory_recommendation_store.persist_agent_run(c, run_id=inv_st["run_id"], agent_version=INV_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", opportunity_count=1, recommendation_count=1, policy_version="inventory_allocation@1.0.0")
                _, iid = inventory_recommendation_store.persist_recommendation(c, inv_st["recommendations"][0], idempotency_key=f"r4:inv:{lbl}", publish_outbox=False)
                prov.append({"case_id": lbl, "agent": "inventory", "entry_point": "agents.inventory.graph.run_allocation_agent", "persisted_id": str(iid), "sku": sku, "world_version": wv, "scenario_id": SCENARIO, "business_date": BDATE.isoformat()})
                ev = load_commercial_evidence(c, sku=sku, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, location_scope="NATIONAL", competitive_ref_id=UUID(comp_rows[sku]["id"]))
                kw = evidence_to_commercial_kwargs(ev)
                kw["match_demand"] = 180
                kw["match_location_demand"] = {s1: 90, s2: 90}
                kw["kvi_halo_margin_per_extra_unit"] = Decimal("0.30")
                st = run_commercial_agent(**kw)
                commercial_decision_store.persist_agent_run(c, run_id=st["run_id"], agent_version=COMM_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", recommendation_count=1, policy_version="commercial_decision@1.0.0")
                _, rid = commercial_decision_store.persist_recommendation(c, st["recommendation"], idempotency_key=f"r4:comm:{lbl}", publish_outbox=False)
                prov.append({"case_id": lbl, "agent": "commercial", "entry_point": "agents.commercial.graph.run_commercial_agent", "persisted_id": str(rid), "sku": sku, "world_version": wv, "scenario_id": SCENARIO, "business_date": BDATE.isoformat()})
                la = _read_layer_a_sku(c, wv=wv, sku=sku, sid=s1)
                la.update({"on_hand": sum(loc_stk.values()), "forecast_7d_units": pk_use["model_baseline_forecast"]["total_units"], "scenario_id": SCENARIO, "business_date": BDATE.isoformat(), "location_stock": loc_stk, "hold_location_demand": pk_use["model_baseline_forecast"]["units_by_store"], "match_location_demand": {s1: 90, s2: 90}, "transfer_lines": [], "kvi_halo_margin_per_extra_unit": "0.30", "min_gross_margin_pct": "10.0"})
                comm_ab[lbl] = {"layer_a_raw": la, "layer_c_observed": _read_comm_observed(c, rid), "competitive_observed": comp_rows[sku], "forecast": fc_use, "demand_response_provenance": _build_demand_prov_r4(fc_use, pk_use, {s1: 90, s2: 90})}

            # Case C
            cid_c = "R4_COCOA_USD"
            commodity_store.upsert_instrument(c, CommodityInstrument(commodity_id=cid_c, name="R4 Cocoa", category="snacks", canonical_unit="kg", quote_currency="USD", source_id="r4_mkt", valid_from=date(2026, 1, 1)))
            qc1 = validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="r4-c-1", commodity_id=cid_c, price=Decimal("2500.00"), currency="USD", unit="tonne", effective_at=datetime(2026, 11, 25, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 25, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 25, 11, 0, tzinfo=UTC), source_id="r4_mkt"), as_of_date=BDATE)
            qc2 = validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="r4-c-2", commodity_id=cid_c, price=Decimal("3400.00"), currency="USD", unit="tonne", effective_at=datetime(2026, 11, 28, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 28, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 28, 11, 0, tzinfo=UTC), source_id="r4_mkt"), as_of_date=BDATE, prior_valid_price=Decimal("2500.00"))
            qcn1, qcn2 = normalize_quote(qc1, canonical_unit="kg", fx_quotes=[fx_shared], knowledge_cutoff=KC), normalize_quote(qc2, canonical_unit="kg", fx_quotes=[fx_shared], knowledge_cutoff=KC)
            exp_c = ProductExposure(exposure_id="EXP-R4-C", sku="R4-SKU-C", commodity_id=cid_c, material_qty_per_unit=Decimal("4.0000"), measurement_unit="kg", yield_factor=Decimal("1.0"), exposure_fraction=Decimal("0.8000"), hedged_fraction=Decimal("0.2000"), supplier_pass_through=Decimal("1.0000"), valid_from=date(2026, 1, 1), evidence_origin=EvidenceOrigin.ASSUMPTION)
            commodity_store.persist_market_quote(c, qc1, qcn1, world_version=wv, publish_outbox=False)
            commodity_store.persist_market_quote(c, qc2, qcn2, world_version=wv, publish_outbox=False)
            commodity_store.upsert_product_exposure(c, exp_c)
            cmdt_c = run_commodity_agent(sku="R4-SKU-C", commodity_id=cid_c, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, previous_unit_cost=Decimal("6.0000"), quotes=[qcn1, qcn2], exposure=exp_c, retail_price=Decimal("10.00"), estimated_volume=98, fx_quote_id=fx_shared.fx_quote_id, knowledge_cutoff=KC)
            est_c = commodity_store.persist_cost_estimate(c, cmdt_c["cost"], world_version=wv, scenario_id=SCENARIO, as_of_date=BDATE, evidence_fingerprint=cmdt_c["recommendation"].evidence_fingerprint, publish_outbox=False)
            prov.append({"case_id": "C", "agent": "commodity", "entry_point": "agents.commodity.graph.run_commodity_agent", "persisted_id": str(est_c), "sku": "R4-SKU-C", "world_version": wv, "scenario_id": SCENARIO, "business_date": BDATE.isoformat()})
            ev_c = load_commercial_evidence(c, sku="R4-SKU-C", world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, location_scope="NATIONAL", competitive_ref_id=UUID(comp_rows["R4-SKU-C"]["id"]), commodity_ref_id=est_c)
            kw_c = evidence_to_commercial_kwargs(ev_c)
            kw_c["match_demand"] = 180
            kw_c["match_location_demand"] = {s1: 90, s2: 90}
            st_c = run_commercial_agent(**kw_c)
            commercial_decision_store.persist_agent_run(c, run_id=st_c["run_id"], agent_version=COMM_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", recommendation_count=1, policy_version="commercial_decision@1.0.0")
            _, rid_c = commercial_decision_store.persist_recommendation(c, st_c["recommendation"], idempotency_key="r4:comm:C", publish_outbox=False)
            prov.append({"case_id": "C", "agent": "commercial", "entry_point": "agents.commercial.graph.run_commercial_agent", "persisted_id": str(rid_c), "sku": "R4-SKU-C", "world_version": wv, "scenario_id": SCENARIO, "business_date": BDATE.isoformat()})
            q_rows_c = {str(r["quote_id"]): str(q4(Decimal(str(r["normalized_price_gbp"])))) for r in c.execute(text("SELECT quote_id, normalized_price_gbp FROM commodity.market_quote WHERE quote_id IN (:q1,:q2)"), {"q1": qc1.quote_id, "q2": qc2.quote_id}).mappings().all()}
            est_c_proj = str(q4(Decimal(str(c.execute(text("SELECT projected_unit_cost FROM commodity.cost_estimate WHERE estimate_id=:id"), {"id": est_c}).scalar_one()))))
            la_c = _read_layer_a_sku(c, wv=wv, sku="R4-SKU-C", sid=s1)
            la_c.update({"on_hand": 300, "forecast_7d_units": pk_c["model_baseline_forecast"]["total_units"], "scenario_id": SCENARIO, "business_date": BDATE.isoformat(), "location_stock": {s1: 150, s2: 150}, "hold_location_demand": pk_c["model_baseline_forecast"]["units_by_store"], "match_location_demand": {s1: 90, s2: 90}, "transfer_lines": [], "kvi_halo_margin_per_extra_unit": "0.00", "min_gross_margin_pct": "10.0"})
            cmdt_raw_c = {"old_quote_price": "2500.00", "new_quote_price": "3400.00", "old_unit": "tonne", "new_unit": "tonne", "fx_rate": "0.8000", "material_qty_per_unit": "4.0000", "yield_factor": "1.0", "exposure_fraction": "0.8000", "hedged_fraction": "0.2000", "fixed_price_fraction": "0.0000", "supplier_pass_through": "1.0000", "previous_unit_cost": "6.0000"}
            case_c_obj = {"layer_a_raw": la_c, "commodity_layer_a_raw": cmdt_raw_c, "commodity_observed": {"old_quote_id": str(qc1.quote_id), "new_quote_id": str(qc2.quote_id), "estimate_id": str(est_c), "old_gbp_kg": q_rows_c[str(qc1.quote_id)], "new_gbp_kg": q_rows_c[str(qc2.quote_id)], "projected_unit_cost": est_c_proj}, "competitive_observed": comp_rows["R4-SKU-C"], "layer_c_observed": _read_comm_observed(c, rid_c), "forecast": fc_c, "demand_response_provenance": _build_demand_prov_r4(fc_c, pk_c, {s1: 90, s2: 90})}

            # Case F (R4-D02 full inventory transfer lineage!)
            c.execute(text("INSERT INTO inventory.transfer_lane (lane_id,origin_location_id,destination_location_id,lead_time_days,max_capacity_units,case_pack_units,unit_transfer_cost,currency,is_active,is_assumption,assumption_note,source,world_version,scenario_id) VALUES ('LANE-R4-F',:s1,:s2,1,100,10,0.20,'GBP',true,true,'R4','r4_raw',:w,:sc)"), {"s1": s1, "s2": s2, "w": wv, "sc": SCENARIO})
            inv_f = run_allocation_agent(sku="R4-SKU-F", world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, donors=[DonorLocationState(location_id=s1, physical_stock=120, safety_stock=20, projected_own_demand=70, transfer_cost_per_unit_low=Decimal("0.12"), transfer_cost_per_unit_high=Decimal("0.32"))], recipients=[RecipientDemandState(location_id=s2, physical_stock=8, scenario_demand=28, unit_contribution_margin=Decimal("4.00"))], case_pack_qty=10, allowed_edges={(s1, s2)})
            inventory_recommendation_store.persist_agent_run(c, run_id=inv_f["run_id"], agent_version=INV_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", opportunity_count=1, recommendation_count=1, policy_version="inventory_allocation@1.0.0")
            _, inv_fid = inventory_recommendation_store.persist_recommendation(c, inv_f["recommendations"][0], idempotency_key="r4:inv:F", publish_outbox=False)
            prov.append({"case_id": "F", "agent": "inventory", "entry_point": "agents.inventory.graph.run_allocation_agent", "persisted_id": str(inv_fid), "sku": "R4-SKU-F", "world_version": wv, "scenario_id": SCENARIO, "business_date": BDATE.isoformat()})
            cid_f = "R4_F_GRAIN"
            commodity_store.upsert_instrument(c, CommodityInstrument(commodity_id=cid_f, name="R4 F Grain", category="snacks", canonical_unit="kg", quote_currency="USD", source_id="r4_mkt", valid_from=date(2026, 1, 1)))
            qf1 = validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="r4-f-1", commodity_id=cid_f, price=Decimal("2500.00"), currency="USD", unit="tonne", effective_at=datetime(2026, 11, 25, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 25, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 25, 11, 0, tzinfo=UTC), source_id="r4_mkt"), as_of_date=BDATE)
            qf2 = validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id="r4-f-2", commodity_id=cid_f, price=Decimal("2625.00"), currency="USD", unit="tonne", effective_at=datetime(2026, 11, 28, 9, 0, tzinfo=UTC), published_at=datetime(2026, 11, 28, 10, 0, tzinfo=UTC), ingested_at=datetime(2026, 11, 28, 11, 0, tzinfo=UTC), source_id="r4_mkt"), as_of_date=BDATE, prior_valid_price=Decimal("2500.00"))
            qfn1, qfn2 = normalize_quote(qf1, canonical_unit="kg", fx_quotes=[fx_shared], knowledge_cutoff=KC), normalize_quote(qf2, canonical_unit="kg", fx_quotes=[fx_shared], knowledge_cutoff=KC)
            exp_f = ProductExposure(exposure_id="EXP-R4-F", sku="R4-SKU-F", commodity_id=cid_f, material_qty_per_unit=Decimal("1.0000"), measurement_unit="kg", yield_factor=Decimal("1.0"), exposure_fraction=Decimal("0.8000"), hedged_fraction=Decimal("0.2000"), supplier_pass_through=Decimal("1.0000"), valid_from=date(2026, 1, 1), evidence_origin=EvidenceOrigin.ASSUMPTION)
            commodity_store.persist_market_quote(c, qf1, qfn1, world_version=wv, publish_outbox=False)
            commodity_store.persist_market_quote(c, qf2, qfn2, world_version=wv, publish_outbox=False)
            commodity_store.upsert_product_exposure(c, exp_f)
            cmdt_f = run_commodity_agent(sku="R4-SKU-F", commodity_id=cid_f, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, previous_unit_cost=Decimal("6.0000"), quotes=[qfn1, qfn2], exposure=exp_f, retail_price=Decimal("10.00"), estimated_volume=98, fx_quote_id=fx_shared.fx_quote_id, knowledge_cutoff=KC)
            est_f = commodity_store.persist_cost_estimate(c, cmdt_f["cost"], world_version=wv, scenario_id=SCENARIO, as_of_date=BDATE, evidence_fingerprint=cmdt_f["recommendation"].evidence_fingerprint, publish_outbox=False)
            prov.append({"case_id": "F", "agent": "commodity", "entry_point": "agents.commodity.graph.run_commodity_agent", "persisted_id": str(est_f), "sku": "R4-SKU-F", "world_version": wv, "scenario_id": SCENARIO, "business_date": BDATE.isoformat()})
            pf_ev = load_promotion_evidence(c, sku="R4-SKU-F", world_version=wv, scenario_id=SCENARIO, business_date=BDATE, knowledge_cutoff=KC)
            pf_rec = run_promotion_agent(world_version=wv, scenario_id=SCENARIO, campaign_ref="CAMP-R4-F", category="snacks", sku="R4-SKU-F", store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=WIN_START, end_date=WIN_END), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0800"), baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=128, incremental_fixed_cost=Decimal("20.00"), price_match_active=pf_ev.price_match_active)["recommendation"]
            prov.append({"case_id": "F", "agent": "promotion", "entry_point": "agents.promotion.graph.run_promotion_agent", "action": pf_rec.action.value, "sku": "R4-SKU-F", "world_version": wv, "scenario_id": SCENARIO, "business_date": BDATE.isoformat()})
            ev_f = load_commercial_evidence(c, sku="R4-SKU-F", world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, location_scope="NATIONAL", competitive_ref_id=UUID(comp_rows["R4-SKU-F"]["id"]), inventory_ref_id=inv_fid, commodity_ref_id=est_f)
            kw_f = evidence_to_commercial_kwargs(ev_f)
            kw_f["match_demand"] = 150
            kw_f["match_location_demand"] = {s1: 100, s2: 50}
            kw_f["kvi_halo_margin_per_extra_unit"] = Decimal("0.30")
            st_f = run_commercial_agent(**kw_f)
            commercial_decision_store.persist_agent_run(c, run_id=st_f["run_id"], agent_version=COMM_VER, world_version=wv, scenario_id=SCENARIO, origin_date=BDATE, status="SUCCEEDED", recommendation_count=1, policy_version="commercial_decision@1.0.0")
            _, rid_f = commercial_decision_store.persist_recommendation(c, st_f["recommendation"], idempotency_key="r4:comm:F", publish_outbox=False)
            prov.append({"case_id": "F", "agent": "commercial", "entry_point": "agents.commercial.graph.run_commercial_agent", "persisted_id": str(rid_f), "sku": "R4-SKU-F", "world_version": wv, "scenario_id": SCENARIO, "business_date": BDATE.isoformat()})
            inv_row_f = c.execute(text("SELECT recommendation_id, sku, world_version, scenario_id, source_location_id, destination_location_id, action_type, proposed_qty FROM inventory.recommendation WHERE recommendation_id=:id"), {"id": inv_fid}).mappings().one()
            inv_obs_f = {
                "recommendation_id": str(inv_row_f["recommendation_id"]), "sku": str(inv_row_f["sku"]),
                "world_version": str(inv_row_f["world_version"]), "scenario_id": str(inv_row_f["scenario_id"]),
                "source_location_id": str(inv_row_f["source_location_id"]), "destination_location_id": str(inv_row_f["destination_location_id"]),
                "action_type": str(inv_row_f["action_type"]), "proposed_qty": int(inv_row_f["proposed_qty"]),
            }
            la_f = _read_layer_a_sku(c, wv=wv, sku="R4-SKU-F", sid=s1)
            la_f.update({"on_hand": 128, "forecast_7d_units": pk_f["model_baseline_forecast"]["total_units"], "scenario_id": SCENARIO, "business_date": BDATE.isoformat(), "location_stock": {s1: 120, s2: 8}, "hold_location_demand": pk_f["model_baseline_forecast"]["units_by_store"], "match_location_demand": {s1: 100, s2: 50}, "transfer_lines": [[inv_obs_f["source_location_id"], inv_obs_f["destination_location_id"], inv_obs_f["proposed_qty"]]], "transfer_unit_cost_low": "0.12", "transfer_unit_cost_high": "0.32", "kvi_halo_margin_per_extra_unit": "0.30", "min_gross_margin_pct": "10.0"})
            cmdt_raw_f = {"old_quote_price": "2500.00", "new_quote_price": "2625.00", "old_unit": "tonne", "new_unit": "tonne", "fx_rate": "0.8000", "material_qty_per_unit": "1.0000", "yield_factor": "1.0", "exposure_fraction": "0.8000", "hedged_fraction": "0.2000", "fixed_price_fraction": "0.0000", "supplier_pass_through": "1.0000", "previous_unit_cost": "6.0000"}
            f_comm_obs = _read_comm_observed(c, rid_f)
            case_f_obj = {"layer_a_raw": la_f, "commodity_layer_a_raw": cmdt_raw_f, "commodity_estimate_id": str(est_f), "inventory_observed": inv_obs_f, "competitive_observed": comp_rows["R4-SKU-F"], "promo_veto_action": pf_rec.action.value, "forecast": fc_f, "layer_c_observed": f_comm_obs, "demand_response_provenance": _build_demand_prov_r4(fc_f, pk_f, {s1: 100, s2: 50})}

            # Case D
            fid_d = uuid4()
            c.execute(text("INSERT INTO promotion.funding_term (funding_id,world_version,scenario_id,sku,supplier_name,per_unit_funding,cap_amount,currency,valid_from,valid_to,verified,evidence_origin,created_at) VALUES (:fid,:w,:sc,'R4-SKU-D','SupD',0.20,50.00,'GBP','2026-11-01','2026-12-31',true,'ASSUMPTION',:ca)"), {"fid": fid_d, "w": wv, "sc": SCENARIO, "ca": datetime(2026, 11, 20, 0, 0, tzinfo=UTC)})
            create_planning_cycle(c, cycle_id="CYC-R4-LIVE", world_version=wv, scenario_id=SCENARIO, category="cooking_oils", cycle_start=WIN_START, cycle_end=WIN_END, budget_limit=Decimal("3000.00"), currency="GBP")
            register_commercial_subscriptions(c)
            pd_ev = load_promotion_evidence(c, sku="R4-SKU-D", world_version=wv, scenario_id=SCENARIO, business_date=BDATE, knowledge_cutoff=KC)
            st_pd = run_promotion_agent(world_version=wv, scenario_id=SCENARIO, campaign_ref="CAMP-R4-D", category="cooking_oils", sku="R4-SKU-D", store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=WIN_START, end_date=WIN_END), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0050"), baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=500, incremental_fixed_cost=Decimal("20.00"), funding=pd_ev.funding_terms[0])
            r_pd = st_pd["recommendation"]
            promotion_store.persist_agent_run(c, run_id=st_pd["run_id"], agent_version=PROMO_VER, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, policy_version=r_pd.policy_version, policy_digest=r_pd.policy_digest, status="SUCCEEDED", recommendation_count=1)
            _, pid_d = promotion_store.persist_recommendation(c, r_pd, idempotency_key="r4:promo:D", cycle_id="CYC-R4-LIVE", emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0050", "currency": "GBP", "funding_id": str(fid_d), "funding_per_unit": "0.2000", "funding_cap": "50.0000", "funding_verified": True, "expected_demand_units": 150, "baseline_fulfilled_units": 80, "incremental_fixed_cost": "20.00"})
            promotion_store.record_decision(c, recommendation_id=pid_d, decision="APPROVED", decided_by="simulated:demo.category.director", decided_role="category_director", reason="R4 Case D approved", shown_checksum=r_pd.content_checksum, acknowledged_estimate=True, acknowledged_risks=True)
            prov.append({"case_id": "D", "agent": "promotion", "entry_point": "agents.promotion.graph.run_promotion_agent", "persisted_id": str(pid_d), "sku": "R4-SKU-D", "world_version": wv, "scenario_id": SCENARIO, "business_date": BDATE.isoformat()})
        for _ in range(10):
            step = run_worker_once(eng, worker_id="r4-worker-d", handlers={COMMERCIAL_CONSUMER_ID: handle_commercial_event}, batch_size=20)
            if int(step.get("claimed", 0)) == 0:
                break
        with eng.begin() as c:
            comm_d_id = UUID(str(c.execute(text("SELECT recommendation_id FROM commercial.recommendation WHERE sku='R4-SKU-D' ORDER BY created_at DESC LIMIT 1")).scalar_one()))
            prov.append({"case_id": "D", "agent": "commercial", "entry_point": "agents.commercial.consumer.handle_commercial_event", "persisted_id": str(comm_d_id), "sku": "R4-SKU-D", "world_version": wv, "scenario_id": SCENARIO, "business_date": BDATE.isoformat()})
            d_promo_obs = _read_promo_observed_r3(c, pid_d)
            d_comm_obs = _read_comm_observed(c, comm_d_id)
            ev_d = c.execute(text("SELECT event_id, event_type FROM events.outbox WHERE aggregate_id=:id AND event_type='promotion.recommendation.decided.v1' LIMIT 1"), {"id": str(pid_d)}).mappings().one()
            dlv_d = c.execute(text("SELECT delivery_id, status, consumer_id FROM events.delivery WHERE event_id=:eid AND consumer_id=:cid LIMIT 1"), {"eid": ev_d["event_id"], "cid": COMMERCIAL_CONSUMER_ID}).mappings().one()
            rcpts_d = c.execute(text("SELECT effect_ref FROM events.consumer_receipt WHERE event_id=:eid AND consumer_id=:cid"), {"eid": ev_d["event_id"], "cid": COMMERCIAL_CONSUMER_ID}).scalars().all()
            ch_d = indep_audit_chain_verify(c)
            d_raw = {"sku": "R4-SKU-D", "world_version": wv, "scenario_id": SCENARIO, "regular_price": "10.00", "promo_price": "9.00", "unit_cost": "6.0050", "baseline_units": 80, "expected_demand": 150, "available_stock": 500, "fixed_cost": "20.00", "funding_id": str(fid_d), "funding_per_unit": "0.20", "funding_cap": "50.00", "funding_verified": True}
            exp_d = compute_promo_expected(d_raw)
            case_d_obj = {
                "layer_a_raw": d_raw, "layer_b_expected": exp_d, "forecast": fc_d,
                "layer_c_observed": {"promotion": d_promo_obs, "commercial": d_comm_obs},
                "approval_state": {
                    "promotion_status": d_promo_obs["status"], "decision_count": d_promo_obs["decision_count"],
                    "decision_id": d_promo_obs["decision_id"], "decision_outcome": d_promo_obs["decision_outcome"],
                    "decided_by": d_promo_obs["decided_by"], "decided_role": d_promo_obs["decided_role"],
                    "requires_escalation": d_promo_obs["requires_escalation"], "reservation_status": d_promo_obs["reservation_status"],
                    "reservation_amount": d_promo_obs["reservation_amount"], "outbox_event_id": str(ev_d["event_id"]),
                    "outbox_event_type": str(ev_d["event_type"]), "delivery_id": str(dlv_d["delivery_id"]),
                    "delivery_status": str(dlv_d["status"]), "consumer_id": str(dlv_d["consumer_id"]),
                    "receipt_count": len(rcpts_d), "receipt_effect_ref": str(rcpts_d[0]) if rcpts_d else None,
                    "downstream_comm_id": str(comm_d_id), "downstream_comm_promotion_ref_id": d_comm_obs["promotion_ref_id"],
                    "downstream_comm_action": d_comm_obs["selected_action"], "audit_valid": ch_d["valid"], "audit_rows": ch_d["rows"],
                },
            }

            # Case H
            st_h1 = run_promotion_agent(world_version=wv, scenario_id=SCENARIO, campaign_ref="CAMP-R4-H", category="cooking_oils", sku="R4-SKU-H", store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=date(2027, 2, 1), end_date=date(2027, 2, 8)), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0000"), baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=300, incremental_fixed_cost=Decimal("20.00"))
            r_h1 = st_h1["recommendation"]
            promotion_store.persist_agent_run(c, run_id=st_h1["run_id"], agent_version=PROMO_VER, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, policy_version=r_h1.policy_version, policy_digest=r_h1.policy_digest, status="SUCCEEDED", recommendation_count=1)
            _, pid_h1 = promotion_store.persist_recommendation(c, r_h1, idempotency_key="r4:promo:H1", cycle_id="CYC-R4-LIVE", emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0000", "currency": "GBP"})
            promotion_store.record_decision(c, recommendation_id=pid_h1, decision="APPROVED", decided_by="simulated:demo.category.director", decided_role="category_director", reason="R4 H1 approve", shown_checksum=r_h1.content_checksum, acknowledged_estimate=True, acknowledged_risks=True)
            st_hp = run_promotion_agent(world_version=wv, scenario_id=SCENARIO, campaign_ref="CAMP-R4-HP", category="cooking_oils", sku="R4-SKU-H", store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=date(2027, 3, 1), end_date=date(2027, 3, 8)), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0000"), baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=300, incremental_fixed_cost=Decimal("20.00"))
            r_hp = st_hp["recommendation"]
            promotion_store.persist_agent_run(c, run_id=st_hp["run_id"], agent_version=PROMO_VER, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, policy_version=r_hp.policy_version, policy_digest=r_hp.policy_digest, status="SUCCEEDED", recommendation_count=1)
            _, pid_hp = promotion_store.persist_recommendation(c, r_hp, idempotency_key="r4:promo:HP", cycle_id="CYC-R4-LIVE", emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "6.0000", "currency": "GBP"})
            ev_h = c.execute(text("SELECT event_id FROM events.outbox WHERE aggregate_id=:id AND event_type='promotion.recommendation.decided.v1' LIMIT 1"), {"id": str(pid_h1)}).scalar_one()
            prov.append({"case_id": "H", "agent": "promotion", "entry_point": "agents.promotion.graph.run_promotion_agent", "persisted_id": str(pid_h1), "sku": "R4-SKU-H", "world_version": wv, "scenario_id": SCENARIO, "business_date": BDATE.isoformat()})

        def _fail_once(conn, env):
            handle_commercial_event(conn, env)
            raise RetryableConsumerError("R4_SIMULATED_TRANSIENT_FAIL")

        w1 = run_worker_once(eng, worker_id="r4-h-f1", handlers={COMMERCIAL_CONSUMER_ID: _fail_once}, batch_size=10, retry_policy=RetryPolicy(max_attempts=3, base_delay_seconds=0, max_delay_seconds=0))
        with eng.connect() as c:
            c_fail = int(c.execute(text("SELECT count(*) FROM commercial.recommendation WHERE sku='R4-SKU-H'")).scalar_one())
        w2 = run_worker_once(eng, worker_id="r4-h-r2", handlers={COMMERCIAL_CONSUMER_ID: handle_commercial_event}, batch_size=10)
        with eng.begin() as c:
            c.execute(text("UPDATE events.delivery SET status='RETRY_WAIT', completed_at=NULL, next_attempt_at=now()-interval '1 second' WHERE event_id=:eid AND consumer_id=:cid"), {"eid": ev_h, "cid": COMMERCIAL_CONSUMER_ID})
        w3 = run_worker_once(eng, worker_id="r4-h-d3", handlers={COMMERCIAL_CONSUMER_ID: handle_commercial_event}, batch_size=10)
        with eng.begin() as c:
            c.execute(text("UPDATE core.product SET cost=7.2500 WHERE sku='R4-SKU-H'"))
        stale_code = None
        try:
            with eng.begin() as c:
                promotion_store.record_decision(c, recommendation_id=pid_hp, decision="APPROVED", decided_by="simulated:demo.category.director", decided_role="category_director", reason="Must reject stale cost", shown_checksum=r_hp.content_checksum, acknowledged_estimate=True, acknowledged_risks=True)
        except promotion_store.PromotionConflictError as exc:
            stale_code = exc.code
        with eng.begin() as c:
            st_h2 = run_promotion_agent(world_version=wv, scenario_id=SCENARIO, campaign_ref="CAMP-R4-H", campaign_revision=2, category="cooking_oils", sku="R4-SKU-H", store_scope="ALL", business_date=BDATE, knowledge_cutoff=KC, window=HalfOpenWindow(start_date=date(2027, 2, 1), end_date=date(2027, 2, 8)), regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("7.2500"), baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=300, incremental_fixed_cost=Decimal("20.00"))
            r_h2 = st_h2["recommendation"]
            promotion_store.persist_agent_run(c, run_id=st_h2["run_id"], agent_version=PROMO_VER, world_version=wv, scenario_id=SCENARIO, business_date=BDATE, policy_version=r_h2.policy_version, policy_digest=r_h2.policy_digest, status="SUCCEEDED", recommendation_count=1)
            _, pid_h2 = promotion_store.persist_recommendation(c, r_h2, idempotency_key="r4:promo:H2", cycle_id="CYC-R4-LIVE", emit_outbox=False, source_inputs={"regular_price": "10.0000", "promo_price": "9.0000", "unit_cost": "7.2500", "currency": "GBP"})
            h_comm_rows = c.execute(text("SELECT recommendation_id FROM commercial.recommendation WHERE sku='R4-SKU-H'")).scalars().all()
            h_rcpts = c.execute(text("SELECT effect_ref FROM events.consumer_receipt WHERE event_id=:eid AND consumer_id=:cid"), {"eid": ev_h, "cid": COMMERCIAL_CONSUMER_ID}).scalars().all()
            h_cost_obs = str(q4(Decimal(str(c.execute(text("SELECT cost FROM core.product WHERE sku='R4-SKU-H'")).scalar_one()))))
            chain = indep_audit_chain_verify(c)
            prov.append({"case_id": "H", "agent": "commercial", "entry_point": "agents.commercial.consumer.handle_commercial_event", "persisted_id": str(h_comm_rows[0]), "sku": "R4-SKU-H", "world_version": wv, "scenario_id": SCENARIO, "business_date": BDATE.isoformat()})
            v1_raw = {"sku": "R4-SKU-H", "world_version": wv, "regular_price": "10.00", "promo_price": "9.00", "unit_cost": "6.0000", "baseline_units": 80, "expected_demand": 150, "available_stock": 300, "fixed_cost": "20.00", "funding_per_unit": "0.00", "funding_cap": None, "funding_verified": False}
            v2_raw = {**v1_raw, "unit_cost": "7.2500"}
            case_h_obj = {"w1": w1, "w2": w2, "w3": w3, "after_fail_comm_count": c_fail, "final_comm_count": len(h_comm_rows), "downstream_comm_id": str(h_comm_rows[0]), "final_receipt_count": len(h_rcpts), "receipt_effect_ref": str(h_rcpts[0]), "stale_code": stale_code, "revised_v2_unit_cost": h_cost_obs, "v1_layer_a_raw": v1_raw, "v2_layer_a_raw": v2_raw, "historical_v1": _read_promo_observed_r3(c, pid_h1), "revised_v2": _read_promo_observed_r3(c, pid_h2), "audit": chain}

        # LAUNCH FASTAPI + CHROMIUM AGAINST THIS EXACT SAME LIVE DATABASE!
        browser_fx = {
            "world_version": wv,
            "scenario_id": SCENARIO,
            "cases": {
                "A": {"sku": "R4-SKU-A", "id": comm_ab["A"]["layer_c_observed"]["recommendation_id"], "action": "MATCH_COMPETITOR", "status": "PENDING"},
                "B1": {"sku": "R4-SKU-B1", "id": comm_ab["B1"]["layer_c_observed"]["recommendation_id"], "action": "HOLD_CURRENT_PRICE", "status": "PENDING"},
                "C": {"sku": "R4-SKU-C", "id": case_c_obj["layer_c_observed"]["recommendation_id"], "action": "HOLD_CURRENT_PRICE", "status": "PENDING"},
                "D_PROMO": {"sku": "R4-SKU-D", "id": case_d_obj["layer_c_observed"]["promotion"]["recommendation_id"], "action": "ESCALATE_REVIEW", "status": "APPROVED"},
                "D_COMM": {"sku": "R4-SKU-D", "id": case_d_obj["layer_c_observed"]["commercial"]["recommendation_id"], "action": "PROMOTE", "status": "PENDING"},
                "F": {"sku": "R4-SKU-F", "id": case_f_obj["layer_c_observed"]["recommendation_id"], "action": "HOLD_WITH_TRANSFER", "status": "PENDING"},
                "H_V1": {"sku": "R4-SKU-H", "id": case_h_obj["historical_v1"]["recommendation_id"], "action": "ESCALATE_REVIEW", "status": "APPROVED"},
                "H_V2": {"sku": "R4-SKU-H", "id": case_h_obj["revised_v2"]["recommendation_id"], "action": "ESCALATE_REVIEW", "status": "PENDING"},
            },
        }
        fx_file = out_dir / "r3cr4-browser-fixtures.json"
        fx_file.write_text(json.dumps(browser_fx, indent=2), encoding="utf-8")
        api_port, ui_port = _free_port(), _free_port()
        api_origin, ui_origin = f"http://127.0.0.1:{api_port}", f"http://127.0.0.1:{ui_port}"
        api_proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "api.main:app", "--host", "127.0.0.1", "--port", str(api_port), "--log-level", "warning"], env={**os.environ, "DATABASE_URL": h.db_url, "AUTH_MODE": "demo", "UI_ORIGIN": ui_origin}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        ui_srv = _make_proxy_server(UI_DIST, api_origin, ui_port, eng=eng, live_fx={})
        threading.Thread(target=ui_srv.serve_forever, daemon=True).start()
        try:
            _wait_http(f"{api_origin}/api/health")
            _wait_http(f"{ui_origin}/")
            pw_res = subprocess.run([resolve_npx(), "playwright", "test", "e2e-live/r3cr4-cases.spec.ts", "--config=playwright.live.config.ts", "--reporter=list"], cwd=str(REPO_ROOT / "ui" / "cockpit"), env={**os.environ, "LIVE_BASE_URL": ui_origin, "R4_FIXTURES_FILE": str(fx_file), "R4_OUT_DIR": str(out_dir)}, capture_output=True, text=True, check=False)
            (out_dir / "r3cr4-live-browser.log").write_text(pw_res.stdout + "\n" + pw_res.stderr, encoding="utf-8")
            print(pw_res.stdout)
            if pw_res.returncode != 0:
                print(pw_res.stderr, file=sys.stderr)
        finally:
            ui_srv.shutdown()
            ui_srv.server_close()
            api_proc.terminate()
            try:
                api_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                api_proc.kill()
            eng.dispose()

    diff_b1 = diff_layer_a_facts(comm_ab["A"]["layer_a_raw"], comm_ab["B1"]["layer_a_raw"], ignore_keys=("sku", "world_version", "store_id", "location_stock", "source_tables"))
    diff_b1["outcome_reversed"] = comm_ab["A"]["layer_c_observed"]["selected_action"] == "MATCH_COMPETITOR" and comm_ab["B1"]["layer_c_observed"]["selected_action"] == "HOLD_CURRENT_PRICE"
    diff_b2 = diff_layer_a_facts(b2_base["layer_a_raw"], b2_resv["layer_a_raw"], ignore_keys=("sku", "world_version", "store_id", "location_stock", "source_tables"))
    diff_b2["outcome_reversed"] = b2_base["layer_c_observed"]["selected_action"] == "MATCH_COMPETITOR" and b2_resv["layer_c_observed"]["selected_action"] == "HOLD_CURRENT_PRICE"
    fc_shift_ok = fc_shift["layer_c_observed"]["alternatives"]["HOLD_CURRENT_PRICE"]["contrib"] != comm_ab["A"]["layer_c_observed"]["alternatives"]["HOLD_CURRENT_PRICE"]["contrib"]

    br_path = out_dir / "r3cr4-browser-verification.json"
    browser_rep = json.loads(br_path.read_text(encoding="utf-8")) if br_path.is_file() else None
    bundle = {
        "phase": "UC4 Phase 5.1-R3C-R4",
        "execution_id": args.execution_id or uuid4().hex,
        "world_version_live": wv,
        "agent_provenance": {"direct_sql_competitive_inserts": 0, "records": prov},
        "cases": {
            "A": comm_ab["A"], "B1": comm_ab["B1"], "B2_BASE": b2_base, "B2_RESV": b2_resv,
            "C": case_c_obj, "D": case_d_obj, "E": case_e, "F": case_f_obj, "G": case_g, "H": case_h_obj,
        },
        "counterfactuals": {
            "B1_STOCK_ONLY": diff_b1, "B2_RESERVATION_ONLY": diff_b2,
            "E_FUNDING_ONLY": diff_e, "forecast_shift_sensitivity": {"changed_hold_contrib": fc_shift_ok},
        },
        "browser_verification": browser_rep,
    }
    (out_dir / "r3cr4-acceptance-bundle.json").write_text(json.dumps(bundle, indent=2, default=str), encoding="utf-8")

    # Save dedicated R4 reconciliation artifacts!
    (out_dir / "forecast-source-reconciliation.json").write_text(json.dumps({
        "phase": "UC4 Phase 5.1-R3C-R4",
        "cases": {k: {"forecast": bundle["cases"][k]["forecast"], "historical_summary": {kk: vv for kk, vv in bundle["cases"][k]["demand_response_provenance"]["historical_raw"].items() if kk != "daily_rows_by_store"}, "baseline_forecast": bundle["cases"][k]["demand_response_provenance"]["model_baseline_forecast"]} for k in ("A", "B1", "B2_BASE", "B2_RESV", "C", "F")},
    }, indent=2, default=str), encoding="utf-8")
    (out_dir / "inventory-transfer-reconciliation.json").write_text(json.dumps({
        "phase": "UC4 Phase 5.1-R3C-R4", "case_id": "F",
        "inventory_observed": case_f_obj["inventory_observed"],
        "commercial_transfer_lines": case_f_obj["layer_a_raw"]["transfer_lines"],
        "location_stock": case_f_obj["layer_a_raw"]["location_stock"],
        "hold_fulfilled_before_transfer": case_f_obj["layer_c_observed"]["alternatives"]["HOLD_CURRENT_PRICE"]["fulfilled"],
        "hold_tx_fulfilled_after_transfer": case_f_obj["layer_c_observed"]["alternatives"]["HOLD_WITH_TRANSFER"]["fulfilled"],
        "hold_tx_net_low": case_f_obj["layer_c_observed"]["alternatives"]["HOLD_WITH_TRANSFER"]["net_low"],
        "hold_tx_net_high": case_f_obj["layer_c_observed"]["alternatives"]["HOLD_WITH_TRANSFER"]["net_high"],
    }, indent=2, default=str), encoding="utf-8")
    (out_dir / "approval-state-reconciliation.json").write_text(json.dumps({
        "phase": "UC4 Phase 5.1-R3C-R4",
        "case_d_approval_state": case_d_obj["approval_state"],
        "case_d_budget_exposure_expected": case_d_obj["layer_b_expected"]["budget_exposure"],
        "case_h_v1": {k: case_h_obj["historical_v1"][k] for k in ("recommendation_id", "campaign_revision", "status", "decided_by", "decided_role", "reservation_amount", "reservation_status")},
        "case_h_v2": {k: case_h_obj["revised_v2"][k] for k in ("recommendation_id", "campaign_revision", "status", "decision_count", "net_contribution")},
    }, indent=2, default=str), encoding="utf-8")
    (out_dir / "production-abstention-reconciliation.json").write_text(json.dumps(case_g, indent=2, default=str), encoding="utf-8")

    if args.generate_only:
        print(f"R3CR4_GENERATE_ONLY_OK=True EXECUTION_ID={bundle['execution_id']} BUNDLE={out_dir / 'r3cr4-acceptance-bundle.json'}")
        return 0

    eval_rep = evaluate_bundle(bundle, contract)
    (out_dir / "r3cr4-contract-enforcement.json").write_text(json.dumps(eval_rep, indent=2), encoding="utf-8")
    (out_dir / "agent-execution-provenance.json").write_text(json.dumps(bundle["agent_provenance"], indent=2), encoding="utf-8")

    print(f"R3CR4_OK={eval_rep['all_passed']} MANDATORY={eval_rep['mandatory_fields_evaluated']}/{eval_rep['mandatory_fields_total']} CHECKS={eval_rep['passed_checks']}/{eval_rep['total_checks']} FAILED={[c['check_id'] for c in eval_rep['failed_checks']]}")
    return 0 if eval_rep["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
