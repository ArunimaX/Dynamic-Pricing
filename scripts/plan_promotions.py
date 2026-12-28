"""Category-level promotion portfolio planner CLI (Phase 5-FINAL, migration 023).

Usage:
    python -m scripts.plan_promotions --world-version w1 --scenario-id baseline \
        --category snacks --cycle-id CYC-2026-12 --business-date 2026-11-29 \
        --candidates-json candidates.json --dry-run
    python -m scripts.plan_promotions ... --persist
"""
from __future__ import annotations

import argparse
from datetime import UTC, date, datetime
from decimal import Decimal
import json
from pathlib import Path

from agents.promotion.data import load_promotion_evidence
from contracts.promotion import FundingTerms, HalfOpenWindow, PromotionCandidate
from engines.promotion import evaluate_candidate_eligibility
from infra.db import get_engine
from infra.promotion_portfolio import plan_and_persist_portfolio
from infra.settings import get_settings


def _build_candidates_from_db(conn, *, world_version: str, scenario_id: str, category: str, business_date: date, knowledge_cutoff: datetime, specs: list[dict]) -> list[PromotionCandidate]:
    out: list[PromotionCandidate] = []
    for sp in specs:
        sku = str(sp["sku"])
        ev = load_promotion_evidence(
            conn,
            sku=sku,
            world_version=world_version,
            scenario_id=scenario_id,
            business_date=business_date,
            knowledge_cutoff=knowledge_cutoff,
            store_scope=str(sp.get("store_scope", "ALL")),
        )
        if not ev.found or ev.regular_price is None or ev.unit_cost is None:
            continue
        if ev.category != category:
            raise ValueError(f"SKU_CATEGORY_MISMATCH: {sku} belongs to {ev.category}, not {category}")
        verified_db = [ft for ft in ev.funding_terms if ft.verified and ft.currency == ev.currency]
        funding = verified_db[0] if verified_db else FundingTerms(currency=ev.currency, verified=False)
        out.append(evaluate_candidate_eligibility(
            candidate_id=str(sp["candidate_id"]),
            sku=sku,
            category=ev.category,
            store_scope=str(sp.get("store_scope", "ALL")),
            window=HalfOpenWindow(
                start_date=date.fromisoformat(str(sp["window_start"])),
                end_date=date.fromisoformat(str(sp["window_end"])),
            ),
            regular_price=ev.regular_price,
            promo_price=Decimal(str(sp["promo_price"])),
            unit_cost=ev.unit_cost,
            baseline_fulfilled_units=int(sp["baseline_fulfilled_units"]),
            expected_demand_units=int(sp["expected_demand_units"]),
            available_stock_units=int(sp["available_stock_units"]),
            incremental_fixed_cost=Decimal(str(sp.get("incremental_fixed_cost", "0.00"))),
            cannibalization_cost=Decimal(str(sp.get("cannibalization_cost", "0.00"))),
            funding=funding,
            currency=ev.currency,
            price_match_active=ev.price_match_active,
        ))
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="Plan and optionally persist a cycle-aware category promotion portfolio.")
    ap.add_argument("--world-version", required=True)
    ap.add_argument("--scenario-id", default="baseline")
    ap.add_argument("--category", required=True)
    ap.add_argument("--cycle-id", default=None)
    ap.add_argument("--business-date", required=True)
    ap.add_argument("--candidates-json", required=True, help="JSON list of candidate demand/window specs grounded against DB master data")
    ap.add_argument("--budget-limit", default=None)
    ap.add_argument("--idempotency-key", default=None)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--persist", action="store_true")
    args = ap.parse_args()

    bdate = date.fromisoformat(args.business_date)
    kc = datetime.now(UTC)
    specs = json.loads(Path(args.candidates_json).read_text(encoding="utf-8"))
    if not isinstance(specs, list):
        raise ValueError("candidates-json must be a JSON array")

    eng = get_engine(get_settings().database_url)
    with eng.begin() as conn:
        cands = _build_candidates_from_db(
            conn,
            world_version=args.world_version,
            scenario_id=args.scenario_id,
            category=args.category,
            business_date=bdate,
            knowledge_cutoff=kc,
            specs=specs,
        )
        ikey = args.idempotency_key or f"cli-port:{args.world_version}:{args.scenario_id}:{args.category}:{args.cycle_id or 'legacy'}:{args.business_date}"
        res = plan_and_persist_portfolio(
            conn,
            world_version=args.world_version,
            scenario_id=args.scenario_id,
            category=args.category,
            business_date=bdate,
            knowledge_cutoff=kc,
            candidates=cands,
            cycle_id=args.cycle_id,
            budget_limit=Decimal(args.budget_limit) if args.budget_limit is not None else None,
            idempotency_key=ikey,
            persist=bool(args.persist),
        )
    print(json.dumps(res, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
