"""Registered Phase 2B event consumer for the Commodity Intelligence Agent (Phase 3F).

Reacts to `commodity.quote.observed.v1` and `commodity.quote.corrected.v1` events by
evaluating all affected SKUs from `commodity.product_exposure` using PostgreSQL evidence.
Never imports other agents or `mockworld`.
"""
from sqlalchemy import Connection, text

from agents.commodity.data import load_commodity_evidence
from agents.commodity.graph import AGENT_VERSION, POLICY_VERSION, run_commodity_agent
from contracts.events import EventEnvelope
from infra import commodity_recommendation_store, commodity_store
from infra.events.subscriptions import register_subscription

COMMODITY_CONSUMER_ID = "commodity_intelligence_agent.v1"
COMMODITY_SUBSCRIBED_EVENTS: tuple[str, ...] = (
    "commodity.quote.observed.v1",
    "commodity.quote.corrected.v1",
)


def register_commodity_subscriptions(conn: Connection) -> list[str]:
    return [
        str(register_subscription(
            conn,
            consumer_id=COMMODITY_CONSUMER_ID,
            event_type=etype,
            schema_version="1.0.0",
            description="Commodity Intelligence Agent quote evaluation trigger (Phase 3F)",
        ))
        for etype in COMMODITY_SUBSCRIBED_EVENTS
    ]


def handle_commodity_event(conn: Connection, envelope: EventEnvelope) -> str:
    payload = envelope.payload
    commodity_id = getattr(payload, "commodity_id", None)
    if not commodity_id:
        return f"SKIPPED_NO_COMMODITY:{envelope.event_id}"

    status = getattr(payload, "status", "VALID")
    if status == "QUARANTINED":
        return f"IGNORED_QUARANTINED_QUOTE:{envelope.event_id}"

    business_date = envelope.occurred_at.date()
    skus = [
        str(r[0])
        for r in conn.execute(text("""
            SELECT DISTINCT sku FROM commodity.product_exposure
            WHERE commodity_id = :cid
              AND valid_from <= :bd AND (valid_to IS NULL OR valid_to >= :bd)
            ORDER BY sku
        """), {"cid": commodity_id, "bd": business_date}).all()
    ]
    if not skus:
        return f"NO_EXPOSED_SKUS:{commodity_id}:{envelope.event_id}"

    persisted_ids: list[str] = []
    for sku in skus:
        wv = envelope.world_version
        if not wv:
            wvs = [
                str(r[0])
                for r in conn.execute(
                    text("SELECT DISTINCT world_version FROM core.product WHERE sku = :sku ORDER BY world_version"),
                    {"sku": sku},
                ).all()
            ]
            if len(wvs) != 1:
                continue
            wv = wvs[0]

        ev = load_commodity_evidence(
            conn,
            commodity_id=commodity_id,
            sku=sku,
            world_version=str(wv),
            business_date=business_date,
            knowledge_cutoff=envelope.available_at,
        )
        if ev.previous_unit_cost is None:
            continue

        st = run_commodity_agent(
            sku=sku,
            commodity_id=commodity_id,
            world_version=str(wv),
            scenario_id=envelope.scenario_id,
            business_date=business_date,
            knowledge_cutoff=envelope.available_at,
            previous_unit_cost=ev.previous_unit_cost,
            retail_price=ev.retail_price,
            quotes=ev.quotes,
            exposure=ev.exposure,
            source_quote_ids=ev.source_quote_ids,
            fx_quote_id=ev.fx_quote_id,
        )
        rec = st["recommendation"]
        commodity_recommendation_store.persist_agent_run(
            conn,
            run_id=st["run_id"],
            agent_version=AGENT_VERSION,
            world_version=rec.world_version,
            scenario_id=rec.scenario_id,
            business_date=rec.business_date,
            status=st["status"],
            recommendation_count=1,
            policy_version=POLICY_VERSION,
        )
        if st.get("cost") is not None:
            commodity_store.persist_cost_estimate(
                conn,
                st["cost"],
                world_version=rec.world_version,
                scenario_id=rec.scenario_id,
                as_of_date=rec.business_date,
                evidence_fingerprint=rec.evidence_fingerprint,
                correlation_id=st["run_id"],
            )
        ikey = f"evt:{COMMODITY_CONSUMER_ID}:{envelope.event_id}:{sku}:{commodity_id}"
        _, rid = commodity_recommendation_store.persist_recommendation(conn, rec, idempotency_key=ikey)
        persisted_ids.append(str(rid))

    return f"COMM_INTEL_RECS:{','.join(persisted_ids)}" if persisted_ids else f"NO_RECS:{envelope.event_id}"
