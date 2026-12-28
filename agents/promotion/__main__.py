"""CLI for the Promotion Optimization Agent (Phase 5-R2).

Supports mutually exclusive --dry-run and --persist, DB-backed evidence via --use-db
(`load_promotion_evidence`), explicit --currency, and deterministic semantic replay keys.
"""
from __future__ import annotations

import argparse
from datetime import UTC, date, datetime
from decimal import Decimal
import json

from agents.promotion.data import load_promotion_evidence
from agents.promotion.graph import AGENT_VERSION, run_promotion_agent
from contracts.promotion import FundingTerms, HalfOpenWindow
from infra import promotion_store
from infra.db import get_engine
from infra.settings import get_settings


def main() -> None:
    ap = argparse.ArgumentParser(description="Run Promotion Optimization Agent (Phase 5-R2)")
    ap.add_argument("--world-version", required=True)
    ap.add_argument("--scenario-id", default="baseline")
    ap.add_argument("--campaign-ref", required=True)
    ap.add_argument("--category", required=True)
    ap.add_argument("--sku", required=True)
    ap.add_argument("--store-scope", default="ALL")
    ap.add_argument("--business-date", required=True)
    ap.add_argument("--window-start", required=True)
    ap.add_argument("--window-end", required=True)
    ap.add_argument("--regular-price", default=None)
    ap.add_argument("--promo-price", required=True)
    ap.add_argument("--unit-cost", default=None)
    ap.add_argument("--currency", default="GBP")
    ap.add_argument("--baseline-units", type=int, required=True)
    ap.add_argument("--demand-units", type=int, required=True)
    ap.add_argument("--stock-units", type=int, required=True)
    ap.add_argument("--fixed-cost", default="0.00")
    ap.add_argument("--cannibalization-cost", default="0.00")
    ap.add_argument("--funding-per-unit", default="0.00")
    ap.add_argument("--funding-cap", default=None)
    ap.add_argument("--funding-verified", action="store_true")
    ap.add_argument("--generate-grid", action="store_true", help="Evaluate bounded discount/duration candidate grid")
    ap.add_argument("--grid-demand-json", default=None, help="JSON object mapping discount pct strings to forecast units")
    ap.add_argument("--use-db", action="store_true", help="Load scoped evidence from PostgreSQL via load_promotion_evidence")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--persist", action="store_true")
    args = ap.parse_args()

    bdate = date.fromisoformat(args.business_date)
    kc = datetime.now(UTC)
    ev_ids: tuple[str, ...] = ()
    pm_active = False
    reg_p = Decimal(args.regular_price) if args.regular_price is not None else None
    unit_c = Decimal(args.unit_cost) if args.unit_cost is not None else None
    currency = args.currency

    if args.use_db:
        eng = get_engine(get_settings().database_url)
        with eng.connect() as conn:
            ev = load_promotion_evidence(
                conn,
                sku=args.sku,
                world_version=args.world_version,
                scenario_id=args.scenario_id,
                business_date=bdate,
                knowledge_cutoff=kc,
                store_scope=args.store_scope,
            )
        if not ev.found:
            raise ValueError(f"PRODUCT_NOT_FOUND_IN_DB: {args.sku} / {args.world_version}")
        ev_ids = ev.evidence_ids
        pm_active = ev.price_match_active
        currency = ev.currency
        # Authoritative DB precedence: DB values override CLI arguments when --use-db is set
        if ev.category is not None:
            args.category = ev.category
        if ev.regular_price is not None:
            reg_p = ev.regular_price
        if ev.unit_cost is not None:
            unit_c = ev.unit_cost
        if args.funding_verified:
            verified_db = [ft for ft in ev.funding_terms if ft.verified and ft.currency == currency]
            if not verified_db:
                raise ValueError("UNVERIFIED_DB_FUNDING: --funding-verified requires a verified promotion.funding_term row when --use-db is set")

    if reg_p is None or unit_c is None:
        raise ValueError("regular_price and unit_cost must be supplied or resolved via --use-db")

    st = run_promotion_agent(
        world_version=args.world_version,
        scenario_id=args.scenario_id,
        campaign_ref=args.campaign_ref,
        category=args.category,
        sku=args.sku,
        store_scope=args.store_scope,
        business_date=bdate,
        knowledge_cutoff=kc,
        window=HalfOpenWindow(
            start_date=date.fromisoformat(args.window_start),
            end_date=date.fromisoformat(args.window_end),
        ),
        regular_price=reg_p,
        promo_price=Decimal(args.promo_price),
        unit_cost=unit_c,
        baseline_fulfilled_units=args.baseline_units,
        expected_demand_units=args.demand_units,
        available_stock_units=args.stock_units,
        incremental_fixed_cost=Decimal(args.fixed_cost),
        cannibalization_cost=Decimal(args.cannibalization_cost),
        funding=FundingTerms(
            per_unit_funding=Decimal(args.funding_per_unit),
            cap_amount=Decimal(args.funding_cap) if args.funding_cap is not None else None,
            verified=args.funding_verified,
            currency=currency,
        ),
        price_match_active=pm_active,
        evidence_ids=ev_ids,
        generate_grid=args.generate_grid,
        grid_demand_by_discount=(
            json.loads(args.grid_demand_json)
            if args.grid_demand_json
            else None
        ),
    )
    rec = st["recommendation"]
    if args.persist:
        eng = get_engine(get_settings().database_url)
        # Deterministic semantic idempotency key (never UUID!)
        sem_key = f"cli:{rec.world_version}:{rec.scenario_id}:{rec.campaign_ref}:rev{rec.campaign_revision}:{rec.sku}:{rec.store_scope}:{rec.evidence_fingerprint[:24]}"
        with eng.begin() as conn:
            promotion_store.persist_agent_run(
                conn,
                run_id=st["run_id"],
                agent_version=AGENT_VERSION,
                world_version=rec.world_version,
                scenario_id=rec.scenario_id,
                business_date=rec.business_date,
                policy_version=rec.policy_version,
                policy_digest=rec.policy_digest,
                status=st["status"],
                recommendation_count=1,
            )
            created, rid = promotion_store.persist_recommendation(conn, rec, idempotency_key=sem_key)
            out = {"persisted": True, "created": created, "recommendation_id": str(rid), "idempotency_key": sem_key}
    else:
        out = {"persisted": False, "dry_run": True}

    out.update({
        "action": rec.action.value,
        "currency": rec.currency,
        "used_db_evidence": bool(args.use_db),
        "evidence_ids": list(rec.evidence_ids),
        "net_contribution": str(rec.net_contribution),
        "delta_vs_baseline": str(rec.delta_vs_baseline),
        "break_even_units": rec.break_even_units,
        "impact_classification": rec.impact_classification,
        "execution_status": rec.execution_status,
        "content_checksum": rec.content_checksum,
    })
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
