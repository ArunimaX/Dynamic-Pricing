"""API tests against the test database (MVP-1, MVP-2, MVP-6)."""
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from agents.competitive.graph import run
from api.main import create_app, get_principal
from infra.auth import Principal
from infra.db import get_engine

pytestmark = pytest.mark.integration
AS_OF = date(2026, 11, 29)
TEST_PRINCIPAL = Principal(
    actor_id="simulated:test.pricing.manager",
    role="pricing_manager",
    allowed_categories=None,
    simulated=True,
)


@pytest.fixture(scope="module")
def client(seeded_db):
    with get_engine(seeded_db).begin() as conn:
        conn.execute(text("TRUNCATE recs.revision_conflict, decisions.approval, recs.recommendation CASCADE"))
    run(AS_OF, db_url=seeded_db, llm=None)
    app = create_app(seeded_db)
    app.dependency_overrides[get_principal] = lambda: TEST_PRINCIPAL
    return TestClient(app)


def _pending(client):
    return client.get("/api/recommendations", params={"status": "PENDING"}).json()


def test_health(client):
    liveness = client.get("/api/health").json()
    assert liveness == {"status": "ok"}
    readiness = client.get("/api/ready").json()
    assert readiness == {"status": "ok", "database": "ok"}


def test_products_have_current_price(client):
    items = client.get("/api/products").json()
    assert len(items) == 20 and all(p["current_price"] for p in items)


def test_list_and_detail(client):
    items = _pending(client)
    assert items and all(i["margin_kind"] == "ESTIMATE" for i in items)
    d = client.get(f"/api/recommendations/{items[0]['id']}").json()
    assert d["impacts"] and {i["kind"] for i in d["impacts"]} == {"ESTIMATE"}
    assert d["evidence"] and len(d["shown_checksum"]) == 64 and d["decision"] is None


def test_unknown_id_is_404(client):
    assert client.get("/api/recommendations/00000000-0000-0000-0000-000000000000").status_code == 404


def test_reason_is_required(client):
    rid = _pending(client)[0]["id"]
    assert client.post(f"/api/recommendations/{rid}/approve", json={}).status_code == 422
    assert client.post(f"/api/recommendations/{rid}/approve", json={"reason": "  "}).status_code == 422


def test_approve_writes_approval_and_audit_atomically(client, seeded_db):
    rec = _pending(client)[0]
    detail = client.get(f"/api/recommendations/{rec['id']}").json()
    shown = detail["shown_checksum"]
    r = client.post(f"/api/recommendations/{rec['id']}/approve",
                    json={"reason": "Gap is persistent, margin ok", "actor": "test.manager",
                          "shown_checksum": shown,
                          "acknowledge_unvalidated_assumptions": bool(detail.get("requires_risk_ack"))})
    assert r.status_code == 200 and r.json()["status"] == "APPROVED"
    assert r.json()["message"] == "Decision recorded. No store price changed."
    with get_engine(seeded_db).connect() as conn:
        appr = conn.execute(text("SELECT outcome, actor, shown_checksum FROM decisions.approval "
                                 "WHERE recommendation_id = :id"), {"id": rec["id"]}).one()
        audit_row = conn.execute(text("SELECT hash, payload FROM audit.log WHERE subject = :s "
                                      "AND action = 'RECOMMENDATION_APPROVED'"),
                                 {"s": f"recommendation:{rec['id']}"}).one()
    assert appr.outcome == "APPROVED" and appr.shown_checksum == shown
    # Server ignores client actor spoofing and uses server-side principal
    assert appr.actor == TEST_PRINCIPAL.actor_id
    assert audit_row.hash == r.json()["audit_hash"] and audit_row.payload["reason"] == "Gap is persistent, margin ok"
    # second decision on the same recommendation is refused
    again = client.post(f"/api/recommendations/{rec['id']}/reject", json={"reason": "changed my mind"})
    assert again.status_code == 409


def test_stale_checksum_is_refused_and_nothing_written(client, seeded_db):
    rec = _pending(client)[0]
    r = client.post(f"/api/recommendations/{rec['id']}/reject",
                    json={"reason": "Not convinced", "shown_checksum": "0" * 64})
    assert r.status_code == 409
    with get_engine(seeded_db).connect() as conn:
        n = conn.execute(text("SELECT count(*) FROM decisions.approval WHERE recommendation_id = :id"),
                         {"id": rec["id"]}).scalar()
    assert n == 0 and client.get(f"/api/recommendations/{rec['id']}").json()["status"] == "PENDING"


def test_reject_then_audit_chain_still_valid(client):
    rid = _pending(client)[0]["id"]
    shown = client.get(f"/api/recommendations/{rid}").json()["shown_checksum"]
    assert client.post(f"/api/recommendations/{rid}/reject",
                       json={"reason": "Promo ends Friday", "shown_checksum": shown}).json()["status"] == "REJECTED"
    body = client.get("/api/audit", params={"subject": f"recommendation:{rid}"}).json()
    assert body["chain"]["valid"] is True
    assert [i["action"] for i in body["items"]] == ["RECOMMENDATION_REJECTED", "RECOMMENDATION_CREATED"]


def test_cors_allows_vite_origin(client):
    r = client.options("/api/recommendations", headers={"Origin": "http://localhost:5173",
                                                        "Access-Control-Request-Method": "GET"})
    assert r.headers.get("access-control-allow-origin") == "http://localhost:5173"
