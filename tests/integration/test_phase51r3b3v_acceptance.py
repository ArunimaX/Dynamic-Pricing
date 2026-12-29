"""UC4 Phase 5.1-R3B.3V permanent regressions: D01-D07 acceptance integrity, S01-S05 DB safety,
A01-A12 negative controls, explicit 63-op OpenAPI DTO contracts, and EPQ-safe reservation expiry.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import text

from api.main import create_app
from infra.db import get_engine
from infra.promotion_store import expire_stale_reservations, mark_reservation_expired_if_due
from infra.settings import get_settings
from scripts.db_safety import (
    DatabaseCollisionError,
    OwnedDatabaseHandle,
    is_safe_ident,
)
from scripts.run_api_acceptance import _discover_inventory, run_db_safety_matrix
from scripts.run_api_negative_acceptance import run_negative_acceptance
from scripts.run_carry_forward_tx_matrix import _approve, _make_rec


def test_r3b3v_db_safety_s01_to_s05():
    doc = run_db_safety_matrix(get_settings().database_url)
    assert doc["all_passed"] is True, doc["cases"]
    assert doc["passed_count"] == 5
    assert doc["total_cases"] == 5
    assert is_safe_ident("uc4_r3b3v_valid_123") is True
    assert is_safe_ident("bad; DROP DATABASE x;--") is False


def test_r3b3v_negative_acceptance_a01_to_a12(tmp_path):
    doc = run_negative_acceptance(tmp_path)
    assert doc["baseline_valid_case_passed"] is True
    assert doc["all_passed"] is True, [c for c in doc["controls"] if not c["caught"]]
    assert doc["caught_count"] == 16
    assert doc["total_controls"] == 16
    assert doc["mutation_tests_passed"] == 7
    assert doc["mutation_tests_total"] == 7


def test_r3b3v_all_63_routes_have_explicit_openapi_schemas():
    app = create_app(get_settings().database_url, auth_mode="demo")
    inv, meta = _discover_inventory(app)
    s = meta["summary"]
    assert len(inv) == 63
    assert s["openapi_operation_count"] == 63
    assert s["explicit_business_schema_count"] == 63
    assert s["generic_200_response_schema_count"] == 0, s["generic_200_operations"]
    assert s["duplicate_operation_ids"] == []
    assert s["hidden_routes"] == []


def test_r3b3v_expiry_never_clobbers_approved_promotion_reservation():
    eng = get_engine(get_settings().database_url)
    fx = _make_rec(eng, tag=f"epq-{uuid4().hex[:5]}")
    with eng.begin() as c:
        res = _approve(c, fx, "approved before expiry window passes")
        assert res["status"] == "APPROVED"
        # Move expires_at into the past to simulate passing time after approval
        c.execute(
            text("UPDATE promotion.budget_reservation SET expires_at=:e WHERE recommendation_id=:id"),
            {"e": datetime.now(UTC) - timedelta(hours=2), "id": fx["rid"]},
        )
    with eng.begin() as c:
        expire_stale_reservations(c)
    assert mark_reservation_expired_if_due(eng, fx["rid"]) is False
    with eng.connect() as c:
        st = c.execute(
            text("SELECT status FROM promotion.budget_reservation WHERE recommendation_id=:id"),
            {"id": fx["rid"]},
        ).scalar_one()
    assert st == "RESERVED"
