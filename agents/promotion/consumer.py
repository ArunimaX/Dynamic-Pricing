"""Registered Phase 2B event consumer for the Promotion Optimization Agent (Phase 5).

Reacts strictly to explicit `promotion.campaign_plan.requested.v1` events.
Never imports other agents or `mockworld`.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import Connection, text

from agents.promotion.data import load_promotion_evidence
from agents.promotion.graph import AGENT_VERSION, run_promotion_agent
from contracts.events import EventEnvelope, PromotionCampaignPlanRequestedPayload
from contracts.promotion import FundingTerms, HalfOpenWindow
from infra import promotion_store
from infra.events.subscriptions import register_subscription

PROMOTION_CONSUMER_ID = "promotion_optimization_agent.v1"
PROMOTION_SUBSCRIBED_EVENTS: tuple[str, ...] = (
    "promotion.campaign_plan.requested.v1",
)


def register_promotion_subscriptions(conn: Connection) -> list[str]:
    return [
        str(register_subscription(
            conn,
            consumer_id=PROMOTION_CONSUMER_ID,
            event_type=etype,
            schema_version="1.0.0",
            description="Promotion Optimization Agent campaign planning trigger (Phase 5)",
        ))
        for etype in PROMOTION_SUBSCRIBED_EVENTS
    ]


def handle_promotion_event(conn: Connection, envelope: EventEnvelope) -> str:
    payload = envelope.payload
    if not isinstance(payload, PromotionCampaignPlanRequestedPayload):
        return f"SKIPPED_WRONG_PAYLOAD:{envelope.event_id}"

    wv = envelope.world_version
    if not wv:
        return f"SKIPPED_NO_WORLD_VERSION:{envelope.event_id}"

    # Determine next revision for (world_version, scenario_id, campaign_ref)
    prev_rev = conn.execute(text("""
        SELECT COALESCE(MAX(campaign_revision), 0)
        FROM promotion.recommendation
        WHERE world_version = :wv AND scenario_id = :sc AND campaign_ref = :cref
    """), {"wv": wv, "sc": envelope.scenario_id, "cref": payload.campaign_ref}).scalar_one()
    rev = int(prev_rev) + 1

    bdate = date.fromisoformat(payload.business_date)
    ev = load_promotion_evidence(
        conn,
        sku=payload.sku,
        world_version=str(wv),
        scenario_id=envelope.scenario_id,
        business_date=bdate,
        knowledge_cutoff=envelope.available_at,
        store_scope=payload.store_scope,
    )
    # Authoritative PostgreSQL precedence: when SKU exists in core.product,
    # DB overrides caller category, price, cost, currency, and verified funding.
    ev_ids = (f"event:{envelope.event_id}",) + ev.evidence_ids
    pm_active = payload.price_match_active or ev.price_match_active
    category = ev.category if (ev.found and ev.category is not None) else payload.category
    reg_p = ev.regular_price if (ev.found and ev.regular_price is not None) else payload.regular_price
    unit_c = ev.unit_cost if (ev.found and ev.unit_cost is not None) else payload.unit_cost
    currency = ev.currency if ev.found else payload.currency

    if ev.found:
        verified_db_terms = [ft for ft in ev.funding_terms if ft.verified and ft.currency == currency]
        if verified_db_terms:
            funding = verified_db_terms[0]
        else:
            # Never allow caller payload.funding_verified=True to fabricate verified supplier funding for a DB SKU
            funding = FundingTerms(
                per_unit_funding=payload.funding_per_unit,
                cap_amount=payload.funding_cap,
                verified=False,
                currency=currency,
            )
    else:
        # Isolated synthetic/unseeded fixture path (no core.product record)
        funding = FundingTerms(
            per_unit_funding=payload.funding_per_unit,
            cap_amount=payload.funding_cap,
            verified=payload.funding_verified,
            currency=currency,
        )
    grid_map = dict(payload.grid_demand_by_discount) if payload.grid_demand_by_discount else None
    st = run_promotion_agent(
        world_version=str(wv),
        scenario_id=envelope.scenario_id,
        campaign_ref=payload.campaign_ref,
        campaign_revision=rev,
        category=category,
        sku=payload.sku,
        store_scope=payload.store_scope,
        business_date=bdate,
        knowledge_cutoff=envelope.available_at,
        window=HalfOpenWindow(
            start_date=date.fromisoformat(payload.window_start),
            end_date=date.fromisoformat(payload.window_end),
        ),
        regular_price=reg_p,
        promo_price=payload.promo_price,
        unit_cost=unit_c,
        baseline_fulfilled_units=payload.baseline_fulfilled_units,
        expected_demand_units=payload.expected_demand_units,
        available_stock_units=payload.available_stock_units,
        incremental_fixed_cost=payload.incremental_fixed_cost,
        cannibalization_cost=payload.cannibalization_cost,
        funding=funding,
        currency=currency,
        price_match_active=pm_active,
        evidence_ids=ev_ids,
        generate_grid=payload.generate_grid,
        grid_demand_by_discount=grid_map,
    )
    rec = st["recommendation"]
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
    ikey = f"evt:{PROMOTION_CONSUMER_ID}:{envelope.event_id}:{rec.sku}:{rec.store_scope}"
    _, rid = promotion_store.persist_recommendation(conn, rec, idempotency_key=ikey, correlation_id=envelope.correlation_id)
    promotion_store.supersede_pending_recommendations(
        conn,
        world_version=rec.world_version,
        scenario_id=rec.scenario_id,
        sku=rec.sku,
        store_scope=rec.store_scope,
        exclude_recommendation_id=rid,
        window_start=rec.window.start_date,
        window_end=rec.window.end_date,
    )
    return f"PROMO_REC:{rid}"
