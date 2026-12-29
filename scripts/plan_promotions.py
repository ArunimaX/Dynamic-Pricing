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

from sqlalchemy import text

from agents.promotion.data import load_promotion_evidence
from contracts.promotion import FundingTerms, HalfOpenWindow, PromotionCandidate
from engines.promotion import evaluate_candidate_eligibility, load_promotion_policy
from infra.db import get_engine
from infra.promotion_portfolio import (
    compute_caller_intent_fingerprint,
    lookup_portfolio_replay,
    plan_and_persist_portfolio,
)
from infra.settings import get_settings


def _require_nonneg_int(val: object, field: str, *, allow_none: bool = False) -> int | None:
    if val is None:
        if allow_none:
            return None
        raise ValueError(f"INVALID_QUANTITY: {field} is required")
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ValueError(f"INVALID_QUANTITY: {field}={val!r} must be a non-negative integer")
    return val


def _build_candidates_from_db(
    conn,
    *,
    world_version: str,
    scenario_id: str,
    category: str,
    business_date: date,
    knowledge_cutoff: datetime,
    specs: list[dict],
    source_inputs_out: dict[str, dict] | None = None,
    conservative_demand_out: dict[str, int] | None = None,
    upside_demand_out: dict[str, int] | None = None,
) -> list[PromotionCandidate]:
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
        if not ev.stock_complete or ev.available_stock_units is None:
            raise ValueError(f"INSUFFICIENT_INVENTORY_EVIDENCE: {sku} ({sp.get('store_scope', 'ALL')}) missing={list(ev.missing_reasons)}")
        raw_caller_stock = _require_nonneg_int(sp.get("available_stock_units"), "available_stock_units", allow_none=True)
        base_units = _require_nonneg_int(sp.get("baseline_fulfilled_units"), "baseline_fulfilled_units")
        exp_units = _require_nonneg_int(sp.get("expected_demand_units"), "expected_demand_units")
        cons_units = _require_nonneg_int(sp.get("conservative_demand_units"), "conservative_demand_units", allow_none=True)
        ups_units = _require_nonneg_int(sp.get("upside_demand_units"), "upside_demand_units", allow_none=True)
        assert base_units is not None and exp_units is not None
        eff_stock = (
            min(raw_caller_stock, ev.available_stock_units)
            if raw_caller_stock is not None
            else ev.available_stock_units
        )
        verified_db = [ft for ft in ev.funding_terms if ft.verified and ft.currency == ev.currency]
        funding = verified_db[0] if verified_db else FundingTerms(currency=ev.currency, verified=False)
        cid_s = str(sp["candidate_id"])
        if conservative_demand_out is not None and cons_units is not None:
            conservative_demand_out[cid_s] = cons_units
        if upside_demand_out is not None and ups_units is not None:
            upside_demand_out[cid_s] = ups_units
        if source_inputs_out is not None:
            source_inputs_out[cid_s] = {
                "regular_price": str(Decimal(str(ev.regular_price)).quantize(Decimal("0.0001"))),
                "promo_price": str(Decimal(str(sp["promo_price"])).quantize(Decimal("0.0001"))),
                "unit_cost": str(Decimal(str(ev.unit_cost)).quantize(Decimal("0.0001"))),
                "currency": ev.currency,
                "funding_id": funding.funding_id,
                "funding_verified": bool(funding.verified),
                "funding_per_unit": str(Decimal(str(funding.per_unit_funding)).quantize(Decimal("0.0001"))),
                "funding_cap": str(Decimal(str(funding.cap_amount)).quantize(Decimal("0.0001"))) if funding.cap_amount is not None else None,
            }
        out.append(evaluate_candidate_eligibility(
            candidate_id=cid_s,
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
            baseline_fulfilled_units=base_units,
            expected_demand_units=exp_units,
            conservative_demand_units=cons_units,
            upside_demand_units=ups_units,
            available_stock_units=eff_stock,
            incremental_fixed_cost=Decimal(str(sp.get("incremental_fixed_cost", "0.00"))),
            cannibalization_cost=Decimal(str(sp.get("cannibalization_cost", "0.00"))),
            funding=funding,
            currency=ev.currency,
            price_match_active=ev.price_match_active,
        ))
    return out


