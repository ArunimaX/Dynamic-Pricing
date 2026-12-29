"""UC4 Phase 5.1-R3B.3 permanent regressions for OBS-01/02/03, API auth ordering, and 63-op coverage."""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from api.main import create_app
from db.migrate import migrate
from infra.auth import DEMO_HEADER
from infra.db import get_engine
from infra.promotion_store import PromotionConflictError
from infra.settings import get_settings
from scripts.run_api_acceptance import _discover_inventory, run_api_acceptance
from scripts.run_carry_forward_tx_matrix import _approve, _make_rec, run_carry_forward_matrix


def test_r3b3_carry_forward_t01_to_t18_matrix(tmp_path):
    doc = run_carry_forward_matrix(get_settings().database_url, tmp_path)
    assert doc["all_passed"] is True, [c for c in doc["cases"] if c["status"] != "PASS"]
    assert doc["passed_count"] == 18
    assert doc["total_cases"] == 18


def test_r3b3_obs02_cycle_scope_mismatch_fails_closed():
    eng = get_engine(get_settings().database_url)
    fx = _make_rec(eng, tag=f"mc-{uuid4().hex[:5]}")
    with eng.begin() as c:
        c.execute(text("UPDATE promotion.planning_cycle SET world_version=:nw WHERE cycle_id=:c"), {"nw": f"other-wv-{uuid4().hex[:6]}", "c": fx["cyc"]})
    with pytest.raises(PromotionConflictError) as exc_info:
        with eng.begin() as c:
            _approve(c, fx, "scope mismatch")
    assert exc_info.value.code == "CYCLE_SCOPE_MISMATCH"


def test_r3b3_api_inventory_has_63_openapi_matched_operations():
    app = create_app(get_settings().database_url, auth_mode="demo")
    inv, meta = _discover_inventory(app)
    assert len(inv) == 63
    assert meta["summary"]["openapi_operation_count"] == 63
    assert meta["summary"]["hidden_routes"] == []
    assert meta["summary"]["duplicate_operation_ids"] == []


def test_r3b3_full_api_acceptance_in_isolated_db(tmp_path):
    base_url = make_url(get_settings().database_url)
    admin_url = base_url.set(database="postgres").render_as_string(hide_password=False)
    dbname = f"r3b3_api_pt_{uuid4().hex[:6]}"
    db_url = base_url.set(database=dbname).render_as_string(hide_password=False)
    aeng = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with aeng.connect() as c:
        c.execute(text(f'CREATE DATABASE "{dbname}"'))
    aeng.dispose()
    try:
        res = run_api_acceptance(db_url, tmp_path)
        s = res["summary"]
        assert res["all_passed"] is True, s
        assert s["operation_coverage_pct"] == 100.0
        assert s["unexercised_operations"] == []
        assert s["unexpected_http_500"] == 0
        assert s["sensitive_disclosure_hits"] == 0
        assert s["concurrency_domains_passed"] == s["concurrency_domains_total"] == 5
        assert s["db_safety_passed"] is True
        assert s["real_http_smoke_passed"] is True
    finally:
        aeng = create_engine(admin_url, isolation_level="AUTOCOMMIT")
        with aeng.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)'))
        aeng.dispose()
