"""PostgreSQL-backed evidence loader for the Commodity Intelligence Agent (Phase 3E)."""
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import Connection, text

from contracts.commodity import EvidenceOrigin, NormalizedQuote, ProductExposure


@dataclass(frozen=True)
class CommodityEvidenceBundle:
    found: bool
    commodity_id: str
    sku: str
    world_version: str
    business_date: date
    previous_unit_cost: Decimal | None
    retail_price: Decimal | None
    exposure: ProductExposure | None
    quotes: list[NormalizedQuote]
    source_quote_ids: list[UUID]
    fx_quote_id: UUID | None
    missing_reasons: tuple[str, ...]


def load_commodity_evidence(
    conn: Connection,
    *,
    commodity_id: str,
    sku: str,
    world_version: str,
    business_date: date,
    knowledge_cutoff: datetime | None = None,
) -> CommodityEvidenceBundle:
    missing: list[str] = []
    prod = conn.execute(text("""
        SELECT cost FROM core.product WHERE sku = :sku AND world_version = :wv
    """), {"sku": sku, "wv": world_version}).mappings().first()
    if prod is None:
        return CommodityEvidenceBundle(
            found=False, commodity_id=commodity_id, sku=sku, world_version=world_version,
            business_date=business_date, previous_unit_cost=None, retail_price=None,
            exposure=None, quotes=[], source_quote_ids=[], fx_quote_id=None,
            missing_reasons=(f"MISSING_PRODUCT:{sku}:{world_version}",),
        )
    unit_cost = Decimal(str(prod["cost"]))
    price_val = conn.execute(text("""
        SELECT price FROM facts.our_price
        WHERE sku = :sku AND world_version = :wv AND price_date <= :bd
        ORDER BY price_date DESC LIMIT 1
    """), {"sku": sku, "wv": world_version, "bd": business_date}).scalar()
    retail_price = Decimal(str(price_val)) if price_val is not None else None

    exp_row = conn.execute(text("""
        SELECT * FROM commodity.product_exposure
        WHERE sku = :sku AND commodity_id = :cid
          AND valid_from <= :bd AND (valid_to IS NULL OR valid_to >= :bd)
        ORDER BY valid_from DESC, exposure_id
        LIMIT 1
    """), {"sku": sku, "cid": commodity_id, "bd": business_date}).mappings().first()
    exposure = (
        ProductExposure(
            exposure_id=str(exp_row["exposure_id"]),
            sku=str(exp_row["sku"]),
            commodity_id=str(exp_row["commodity_id"]),
            exposure_basis=exp_row["exposure_basis"],
            material_qty_per_unit=Decimal(str(exp_row["material_qty_per_unit"])),
            measurement_unit=str(exp_row["measurement_unit"]),
            yield_factor=Decimal(str(exp_row["yield_factor"])),
            processing_loss_pct=Decimal(str(exp_row["processing_loss_pct"])),
            exposure_fraction=Decimal(str(exp_row["exposure_fraction"])),
            supplier_pass_through=Decimal(str(exp_row["supplier_pass_through"])),
            procurement_lag_days=int(exp_row["procurement_lag_days"]),
            hedged_fraction=Decimal(str(exp_row["hedged_fraction"])),
            fixed_price_fraction=Decimal(str(exp_row["fixed_price_fraction"])),
            contract_ref=exp_row["contract_ref"],
            valid_from=exp_row["valid_from"],
            valid_to=exp_row["valid_to"],
            evidence_origin=EvidenceOrigin(exp_row["evidence_origin"]),
            assumption_status=exp_row["assumption_status"],
        )
        if exp_row is not None
        else None
    )
    if exposure is None:
        missing.append(f"MISSING_EXPOSURE:{sku}:{commodity_id}")

    kc_clause = "AND published_at <= :kc AND ingested_at <= :kc"
    params = {"cid": commodity_id, "bd": business_date}
    params["kc"] = knowledge_cutoff or datetime.combine(business_date, datetime.max.time(), tzinfo=UTC)
    q_rows = conn.execute(text(f"""
        SELECT DISTINCT ON (source_id, source_obs_id)
               quote_id, commodity_id, effective_at, price, currency, unit,
               normalized_price_gbp, canonical_unit, fx_quote_id, fx_rate_applied,
               conversion_method
        FROM commodity.market_quote
        WHERE commodity_id = :cid
          AND status = 'VALID'
          AND normalized_price_gbp IS NOT NULL
          AND (effective_at AT TIME ZONE 'UTC')::date <= :bd
          {kc_clause}
        ORDER BY source_id, source_obs_id, source_revision DESC
    """), params).mappings().all()

    quotes = [
        NormalizedQuote(
            quote_id=UUID(str(r["quote_id"])),
            commodity_id=str(r["commodity_id"]),
            effective_date=r["effective_at"].astimezone(UTC).date(),
            original_price=Decimal(str(r["price"])),
            original_currency=str(r["currency"]),
            original_unit=str(r["unit"]),
            normalized_price_gbp=Decimal(str(r["normalized_price_gbp"])),
            canonical_unit=str(r["canonical_unit"]),
            fx_quote_id=UUID(str(r["fx_quote_id"])) if r["fx_quote_id"] else None,
            fx_rate_applied=Decimal(str(r["fx_rate_applied"])) if r["fx_rate_applied"] else Decimal("1"),
            conversion_method=str(r["conversion_method"] or "DIRECT"),
        )
        for r in sorted(q_rows, key=lambda x: (x["effective_at"], str(x["quote_id"])))
    ]
    if not quotes:
        missing.append(f"MISSING_VALID_QUOTES:{commodity_id}")

    fx_id = next((q.fx_quote_id for q in reversed(quotes) if q.fx_quote_id is not None), None)
    return CommodityEvidenceBundle(
        found=bool(exposure is not None and quotes),
        commodity_id=commodity_id,
        sku=sku,
        world_version=world_version,
        business_date=business_date,
        previous_unit_cost=unit_cost,
        retail_price=retail_price,
        exposure=exposure,
        quotes=quotes,
        source_quote_ids=[q.quote_id for q in quotes],
        fx_quote_id=fx_id,
        missing_reasons=tuple(missing),
    )
