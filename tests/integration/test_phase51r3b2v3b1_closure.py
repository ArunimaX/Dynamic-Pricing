"""UC4 Phase 5.1-R3B.2V3-B1 permanent regression tests for D01 (DB serialization) & D02 (fingerprint compat)."""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text

from contracts.promotion import compute_evidence_fingerprint
from engines.promotion import CALCULATION_VERSION, load_promotion_policy
from infra.db import get_engine
from infra.promotion_portfolio import create_planning_cycle, plan_and_persist_portfolio
from infra.promotion_store import PromotionConflictError
from infra.settings import get_settings
from scripts.plan_promotions import _build_candidates_from_db
from scripts.run_fingerprint_compat_matrix import run_compatibility_matrix
from scripts.verify_concurrency_matrix import (
    _install_hooks,
    _run_interleaving,
    _seed_sku,
    _setup_rec,
    _uninstall_hooks,
)


def test_b1_migration_030_evidence_scope_triggers_enabled():
    eng = get_engine(get_settings().database_url)
    expected = [
        ("core.product", "trg_lock_evidence_sku_core_product"),
        ("facts.our_price", "trg_lock_evidence_sku_our_price"),
        ("facts.stock_snapshot", "trg_lock_evidence_sku_stock_snapshot"),
        ("inventory.stock_movement", "trg_lock_evidence_sku_stock_movement"),
        ("inventory.reservation", "trg_lock_evidence_sku_reservation"),
        ("inventory.planning_commitment", "trg_lock_evidence_sku_planning_commitment"),
        ("inventory.snapshot", "trg_lock_evidence_sku_snapshot"),
        ("promotion.funding_term", "trg_lock_evidence_sku_funding_term"),
        ("promotion.budget_reservation", "trg_lock_evidence_sku_budget_reservation"),
    ]
    with eng.connect() as conn:
        for fq, tg in expected:
            sch, tbl = fq.split(".", 1)
            val = conn.execute(text("""
                SELECT t.tgenabled::text
                FROM pg_trigger t
                JOIN pg_class c ON c.oid = t.tgrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE NOT t.tgisinternal AND n.nspname = :s AND c.relname = :t AND t.tgname = :g
            """), {"s": sch, "t": tbl, "g": tg}).scalar()
            assert val == "O", f"Expected trigger {tg} enabled on {fq}, got {val}"


def test_b1_d01_order_c1_blocks_raw_cost_mutation_until_approval_commits():
    eng = get_engine(get_settings().database_url)
    _install_hooks()
    try:
        fx = _setup_rec(eng, tag=f"ptc1-{uuid4().hex[:5]}", cost="6.0000")
        rm, ra, ov_ms, diag = _run_interleaving(
            eng,
            lambda c, f: c.execute(text("UPDATE core.product SET cost=8.5000 WHERE sku=:s AND world_version=:w"), {"s": f["sku"], "w": f["wv"]}),
            fx,
            ordering="C1",
        )
        assert ov_ms > 0
        assert diag.get("observed") is True
        assert ra["outcome"] == "OK"
        assert rm["outcome"] == "OK"
        assert ra["t_end"] < rm["t_end"]
    finally:
        _uninstall_hooks()


def test_b1_d01_order_c2_blocks_approval_and_rejects_4dp_cost_change():
    eng = get_engine(get_settings().database_url)
    _install_hooks()
    try:
        fx = _setup_rec(eng, tag=f"ptc2-{uuid4().hex[:5]}", cost="7.5700")
        rm, ra, ov_ms, diag = _run_interleaving(
            eng,
            lambda c, f: c.execute(text("UPDATE core.product SET cost=7.5740 WHERE sku=:s AND world_version=:w"), {"s": f["sku"], "w": f["wv"]}),
            fx,
            ordering="C2",
        )
        assert ov_ms > 0
        assert diag.get("observed") is True
        assert rm["outcome"] == "OK"
        assert ra["outcome"] == "CONFLICT"
        assert ra["conflict_code"] == "STALE_UNIT_COST_CHANGED"
        with eng.connect() as conn:
            assert conn.execute(text("SELECT status FROM promotion.recommendation WHERE recommendation_id=:id"), {"id": fx["rid"]}).scalar_one() == "PENDING"
            assert int(conn.execute(text("SELECT count(*) FROM promotion.decision WHERE recommendation_id=:id"), {"id": fx["rid"]}).scalar_one()) == 0
    finally:
        _uninstall_hooks()


def test_b1_d01_phantom_reservation_insert_serialized_c1_and_c2():
    eng = get_engine(get_settings().database_url)
    _install_hooks()
    try:
        def mut_res(c, f):
            c.execute(text("""
                INSERT INTO inventory.reservation (
                    reservation_id, idempotency_key, sku, location_id, quantity,
                    created_at, available_at, purpose, source_ref, status,
                    source_system, world_version, scenario_id
                ) VALUES (
                    :id, :k, :s, :st, 400,
                    '2026-11-29T10:00:00Z', '2026-11-29T10:00:00Z', 'CUSTOMER_ORDER', 'pt-res', 'ACTIVE',
                    'pytest', :w, 'baseline'
                )
            """), {"id": uuid4(), "k": f"ptres-{uuid4().hex[:6]}", "s": f["sku"], "st": f["sid"], "w": f["wv"]})

        fx1 = _setup_rec(eng, tag=f"ptr1-{uuid4().hex[:5]}")
        rm1, ra1, _, d1 = _run_interleaving(eng, mut_res, fx1, ordering="C1")
        assert d1.get("observed") is True and ra1["outcome"] == "OK" and rm1["outcome"] == "OK" and ra1["t_end"] < rm1["t_end"]

        fx2 = _setup_rec(eng, tag=f"ptr2-{uuid4().hex[:5]}")
        rm2, ra2, _, d2 = _run_interleaving(eng, mut_res, fx2, ordering="C2")
        assert d2.get("observed") is True and rm2["outcome"] == "OK" and ra2["outcome"] == "CONFLICT" and ra2["conflict_code"] == "STALE_INVENTORY_EVIDENCE"
    finally:
        _uninstall_hooks()


def test_b1_d02_full_k01_to_k10_compatibility_matrix(tmp_path):
    doc = run_compatibility_matrix(get_settings().database_url, tmp_path)
    assert doc["all_passed"] is True
    assert doc["passed_count"] == 10
    assert doc["total_cases"] == 10
