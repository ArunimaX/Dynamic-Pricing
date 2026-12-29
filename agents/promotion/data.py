"""PostgreSQL evidence loader for the Promotion Optimization Agent (Phase 5-R2).

Matches the ACTUAL migrated PostgreSQL schema:
  - core.product.cost, core.product.currency
  - facts.our_price.price
  - recs.recommendation (scope->>'sku', split_part(data_snapshot_id, '@', 1), proposal->>'recommended_option')
  - promotion.funding_term (scoped by SKU, world, scenario, currency, effective dates, cutoff)
  - promotion.historical_performance (scoped by SKU, world, scenario, store_scope, cutoff)

Never imports other agents or `mockworld`.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import Connection, text

from contracts.promotion import (
    DataClassification,
    FundingTerms,
    HalfOpenWindow,
    PromotionHistoricalRecord,
    PromotionMechanic,
)
from infra.planning_evidence import _resolve_location_stock_and_holds


def _business_cutoff_utc(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=UTC)


@dataclass(frozen=True)
class PromotionEvidenceBundle:
    found: bool
    sku: str
    world_version: str
    scenario_id: str
    business_date: date
    knowledge_cutoff: datetime
    category: str | None
    currency: str
    regular_price: Decimal | None
    unit_cost: Decimal | None
    funding_terms: tuple[FundingTerms, ...]
    historical_episodes: tuple[PromotionHistoricalRecord, ...]
    price_match_active: bool
    competitive_ref_id: str | None
    evidence_ids: tuple[str, ...]
    missing_reasons: tuple[str, ...] = ()
    available_stock_units: int | None = None
    expected_locations: tuple[str, ...] = ()
    observed_locations: tuple[str, ...] = ()
    missing_locations: tuple[str, ...] = ()
    stock_complete: bool = False
    stock_sources: tuple[str, ...] = ()


def load_promotion_evidence(
    conn: Connection,
    *,
    sku: str,
    world_version: str,
    scenario_id: str,
    business_date: date,
    knowledge_cutoff: datetime,
    store_scope: str = "ALL",
    campaign_id: UUID | None = None,
) -> PromotionEvidenceBundle:
    """Load strictly point-in-time promotion evidence for one SKU/world/scenario."""
    prod = conn.execute(
        text("""
            SELECT category, cost AS unit_cost, currency
            FROM core.product
            WHERE sku = :sku AND world_version = :wv
            LIMIT 1
        """),
        {"sku": sku, "wv": world_version},
    ).mappings().first()

    if prod is None:
        return PromotionEvidenceBundle(
            found=False, sku=sku, world_version=world_version, scenario_id=scenario_id,
            business_date=business_date, knowledge_cutoff=knowledge_cutoff,
            category=None, currency="GBP", regular_price=None, unit_cost=None,
            funding_terms=(), historical_episodes=(), price_match_active=False,
            competitive_ref_id=None, evidence_ids=(), missing_reasons=("PRODUCT_NOT_FOUND",),
        )

    currency = str(prod["currency"]).strip()
    ev_ids: list[str] = [f"core.product:{world_version}:{sku}"]
    missing: list[str] = []

    price_row = conn.execute(
        text("""
            SELECT price
            FROM facts.our_price
            WHERE sku = :sku AND world_version = :wv AND price_date <= :bd
            ORDER BY price_date DESC
            LIMIT 1
        """),
        {"sku": sku, "wv": world_version, "bd": business_date},
    ).scalar()
    reg_price = Decimal(str(price_row)) if price_row is not None else None
    if reg_price is None:
        missing.append("REGULAR_PRICE_MISSING")
    else:
        ev_ids.append(f"facts.our_price:{world_version}:{sku}:{business_date.isoformat()}")

    f_rows = conn.execute(
        text("""
            SELECT funding_id, campaign_id, supplier_name, per_unit_funding, cap_amount,
                   currency, verified, evidence_origin
            FROM promotion.funding_term
            WHERE sku = :sku AND world_version = :wv AND scenario_id = :sc
              AND currency = :cur
              AND valid_from <= :bd AND (valid_to IS NULL OR valid_to >= :bd)
              AND created_at <= :kc
              AND (campaign_id IS NULL OR campaign_id = :cid)
            ORDER BY verified DESC, (campaign_id IS NOT NULL) DESC, per_unit_funding DESC, funding_id
        """),
        {
            "sku": sku, "wv": world_version, "sc": scenario_id, "cur": currency,
            "bd": business_date, "kc": knowledge_cutoff, "cid": campaign_id,
        },
    ).mappings().all()
    funding: list[FundingTerms] = []
    for r in f_rows:
        funding.append(FundingTerms(
            funding_id=str(r["funding_id"]),
            supplier_name=str(r["supplier_name"]),
            per_unit_funding=Decimal(str(r["per_unit_funding"])),
            cap_amount=Decimal(str(r["cap_amount"])) if r["cap_amount"] is not None else None,
            currency=str(r["currency"]).strip(),
            verified=bool(r["verified"]),
            evidence_origin=(
                DataClassification(r["evidence_origin"])
                if r["evidence_origin"] in DataClassification._value2member_map_
                else DataClassification.ASSUMPTION
            ),
        ))
        ev_ids.append(f"promotion.funding_term:{r['funding_id']}")

    h_rows = conn.execute(
        text("""
            SELECT record_id, world_version, scenario_id, sku, store_scope, window_start, window_end,
                   mechanic, regular_price, effective_price, observed_units, observed_revenue,
                   stockout_exposed, knowledge_cutoff
            FROM promotion.historical_performance
            WHERE sku = :sku AND world_version = :wv AND scenario_id = :sc
              AND (store_scope = :scope OR store_scope = 'ALL')
              AND knowledge_cutoff <= :kc
              AND window_end <= :bd
            ORDER BY window_start DESC, record_id
            LIMIT 20
        """),
        {
            "sku": sku, "wv": world_version, "sc": scenario_id,
            "scope": store_scope, "kc": knowledge_cutoff, "bd": business_date,
        },
    ).mappings().all()
    hist: list[PromotionHistoricalRecord] = []
    for r in h_rows:
        hist.append(PromotionHistoricalRecord(
            record_id=UUID(str(r["record_id"])),
            world_version=str(r["world_version"]),
            scenario_id=str(r["scenario_id"]),
            sku=str(r["sku"]),
            store_scope=str(r["store_scope"]),
            window=HalfOpenWindow(start_date=r["window_start"], end_date=r["window_end"]),
            mechanic=PromotionMechanic(str(r["mechanic"])),
            regular_price=Decimal(str(r["regular_price"])),
            effective_price=Decimal(str(r["effective_price"])),
            observed_units=int(r["observed_units"]) if r["observed_units"] is not None else None,
            observed_revenue=Decimal(str(r["observed_revenue"])) if r["observed_revenue"] is not None else None,
            stockout_exposed=bool(r["stockout_exposed"]) if r["stockout_exposed"] is not None else None,
            knowledge_cutoff=r["knowledge_cutoff"],
        ))
        ev_ids.append(f"promotion.historical_performance:{r['record_id']}")

    # Scoped competitive recommendation resolver matching real recs.recommendation DDL
    comp_row = conn.execute(
        text("""
            SELECT id, action_type, proposal
            FROM recs.recommendation
            WHERE agent = 'competitive'
              AND scope->>'sku' = :sku
              AND split_part(data_snapshot_id, '@', 1) = :wv
              AND as_of_date <= :bd
              AND status IN ('PENDING', 'APPROVED')
              AND (expires_at IS NULL OR expires_at > :cutoff)
            ORDER BY as_of_date DESC, created_at DESC, id
            LIMIT 1
        """),
        {"sku": sku, "wv": world_version, "bd": business_date, "cutoff": _business_cutoff_utc(business_date)},
    ).mappings().first()

    pm_active = False
    comp_ref_id: str | None = None
    if comp_row is not None:
        comp_ref_id = str(comp_row["id"])
        ev_ids.append(f"recs.recommendation:{comp_ref_id}")
        prop = comp_row["proposal"]
        opt = prop.get("recommended_option") if isinstance(prop, dict) else None
        if str(opt or "").upper() in ("MATCH", "BEAT"):
            pm_active = True

    # Resolve authoritative stock via shared ledger-then-snapshot hierarchy (R01/D02).
    # For ALL-store scope, NEVER treat partial store coverage as complete national inventory.
    available_stock_units: int | None = None
    expected_locs: list[str] = []
    observed_locs: list[str] = []
    missing_locs: list[str] = []
    stock_srcs: list[str] = []
    stock_complete = False

    if store_scope.upper() == "ALL":
        expected_locs = [
            str(r[0])
            for r in conn.execute(
                text("SELECT store_id FROM core.store WHERE world_version = :wv ORDER BY store_id"),
                {"wv": world_version},
            ).all()
        ]
        if not expected_locs:
            missing.append("NO_STORES_FOUND")
    else:
        store_exists = conn.execute(
            text("SELECT 1 FROM core.store WHERE store_id = :sid AND world_version = :wv LIMIT 1"),
            {"sid": store_scope, "wv": world_version},
        ).scalar()
        if store_exists is None:
            missing.append("LOCATION_NOT_FOUND")
            missing_locs.append(store_scope)
        else:
            expected_locs = [store_scope]

    total_usable = 0
    for sid in expected_locs:
        phys, resv, comm_out, src_lbl = _resolve_location_stock_and_holds(
            conn,
            sku=sku,
            location_id=sid,
            world_version=world_version,
            scenario_id=scenario_id,
            origin_date=business_date,
        )
        if phys is not None:
            observed_locs.append(sid)
            if src_lbl:
                stock_srcs.append(f"{sid}:{src_lbl}")
            total_usable += max(0, phys - resv - comm_out)
        else:
            missing_locs.append(sid)

    if expected_locs and len(missing_locs) == 0:
        stock_complete = True
        available_stock_units = total_usable
        ev_ids.append(f"inventory.usable_atp:{world_version}:{sku}:{store_scope}:{business_date.isoformat()}")
    elif expected_locs and observed_locs:
        missing.append("INCOMPLETE_STOCK_COVERAGE")
    elif expected_locs and not observed_locs:
        missing.append("INVENTORY_EVIDENCE_MISSING")

    return PromotionEvidenceBundle(
        found=True,
        sku=sku,
        world_version=world_version,
        scenario_id=scenario_id,
        business_date=business_date,
        knowledge_cutoff=knowledge_cutoff,
        category=str(prod["category"]),
        currency=currency,
        regular_price=reg_price,
        unit_cost=Decimal(str(prod["unit_cost"])) if prod["unit_cost"] is not None else None,
        funding_terms=tuple(funding),
        historical_episodes=tuple(hist),
        price_match_active=pm_active,
        competitive_ref_id=comp_ref_id,
        evidence_ids=tuple(ev_ids),
        missing_reasons=tuple(missing),
        available_stock_units=available_stock_units,
        expected_locations=tuple(expected_locs),
        observed_locations=tuple(observed_locs),
        missing_locations=tuple(missing_locs),
        stock_complete=stock_complete,
        stock_sources=tuple(stock_srcs),
    )
