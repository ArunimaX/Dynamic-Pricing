"""PostgreSQL 16 integration tests for Phase 3 Commodity Intelligence & 4-agent network."""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from agents.commercial.consumer import COMMERCIAL_CONSUMER_ID, handle_commercial_event, register_commercial_subscriptions
from agents.commodity.consumer import COMMODITY_CONSUMER_ID, handle_commodity_event, register_commodity_subscriptions
from api.main import create_app
from contracts.commodity import CommodityInstrument, MarketQuote, ProductExposure
from engines.commodity_market import normalize_quote, validate_quote
from infra import audit, commodity_store
from infra.db import get_engine
from infra.events.consumer import run_worker_once

pytestmark = pytest.mark.integration


def test_phase3_commodity_e2e_persistence_events_api_and_approvals(seeded_db):
    eng = get_engine(seeded_db)
    as_of = date(2026, 11, 29)
    with eng.begin() as conn:
        wv = str(conn.execute(text("SELECT world_version FROM core.product WHERE sku = 'SNK-004'")).scalar_one())
        register_commodity_subscriptions(conn)
        register_commercial_subscriptions(conn)

        commodity_store.upsert_instrument(conn, CommodityInstrument(
            commodity_id="POTATOES", name="Crisping Potatoes", category="produce",
            canonical_unit="kg", quote_currency="GBP", source_id="int-test-feed",
            valid_from=date(2025, 1, 1),
        ))
        commodity_store.upsert_product_exposure(conn, ProductExposure(
            exposure_id="EXP-INT-SNK004-POT", sku="SNK-004", commodity_id="POTATOES",
            material_qty_per_unit=Decimal("0.5000"), measurement_unit="kg",
            yield_factor=Decimal("1.0000"), supplier_pass_through=Decimal("0.50"),
            procurement_lag_days=0, valid_from=date(2025, 1, 1),
        ))

        eff1 = datetime(as_of.year, as_of.month, as_of.day - 10, 12, 0, tzinfo=UTC)
        q1 = validate_quote(MarketQuote(
            quote_id=uuid4(), source_obs_id=f"int-pot-{uuid4().hex[:6]}",
            commodity_id="POTATOES", price=Decimal("2000.00"), currency="GBP", unit="tonne",
            effective_at=eff1, published_at=eff1 + timedelta(hours=1),
            ingested_at=eff1 + timedelta(hours=2), source_revision=1, source_id="int-test-feed",
        ), as_of_date=as_of)
        n1 = normalize_quote(q1, canonical_unit="kg")
        out1, qid1 = commodity_store.persist_market_quote(conn, q1, n1, world_version=wv)
        assert out1 == "CREATED"
        # Exact replay harmless
        out2, qid2 = commodity_store.persist_market_quote(conn, q1, n1, world_version=wv)
        assert out2 == "EXACT_REPLAY" and qid2 == qid1

        # Conflicting replay rejected
        q_bad = q1.model_copy(update={"quote_id": uuid4(), "content_fingerprint": "f" * 64})
        with pytest.raises(commodity_store.CommodityConflictError):
            commodity_store.persist_market_quote(conn, q_bad, n1, world_version=wv)

        eff2 = datetime(as_of.year, as_of.month, as_of.day, 12, 0, tzinfo=UTC)
        q2 = validate_quote(MarketQuote(
            quote_id=uuid4(), source_obs_id=f"int-pot-{uuid4().hex[:6]}",
            commodity_id="POTATOES", price=Decimal("1600.00"), currency="GBP", unit="tonne",
            effective_at=eff2, published_at=eff2 + timedelta(hours=1),
            ingested_at=eff2 + timedelta(hours=2), source_revision=1, source_id="int-test-feed",
        ), as_of_date=as_of)
        n2 = normalize_quote(q2, canonical_unit="kg")
        commodity_store.persist_market_quote(conn, q2, n2, world_version=wv)
        from agents.commodity.data import load_commodity_evidence
        scope = dict(sku="SNK-004", world_version=wv, commodity_id="POTATOES",
                     business_date=as_of)
        before = load_commodity_evidence(conn, **scope, knowledge_cutoff=q2.published_at)
        after = load_commodity_evidence(conn, **scope, knowledge_cutoff=q2.ingested_at)
        assert q2.quote_id not in before.source_quote_ids
        assert q2.quote_id in after.source_quote_ids
        assert conn.execute(text("""
            SELECT available_at FROM events.outbox
            WHERE correlation_id=:id AND event_type='commodity.quote.observed.v1'
        """), {"id": q2.quote_id}).scalar_one() == q2.ingested_at

    # Run autonomous consumers across Commodity -> Commercial
    handlers = {
        COMMODITY_CONSUMER_ID: handle_commodity_event,
        COMMERCIAL_CONSUMER_ID: handle_commercial_event,
    }
    res = run_worker_once(eng, worker_id="p3-worker", handlers=handlers, batch_size=50)
    assert res["succeeded"] >= 1 and res["dead_letter"] == 0

    # Verify AUTH_MODE=deny returns 403
    assert TestClient(create_app(seeded_db, auth_mode="deny")).get("/api/commodity/recommendations").status_code == 403

    client = TestClient(create_app(seeded_db, auth_mode="demo"))
    hdr = {"X-UC4-Demo-Principal": "demo.pricing.manager"}
    for path in (
        "/api/commodity/summary",
        "/api/commodity/instruments",
        "/api/commodity/quotes",
        "/api/commodity/exposures",
        "/api/commodity/forecasts",
        "/api/commodity/cost-estimates",
        "/api/commodity/agent-runs",
        "/api/commodity/recommendations",
        "/api/commodity/escalations",
    ):
        assert client.get(path, headers=hdr).status_code == 200, f"failed GET {path}"

    items = client.get("/api/commodity/recommendations?sku=SNK-004", headers=hdr).json()["items"]
    assert len(items) >= 1
    rec = items[0]
    rid = rec["recommendation_id"]
    chk = rec["content_checksum"]

    assert client.get(f"/api/commodity/recommendations/{rid}", headers=hdr).status_code == 200
    assert client.get(f"/api/commodity/recommendations/{rid}/evidence", headers=hdr).status_code == 200
    assert client.get(f"/api/commodity/recommendations/{rid}/sensitivity", headers=hdr).status_code == 200
    assert client.get(f"/api/commodity/recommendations/{rid}/alternatives", headers=hdr).status_code == 200

    # Wrong checksum -> 409
    assert client.post(
        f"/api/commodity/recommendations/{rid}/approve",
        headers=hdr,
        json={"reason": "Bad checksum", "shown_checksum": "0" * 64, "acknowledge_unvalidated_assumptions": True},
    ).status_code == 409

    # Director authority enforced when escalated
    if rec["escalation_required"]:
        assert client.post(
            f"/api/commodity/recommendations/{rid}/approve",
            headers=hdr,
            json={"reason": "Manager blocked on escalation", "shown_checksum": chk, "acknowledge_unvalidated_assumptions": True},
        ).status_code == 403
        ok_hdr = {"X-UC4-Demo-Principal": "demo.category.director"}
    else:
        ok_hdr = hdr

    r_ok = client.post(
        f"/api/commodity/recommendations/{rid}/approve",
        headers=ok_hdr,
        json={"reason": "Phase 3 commodity integration approval", "shown_checksum": chk, "acknowledge_unvalidated_assumptions": True},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["execution_status"] == "DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED"

    # Duplicate decision -> 409
    assert client.post(
        f"/api/commodity/recommendations/{rid}/approve",
        headers=ok_hdr,
        json={"reason": "Duplicate click", "shown_checksum": chk, "acknowledge_unvalidated_assumptions": True},
    ).status_code == 409

    # Append-only trigger blocks UPDATE on market_quote
    with pytest.raises(Exception):
        with eng.begin() as conn:
            conn.execute(text("UPDATE commodity.market_quote SET price = 1.00 WHERE quote_id = :id"), {"id": qid1})

    with eng.connect() as conn:
        assert audit.verify_chain(conn)["valid"] is True
