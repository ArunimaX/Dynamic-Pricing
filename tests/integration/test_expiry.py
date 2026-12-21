"""Integration tests for recommendation expiry and business clock (Phase 1A).

Every test inserts its own isolated recommendation row, sets BUSINESS_CLOCK_OVERRIDE
locally, restores it and clears the settings cache afterward — zero order dependence.
"""
import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from agents.competitive.graph import run as run_agent
from api.main import create_app, get_principal
from infra import audit
from infra.auth import Principal
from infra.db import get_engine
from infra.settings import get_settings

pytestmark = pytest.mark.integration

EXPIRES_AT = datetime(2026, 12, 6, 23, 59, 0, tzinfo=UTC)
TEST_PRINCIPAL = Principal(
    actor_id="simulated:test.pricing.manager",
    role="pricing_manager",
    allowed_categories=None,
    simulated=True,
)


def _client(db_url: str) -> TestClient:
    app = create_app(db_url)
    app.dependency_overrides[get_principal] = lambda: TEST_PRINCIPAL
    return TestClient(app)


@contextmanager
def business_clock(monkeypatch, override: str | None):
    if override is None:
        monkeypatch.delenv("BUSINESS_CLOCK_OVERRIDE", raising=False)
    else:
        monkeypatch.setenv("BUSINESS_CLOCK_OVERRIDE", override)
    get_settings.cache_clear()
    try:
        yield
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def _insert_rec(db_url: str, *, expires_at: datetime = EXPIRES_AT, status: str = "PENDING") -> str:
    rid = uuid4()
    scope_key = f"sku=TEST-{rid.hex[:8]}|competitor=DISC"
    with get_engine(db_url).begin() as conn:
        conn.execute(text("""
            INSERT INTO recs.recommendation
              (id, cycle_id, agent, action_type, scope_key, scope, proposal, evidence,
               constraints_checked, confidence, narrative, narrative_source, model_versions,
               data_snapshot_id, as_of_date, schema_version, status, expires_at)
            VALUES
              (:id, :cid, 'competitive', 'COMPETITIVE_RESPONSE', :sk,
               CAST(:scope AS jsonb), CAST(:proposal AS jsonb), CAST(:evidence AS jsonb),
               '[]'::jsonb, 0.90, 'test narrative', 'template', '["test@1.0.0"]'::jsonb,
               'mock@2026-11-29', '2026-11-29', '1.0.0', :status, :exp)"""), {
            "id": rid,
            "cid": uuid4(),
            "sk": scope_key,
            "scope": json.dumps({"sku": f"TEST-{rid.hex[:8]}", "name": "Test Item",
                                 "category": "snacks", "competitor_id": "DISC", "is_kvi": False}),
            "proposal": json.dumps({"recommended_option": "HOLD", "current_price": "1.00",
                                    "new_price": "1.00", "competitor_price": "0.90",
                                    "gap_pct": "11.11", "persistent_days": 5, "options": []}),
            "evidence": json.dumps([{"kind": "signal", "ref": "test:expiry"}]),
            "status": status,
            "exp": expires_at,
        })
    return str(rid)


def _status_and_expired_audits(db_url: str, rid: str) -> tuple[str, int, bool]:
    with get_engine(db_url).connect() as conn:
        status = conn.execute(text("SELECT status FROM recs.recommendation WHERE id = :id"),
                              {"id": rid}).scalar_one()
        n_exp = conn.execute(text("SELECT count(*) FROM audit.log WHERE subject = :s "
                                  "AND action = 'RECOMMENDATION_EXPIRED'"),
                             {"s": f"recommendation:{rid}"}).scalar_one()
        chain_ok = audit.verify_chain(conn)["valid"]
    return status, n_exp, chain_ok


def test_before_expiry_allows_approve(seeded_db, monkeypatch):
    rid = _insert_rec(seeded_db)
    client = _client(seeded_db)
    with business_clock(monkeypatch, (EXPIRES_AT - timedelta(seconds=1)).isoformat()):
        detail = client.get(f"/api/recommendations/{rid}").json()
        assert detail["is_expired"] is False
        r = client.post(f"/api/recommendations/{rid}/approve",
                        json={"reason": "Still within window", "shown_checksum": detail["shown_checksum"]})
    assert r.status_code == 200 and r.json()["status"] == "APPROVED"
    status, n_exp, chain_ok = _status_and_expired_audits(seeded_db, rid)
    assert status == "APPROVED" and n_exp == 0 and chain_ok


def test_at_expiry_commits_expired_and_returns_409(seeded_db, monkeypatch):
    rid = _insert_rec(seeded_db)
    client = _client(seeded_db)
    with business_clock(monkeypatch, EXPIRES_AT.isoformat()):
        detail = client.get(f"/api/recommendations/{rid}").json()
        assert detail["is_expired"] is True
        r = client.post(f"/api/recommendations/{rid}/approve", json={"reason": "At exact deadline"})
        assert r.status_code == 409
        # second attempt must not add a second audit row
        r2 = client.post(f"/api/recommendations/{rid}/reject", json={"reason": "Retry after expiry"})
        assert r2.status_code == 409
    status, n_exp, chain_ok = _status_and_expired_audits(seeded_db, rid)
    assert status == "EXPIRED" and n_exp == 1 and chain_ok


def test_after_expiry_reject_commits_expired_once(seeded_db, monkeypatch):
    rid = _insert_rec(seeded_db)
    client = _client(seeded_db)
    with business_clock(monkeypatch, (EXPIRES_AT + timedelta(days=1)).isoformat()):
        items = client.get("/api/recommendations").json()
        item = next(i for i in items if i["id"] == rid)
        assert item["is_expired"] is True
        r = client.post(f"/api/recommendations/{rid}/reject", json={"reason": "Too late now"})
        assert r.status_code == 409
        r2 = client.post(f"/api/recommendations/{rid}/reject", json={"reason": "Still too late"})
        assert r2.status_code == 409
    status, n_exp, chain_ok = _status_and_expired_audits(seeded_db, rid)
    assert status == "EXPIRED" and n_exp == 1 and chain_ok


def test_agent_run_expires_stale_items_even_with_no_new_gaps(seeded_db, monkeypatch):
    stale_id = _insert_rec(seeded_db, expires_at=datetime(2026, 11, 20, 23, 59, 0, tzinfo=UTC))
    fresh_id = _insert_rec(seeded_db, expires_at=datetime(2026, 12, 10, 23, 59, 0, tzinfo=UTC))
    with business_clock(monkeypatch, "2026-11-29"):
        # date(2020, 1, 1) yields no price data/candidates, yet stale items must still expire
        final = run_agent(datetime(2020, 1, 1).date(), db_url=seeded_db, llm=None)
        assert final["expired_count"] >= 1
        # rerun must not emit a second RECOMMENDATION_EXPIRED audit row
        run_agent(datetime(2020, 1, 1).date(), db_url=seeded_db, llm=None)
    stale_status, stale_audits, chain_ok = _status_and_expired_audits(seeded_db, stale_id)
    fresh_status, fresh_audits, _ = _status_and_expired_audits(seeded_db, fresh_id)
    assert stale_status == "EXPIRED" and stale_audits == 1 and chain_ok
    assert fresh_status == "PENDING" and fresh_audits == 0