def _discover_category_skus(conn, *, world_version: str, scenario_id: str, category: str, business_date: date, knowledge_cutoff: datetime) -> dict[str, object]:
    """R05/D06/D07: Discover authoritative category SKUs and build candidates ONLY when valid promotion.response_evidence exists."""
    skus = [
        str(r[0])
        for r in conn.execute(
            text("SELECT sku FROM core.product WHERE world_version = :wv AND category = :cat ORDER BY sku"),
            {"wv": world_version, "cat": category},
        ).all()
    ]
    discovered: list[dict[str, object]] = []
    insufficient: list[dict[str, object]] = []
    built_candidates: list[PromotionCandidate] = []
    provenance_by_cid: dict[str, dict[str, object]] = {}
    source_inputs_by_cid: dict[str, dict[str, object]] = {}
    for sku in skus:
        resp_rows = conn.execute(
            text("""
                SELECT DISTINCT ON (store_scope, window_start, window_end, discount_pct)
                       evidence_id, store_scope, window_start, window_end, duration_days,
                       discount_pct, baseline_units, expected_demand, incremental_fixed_cost,
                       model_version, evidence_origin, knowledge_cutoff
                FROM promotion.response_evidence
                WHERE world_version = :wv AND scenario_id = :sc AND sku = :sku
                  AND knowledge_cutoff <= :kc
                  AND window_end > :bd
                ORDER BY store_scope, window_start, window_end, discount_pct,
                         knowledge_cutoff DESC, created_at DESC, model_version DESC, evidence_id DESC
            """),
            {"wv": world_version, "sc": scenario_id, "sku": sku, "kc": knowledge_cutoff, "bd": business_date},
        ).mappings().all()

        ev = load_promotion_evidence(
            conn,
            sku=sku,
            world_version=world_version,
            scenario_id=scenario_id,
            business_date=business_date,
            knowledge_cutoff=knowledge_cutoff,
            store_scope="ALL",
        )
        if not resp_rows:
            entry = {
                "sku": sku,
                "category": ev.category,
                "currency": ev.currency,
                "regular_price": str(ev.regular_price) if ev.regular_price is not None else None,
                "unit_cost": str(ev.unit_cost) if ev.unit_cost is not None else None,
                "available_stock_units": ev.available_stock_units,
                "stock_complete": ev.stock_complete,
                "price_match_active": ev.price_match_active,
                "verified_funding_terms": len([ft for ft in ev.funding_terms if ft.verified]),
                "historical_episode_count": len(ev.historical_episodes),
                "status": "INSUFFICIENT_PROMOTION_RESPONSE_EVIDENCE",
                "missing_reasons": list(ev.missing_reasons) + ["PROMOTION_RESPONSE_FORECAST_MISSING"],
            }
            discovered.append(entry)
            insufficient.append(entry)
            continue

        built_for_sku = 0
        for rr in resp_rows:
            scope = str(rr["store_scope"])
            sev = ev if scope == "ALL" else load_promotion_evidence(
                conn,
                sku=sku,
                world_version=world_version,
                scenario_id=scenario_id,
                business_date=business_date,
                knowledge_cutoff=knowledge_cutoff,
                store_scope=scope,
            )
            if not sev.found or sev.regular_price is None or sev.unit_cost is None or not sev.stock_complete or sev.available_stock_units is None:
                continue
            disc = Decimal(str(rr["discount_pct"]))
            promo_p = (sev.regular_price * (Decimal("1") - disc / Decimal("100"))).quantize(Decimal("0.01"))
            if promo_p >= sev.regular_price or promo_p <= Decimal("0"):
                continue
            verified_db = [ft for ft in sev.funding_terms if ft.verified and ft.currency == sev.currency]
            funding = verified_db[0] if verified_db else FundingTerms(currency=sev.currency, verified=False)
            cid = f"DISC-{sku}-{scope}-{rr['window_start']}-d{rr['duration_days']}-disc{disc.normalize()}-p{promo_p}"
            cand = evaluate_candidate_eligibility(
                candidate_id=cid,
                sku=sku,
                category=category,
                store_scope=scope,
                window=HalfOpenWindow(start_date=rr["window_start"], end_date=rr["window_end"]),
                regular_price=sev.regular_price,
                promo_price=promo_p,
                unit_cost=sev.unit_cost,
                baseline_fulfilled_units=int(rr["baseline_units"]),
                expected_demand_units=int(rr["expected_demand"]),
                available_stock_units=sev.available_stock_units,
                incremental_fixed_cost=Decimal(str(rr["incremental_fixed_cost"])),
                funding=funding,
                currency=sev.currency,
                price_match_active=sev.price_match_active,
            )
            built_candidates.append(cand)
            source_inputs_by_cid[cid] = {
                "regular_price": str(Decimal(str(sev.regular_price)).quantize(Decimal("0.0001"))),
                "promo_price": str(Decimal(str(promo_p)).quantize(Decimal("0.0001"))),
                "unit_cost": str(Decimal(str(sev.unit_cost)).quantize(Decimal("0.0001"))),
                "currency": sev.currency,
                "funding_id": funding.funding_id,
                "funding_verified": bool(funding.verified),
                "funding_per_unit": str(Decimal(str(funding.per_unit_funding)).quantize(Decimal("0.0001"))),
                "funding_cap": str(Decimal(str(funding.cap_amount)).quantize(Decimal("0.0001"))) if funding.cap_amount is not None else None,
            }
            provenance_by_cid[cid] = {
                "evidence_id": str(rr["evidence_id"]),
                "model_version": str(rr["model_version"]),
                "evidence_origin": str(rr["evidence_origin"]),
                "knowledge_cutoff": rr["knowledge_cutoff"].isoformat(),
                "discount_pct": str(disc),
                "sku": sku,
                "store_scope": scope,
                "window_start": rr["window_start"].isoformat(),
                "window_end": rr["window_end"].isoformat(),
                "duration_days": int(rr["duration_days"]),
                "baseline_units": int(rr["baseline_units"]),
                "expected_demand": int(rr["expected_demand"]),
                "funding_evidence_ids": [ft.funding_id for ft in verified_db if ft.funding_id],
            }
            built_for_sku += 1

        if built_for_sku == 0:
            entry = {
                "sku": sku,
                "category": ev.category,
                "status": "INSUFFICIENT_INVENTORY_EVIDENCE" if not ev.stock_complete else "INSUFFICIENT_CANDIDATE_EVIDENCE",
                "missing_reasons": list(ev.missing_reasons),
            }
            discovered.append(entry)
            insufficient.append(entry)
        else:
            discovered.append({
                "sku": sku,
                "category": ev.category,
                "currency": ev.currency,
                "available_stock_units": ev.available_stock_units,
                "stock_complete": ev.stock_complete,
                "candidates_built": built_for_sku,
                "evidence_origins": sorted({str(rr["evidence_origin"]) for rr in resp_rows}),
                "status": "READY",
            })

    return {
        "mode": "discover",
        "world_version": world_version,
        "scenario_id": scenario_id,
        "category": category,
        "business_date": business_date.isoformat(),
        "sku_count": len(skus),
        "candidates_built": len(built_candidates),
        "insufficient_evidence_count": len(insufficient),
        "discovered_skus": discovered,
        "_candidates": built_candidates,
        "_provenance": provenance_by_cid,
        "_source_inputs": source_inputs_by_cid,
        "execution_status": "DISABLED_NO_PROMOTION_EXECUTED",
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Plan and optionally persist a cycle-aware category promotion portfolio.")
    ap.add_argument("--world-version", required=True)
    ap.add_argument("--scenario-id", default="baseline")
    ap.add_argument("--category", required=True)
    ap.add_argument("--cycle-id", default=None)
    ap.add_argument("--business-date", required=True)
    ap.add_argument("--knowledge-cutoff", default=None, help="Optional explicit ISO-8601 knowledge cutoff (included in request fingerprint only when provided)")
    ap.add_argument("--candidates-json", default=None, help="JSON list of candidate demand/window specs grounded against DB master data")
    ap.add_argument("--discover", action="store_true", help="Discover eligible category SKUs from DB without fabricating promotion demand")
    ap.add_argument("--budget-limit", default=None)
    ap.add_argument("--idempotency-key", default=None)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--persist", action="store_true")
    args = ap.parse_args()

    bdate = date.fromisoformat(args.business_date)
    explicit_kc = (
        datetime.fromisoformat(args.knowledge_cutoff.replace("Z", "+00:00")).astimezone(UTC)
        if args.knowledge_cutoff
        else None
    )
    kc = explicit_kc if explicit_kc is not None else datetime.now(UTC)
    eng = get_engine(get_settings().database_url)

    _, pol_digest = load_promotion_policy()
    if args.discover:
        ikey = args.idempotency_key or f"cli-disc:{args.world_version}:{args.scenario_id}:{args.category}:{args.cycle_id or 'legacy'}:{args.business_date}"
        intent_fp = compute_caller_intent_fingerprint(
            mode="discover",
            world_version=args.world_version,
            scenario_id=args.scenario_id,
            category=args.category,
            cycle_id=args.cycle_id,
            business_date=bdate,
            explicit_knowledge_cutoff=explicit_kc,
            budget_limit=Decimal(args.budget_limit) if args.budget_limit is not None else None,
            policy_digest=pol_digest,
        )
        with eng.begin() as conn:
            if args.persist:
                replayed = lookup_portfolio_replay(
                    conn,
                    world_version=args.world_version,
                    scenario_id=args.scenario_id,
                    category=args.category,
                    idempotency_key=ikey,
                    request_fingerprint=intent_fp,
                )
                if replayed is not None:
                    ds = replayed.get("discovery_summary") or {}
                    print(json.dumps({
                        "mode": "discover",
                        "world_version": args.world_version,
                        "scenario_id": args.scenario_id,
                        "category": args.category,
                        "business_date": bdate.isoformat(),
                        "sku_count": ds.get("sku_count"),
                        "candidates_built": ds.get("candidates_built"),
                        "insufficient_evidence_count": ds.get("insufficient_evidence_count"),
                        "discovered_skus": ds.get("discovered_skus"),
                        "portfolio": {k: v for k, v in replayed.items() if k != "discovery_summary"},
                        "execution_status": "DISABLED_NO_PROMOTION_EXECUTED",
                    }, indent=2, sort_keys=True))
                    return
            out = _discover_category_skus(
                conn,
                world_version=args.world_version,
                scenario_id=args.scenario_id,
                category=args.category,
                business_date=bdate,
                knowledge_cutoff=kc,
            )
            cands = out.pop("_candidates", [])
            prov = out.pop("_provenance", {})
            disc_src_inputs = out.pop("_source_inputs", {})
            disc_summary = {
                "sku_count": out["sku_count"],
                "candidates_built": out["candidates_built"],
                "insufficient_evidence_count": out["insufficient_evidence_count"],
                "discovered_skus": out["discovered_skus"],
            }
            if args.persist:
                if not cands:
                    raise ValueError("DISCOVERY_INSUFFICIENT_EVIDENCE: --discover without grounded promotion.response_evidence supports --dry-run inspection only")
                out["portfolio"] = plan_and_persist_portfolio(
                    conn,
                    world_version=args.world_version,
                    scenario_id=args.scenario_id,
                    category=args.category,
                    business_date=bdate,
                    knowledge_cutoff=kc,
                    explicit_knowledge_cutoff=explicit_kc,
                    caller_intent_fingerprint=intent_fp,
                    provenance_by_candidate_id=prov,
                    source_inputs_by_candidate_id=disc_src_inputs,
                    discovery_summary=disc_summary,
                    candidates=cands,
                    cycle_id=args.cycle_id,
                    budget_limit=Decimal(args.budget_limit) if args.budget_limit is not None else None,
                    idempotency_key=ikey,
                    persist=True,
                )
            elif cands:
                out["portfolio"] = plan_and_persist_portfolio(
                    conn,
                    world_version=args.world_version,
                    scenario_id=args.scenario_id,
                    category=args.category,
                    business_date=bdate,
                    knowledge_cutoff=kc,
                    explicit_knowledge_cutoff=explicit_kc,
                    caller_intent_fingerprint=intent_fp,
                    provenance_by_candidate_id=prov,
                    source_inputs_by_candidate_id=disc_src_inputs,
                    candidates=cands,
                    cycle_id=args.cycle_id,
                    budget_limit=Decimal(args.budget_limit) if args.budget_limit is not None else None,
                    idempotency_key=ikey,
                    persist=False,
                )
        print(json.dumps(out, indent=2, sort_keys=True))
        return

    if not args.candidates_json:
        raise ValueError("Either --discover or --candidates-json is required")
    specs = json.loads(Path(args.candidates_json).read_text(encoding="utf-8"))
    if not isinstance(specs, list):
        raise ValueError("candidates-json must be a JSON array")

    ikey = args.idempotency_key or f"cli-port:{args.world_version}:{args.scenario_id}:{args.category}:{args.cycle_id or 'legacy'}:{args.business_date}"
    intent_fp = compute_caller_intent_fingerprint(
        mode="candidates_json",
        world_version=args.world_version,
        scenario_id=args.scenario_id,
        category=args.category,
        cycle_id=args.cycle_id,
        business_date=bdate,
        explicit_knowledge_cutoff=explicit_kc,
        budget_limit=Decimal(args.budget_limit) if args.budget_limit is not None else None,
        raw_specs=specs,
        policy_digest=pol_digest,
    )
    with eng.begin() as conn:
        if args.persist:
            replayed = lookup_portfolio_replay(
                conn,
                world_version=args.world_version,
                scenario_id=args.scenario_id,
                category=args.category,
                idempotency_key=ikey,
                request_fingerprint=intent_fp,
            )
            if replayed is not None:
                print(json.dumps(replayed, indent=2, sort_keys=True))
                return
        src_in_map: dict[str, dict] = {}
        cons_dem_map: dict[str, int] = {}
        ups_dem_map: dict[str, int] = {}
        cands = _build_candidates_from_db(
            conn,
            world_version=args.world_version,
            scenario_id=args.scenario_id,
            category=args.category,
            business_date=bdate,
            knowledge_cutoff=kc,
            specs=specs,
            source_inputs_out=src_in_map,
            conservative_demand_out=cons_dem_map,
            upside_demand_out=ups_dem_map,
        )
        res = plan_and_persist_portfolio(
            conn,
            world_version=args.world_version,
            scenario_id=args.scenario_id,
            category=args.category,
            business_date=bdate,
            knowledge_cutoff=kc,
            explicit_knowledge_cutoff=explicit_kc,
            caller_intent_fingerprint=intent_fp,
            source_inputs_by_candidate_id=src_in_map,
            conservative_demand_by_candidate_id=cons_dem_map or None,
            upside_demand_by_candidate_id=ups_dem_map or None,
            candidates=cands,
            cycle_id=args.cycle_id,
            budget_limit=Decimal(args.budget_limit) if args.budget_limit is not None else None,
            idempotency_key=ikey,
            persist=bool(args.persist),
        )
    print(json.dumps(res, indent=2, sort_keys=True))


if __name__ == "__main__":
    import sys
    from infra.promotion_store import PromotionConflictError
    try:
        main()
    except PromotionConflictError as exc:
        print(json.dumps({"error_code": exc.code, "message": str(exc), "reason_codes": exc.reason_codes}), file=sys.stderr)
        raise SystemExit(1) from exc
