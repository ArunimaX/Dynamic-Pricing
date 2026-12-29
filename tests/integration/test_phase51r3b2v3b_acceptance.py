"""UC4 Phase 5.1-R3B.2V3-B permanent regression tests.

Covers:
- Missing permanent negative reconciliation pytest cases: N03, isolated N06, isolated N07.
- New independent promotion fulfillment/funding/provenance/baseline cases: N11, N12, N13, N14.
- Section 4 scenario request identity: Candidate A (upside=160) vs Candidate B (upside=180)
  with identical stock=160/central=150/conservative=140, replay A, IDEMPOTENCY_CONTENT_CONFLICT
  on B with same key, fresh-key B succeeds, zero orphan persistence, actual CLI path,
  boolean/negative/malformed rejections, and regular_price 0/negative rejected while 4dp cost
  and supplier funding remain preserved.
- Section 6 psycopg3 IntegrityConstraintViolation (SQLSTATE 23000) & sequence metadata checks.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import hashlib
import json
import os
import subprocess
import sys
from uuid import UUID, uuid4

from psycopg import errors as pg_errors
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from contracts.promotion import HalfOpenWindow, PromotionEconomics
from contracts.promotion_source import (
    SOURCE_INPUTS_VERSION,
    SourceInputsValidationError,
    validate_financial_source_inputs,
)
from db.migrate import migrate
from engines.promotion import evaluate_candidate_eligibility, evaluate_promotion_economics, load_promotion_policy
from infra.db import get_engine
from infra.promotion_portfolio import (
    compute_caller_intent_fingerprint,
    create_planning_cycle,
    lookup_portfolio_replay,
    plan_and_persist_portfolio,
)
from infra.promotion_store import PromotionConflictError
from infra.settings import get_settings
from scripts.plan_promotions import _build_candidates_from_db
from scripts.run_negative_matrix import _insert_promo_clone_row
from scripts.verify_business_reconciliation import run_reconciliation
from scripts.verify_db_recovery import _capture_full_snapshot, _populate_all_five_agents


def _fp(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _temp_db_url(suffix: str) -> tuple[str, str, str]:
    base_url = make_url(get_settings().database_url)
    admin_url = base_url.set(database="postgres").render_as_string(hide_password=False)
    dbname = f"r3b2vb_t_{suffix}_{uuid4().hex[:6]}"
    db_url = base_url.set(database=dbname).render_as_string(hide_password=False)
    return admin_url, dbname, db_url


@pytest.fixture(scope="module")
def populated_b_db():
    admin_url, dbname, db_url = _temp_db_url("base")
    aeng = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with aeng.connect() as c:
        c.execute(text(f'CREATE DATABASE "{dbname}"'))
    aeng.dispose()
    try:
        migrate(db_url, reset=False)
        fx = _populate_all_five_agents(db_url)
        yield admin_url, dbname, db_url, fx
    finally:
        aeng = create_engine(admin_url, isolation_level="AUTOCOMMIT")
        with aeng.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)'))
        aeng.dispose()


def _with_clone(populated_b_db, suffix: str, mutate_fn):
    admin_url, base_db, _, _ = populated_b_db
    clone_db = f"r3b2vb_n_{suffix}_{uuid4().hex[:6]}"
    clone_url = make_url(admin_url).set(database=clone_db).render_as_string(hide_password=False)
    aeng = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with aeng.connect() as c:
        c.execute(text(f'CREATE DATABASE "{clone_db}" TEMPLATE "{base_db}"'))
    aeng.dispose()
    try:
        eng = create_engine(clone_url)
        try:
            with eng.begin() as conn:
                mutate_fn(conn)
        finally:
            eng.dispose()
        return run_reconciliation(clone_url, label=f"pytest_{suffix}")
    finally:
        aeng = create_engine(admin_url, isolation_level="AUTOCOMMIT")
        with aeng.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{clone_db}" WITH (FORCE)'))
        aeng.dispose()


# ==================== Section 3: Permanent N03, N06, N07, N11-N14 ====================

def test_v3b_n03_incomplete_forecast_trajectory_caught(populated_b_db):
    res = _with_clone(
        populated_b_db, "n03",
        lambda c: c.execute(text("DELETE FROM forecasting.daily_forecast WHERE world_version='r3b2v-recov' AND horizon_step=28")),
    )
    failed = {a["case_id"] for a in res["assertions"] if a["status"] == "FAIL"}
    assert res["all_passed"] is False
    assert "FC-03" in failed
    assert failed <= {"FC-03", "FC-02"}


def test_v3b_n06_isolated_bad_commercial_contribution_caught(populated_b_db):
    def _mut(c):
        src = c.execute(text("SELECT * FROM commercial.recommendation LIMIT 1")).mappings().one()
        c.execute(text("""
            INSERT INTO commercial.recommendation (
                recommendation_id, run_id, agent_id, agent_version, world_version, scenario_id,
                sku, category, location_scope, origin_date, selected_action, alternatives,
                revenue_impact_vs_hold, gross_margin_impact_vs_hold, stock_feasible,
                financial_status, risk_classification, assumption_sensitive, escalation_required,
                status, execution_status, explanation, explanation_source,
                policy_version, calculation_version, evidence_fingerprint, content_checksum,
                requires_human_approval, estimation_flag, reason_codes, assumptions,
                idempotency_key, expires_at, inventory_ref_id, commodity_ref_id, evidence_snapshot
            ) VALUES (
                :id, :run_id, :aid, :aver, :wv, :sc,
                :sku, :cat, :loc, :od, :act, CAST(:alts AS jsonb),
                9999.99, -9999.99, true,
                :fstat, :rcls, false, false,
                'PENDING', :exstat, 'n06 isolated', :esrc,
                :pv, :cv, :efp, :chk,
                true, 'ESTIMATE', ARRAY[]::text[], ARRAY[]::text[],
                'pt-n06-iso', :exp, :inv_ref, :cmdt_ref, CAST(:snap AS jsonb)
            )
        """), {
            "id": uuid4(), "run_id": src["run_id"], "aid": src["agent_id"], "aver": src["agent_version"],
            "wv": src["world_version"], "sc": src["scenario_id"], "sku": src["sku"], "cat": src["category"],
            "loc": src["location_scope"], "od": src["origin_date"], "act": src["selected_action"],
            "alts": json.dumps(src["alternatives"], default=str), "fstat": src["financial_status"],
            "rcls": src["risk_classification"], "exstat": src["execution_status"], "esrc": src["explanation_source"],
            "pv": src["policy_version"], "cv": src["calculation_version"], "efp": _fp("pt-n06-e"), "chk": _fp("pt-n06-c"),
            "exp": src["expires_at"], "inv_ref": src["inventory_ref_id"], "cmdt_ref": src["commodity_ref_id"],
            "snap": json.dumps(src["evidence_snapshot"], default=str),
        })

    res = _with_clone(populated_b_db, "n06", _mut)
    failed = {a["case_id"] for a in res["assertions"] if a["status"] == "FAIL"}
    assert res["all_passed"] is False
    assert failed == {"COMM-02"}


def test_v3b_n07_isolated_invalid_promotion_ref_caught(populated_b_db):
    def _mut(c):
        src = c.execute(text("SELECT * FROM commercial.recommendation LIMIT 1")).mappings().one()
        bad_snap = dict(src["evidence_snapshot"]) if isinstance(src["evidence_snapshot"], dict) else json.loads(src["evidence_snapshot"])
        bad_snap["promotion_ref_id"] = str(uuid4())
        c.execute(text("""
            INSERT INTO commercial.recommendation (
                recommendation_id, run_id, agent_id, agent_version, world_version, scenario_id,
                sku, category, location_scope, origin_date, selected_action, alternatives,
                revenue_impact_vs_hold, gross_margin_impact_vs_hold, stock_feasible,
                financial_status, risk_classification, assumption_sensitive, escalation_required,
                status, execution_status, explanation, explanation_source,
                policy_version, calculation_version, evidence_fingerprint, content_checksum,
                requires_human_approval, estimation_flag, reason_codes, assumptions,
                idempotency_key, expires_at, inventory_ref_id, commodity_ref_id, evidence_snapshot
            ) VALUES (
                :id, :run_id, :aid, :aver, :wv, :sc,
                :sku, :cat, :loc, :od, :act, CAST(:alts AS jsonb),
                :rev, :gm, true,
                :fstat, :rcls, false, false,
                'PENDING', :exstat, 'n07 isolated', :esrc,
                :pv, :cv, :efp, :chk,
                true, 'ESTIMATE', ARRAY[]::text[], ARRAY[]::text[],
                'pt-n07-iso', :exp, :inv_ref, :cmdt_ref, CAST(:snap AS jsonb)
            )
        """), {
            "id": uuid4(), "run_id": src["run_id"], "aid": src["agent_id"], "aver": src["agent_version"],
            "wv": src["world_version"], "sc": src["scenario_id"], "sku": src["sku"], "cat": src["category"],
            "loc": src["location_scope"], "od": src["origin_date"], "act": src["selected_action"],
            "alts": json.dumps(src["alternatives"], default=str),
            "rev": src["revenue_impact_vs_hold"], "gm": src["gross_margin_impact_vs_hold"],
            "fstat": src["financial_status"], "rcls": src["risk_classification"], "exstat": src["execution_status"],
            "esrc": src["explanation_source"], "pv": src["policy_version"], "cv": src["calculation_version"],
            "efp": _fp("pt-n07-e"), "chk": _fp("pt-n07-c"), "exp": src["expires_at"],
            "inv_ref": src["inventory_ref_id"], "cmdt_ref": src["commodity_ref_id"],
            "snap": json.dumps(bad_snap, default=str),
        })

    res = _with_clone(populated_b_db, "n07", _mut)
    failed = {a["case_id"] for a in res["assertions"] if a["status"] == "FAIL"}
    assert res["all_passed"] is False
    assert failed == {"COMM-04"}


def test_v3b_n11_wrong_fulfilled_units_with_consistent_money_caught(populated_b_db):
    """Exact R3B.2V3-B defect: fulfilled=140, funding=28.00, net=427.30, delta=107.70 MUST FAIL."""
    res = _with_clone(
        populated_b_db, "n11",
        lambda c: _insert_promo_clone_row(
            c, ik="pt-n11-ik", campaign_ref="CAMP-PT-N11", created_offset_minutes=-10,
            fulfilled_units=140, unmet_demand_units=10, available_stock_units=500,
            funding_applied="28.00", net_contribution="427.30", delta_vs_baseline="107.70",
            alt_econ_override={
                "fulfilled_units": 140, "unmet_demand_units": 10,
                "promo_revenue": "1260.00", "variable_cogs": "840.70",
                "gross_contribution_before_adjustments": "419.30",
                "verified_funding_applied": "28.00", "net_contribution": "427.30", "delta_vs_baseline": "107.70",
            },
        ),
    )
    failed = {a["case_id"] for a in res["assertions"] if a["status"] == "FAIL"}
    assert res["all_passed"] is False
    assert {"PROMO-07", "PROMO-01", "PROMO-02"}.issubset(failed)


def test_v3b_n12_invalid_selected_funding_id_caught(populated_b_db):
    def _mut(c):
        raw_si = c.execute(text("SELECT source_inputs_json FROM promotion.recommendation WHERE sku='R3B2V-SKU-APP' LIMIT 1")).scalar_one()
        bad_si = dict(raw_si) if isinstance(raw_si, dict) else json.loads(raw_si)
        bad_si["funding_id"] = str(uuid4())
        _insert_promo_clone_row(c, ik="pt-n12-ik", campaign_ref="CAMP-PT-N12", created_offset_minutes=-10, source_inputs_override=bad_si)

    res = _with_clone(populated_b_db, "n12", _mut)
    failed = {a["case_id"] for a in res["assertions"] if a["status"] == "FAIL"}
    assert res["all_passed"] is False
    assert "PROMO-08" in failed


def test_v3b_n13_malformed_funding_provenance_caught(populated_b_db):
    def _mut(c):
        raw_si = c.execute(text("SELECT source_inputs_json FROM promotion.recommendation WHERE sku='R3B2V-SKU-APP' LIMIT 1")).scalar_one()
        bad_si = dict(raw_si) if isinstance(raw_si, dict) else json.loads(raw_si)
        bad_si["funding_per_unit"] = "0.5000"
        bad_si["funding_cap"] = "100.0000"
        _insert_promo_clone_row(c, ik="pt-n13-ik", campaign_ref="CAMP-PT-N13", created_offset_minutes=-10, source_inputs_override=bad_si)

    res = _with_clone(populated_b_db, "n13", _mut)
    failed = {a["case_id"] for a in res["assertions"] if a["status"] == "FAIL"}
    assert res["all_passed"] is False
    assert failed == {"PROMO-09"}


def test_v3b_n14_bad_baseline_or_demand_evidence_caught(populated_b_db):
    res = _with_clone(
        populated_b_db, "n14",
        lambda c: _insert_promo_clone_row(
            c, ik="pt-n14-ik", campaign_ref="CAMP-PT-N14", created_offset_minutes=-10,
            net_contribution="459.25", delta_vs_baseline="200.00",
            alt_econ_override={"baseline_fulfilled_units": 70, "baseline_contribution": "279.65"},
        ),
    )
    failed = {a["case_id"] for a in res["assertions"] if a["status"] == "FAIL"}
    assert res["all_passed"] is False
    assert "PROMO-10" in failed


# ==================== Section 4: Scenario Request Identity & Price Validation ====================

def test_v3b_scenario_raw_intent_distinguishes_collapsed_upside_and_cli_path(tmp_path):
    """Candidate A (upside=160) vs Candidate B (upside=180) with stock=160, central=150, cons=140."""
    eng = get_engine(get_settings().database_url)
    _, pol_digest = load_promotion_policy()
    tag = uuid4().hex[:6]
    wv, sku, sid, cyc = f"scn-v3b-{tag}", f"SCN-{tag}", f"SSCN-{tag}", f"CSCN-{tag}"
    ik_a = f"ik-scn-a-{tag}"
    ik_b = f"ik-scn-b-{tag}"
    spec_a = [{
        "candidate_id": "SCN-C1", "sku": sku, "store_scope": sid,
        "window_start": "2026-12-01", "window_end": "2026-12-08",
        "promo_price": "9.00", "baseline_fulfilled_units": 80,
        "expected_demand_units": 150, "conservative_demand_units": 140,
        "upside_demand_units": 160, "available_stock_units": 160,
        "incremental_fixed_cost": "20.00",
    }]
    spec_b = [{**spec_a[0], "upside_demand_units": 180}]

    fp_a = compute_caller_intent_fingerprint(
        mode="candidates_json", world_version=wv, scenario_id="baseline", category="snacks",
        cycle_id=cyc, business_date=date(2026, 11, 29), explicit_knowledge_cutoff=None,
        budget_limit=None, raw_specs=spec_a, policy_digest=pol_digest,
    )
    fp_b = compute_caller_intent_fingerprint(
        mode="candidates_json", world_version=wv, scenario_id="baseline", category="snacks",
        cycle_id=cyc, business_date=date(2026, 11, 29), explicit_knowledge_cutoff=None,
        budget_limit=None, raw_specs=spec_b, policy_digest=pol_digest,
    )
    assert fp_a != fp_b

    with eng.begin() as conn:
        conn.execute(text("INSERT INTO core.store (store_id,name,region,format,source,world_version) VALUES (:s,:s,'SOUTH','SUPERMARKET','v3b_scn',:w)"), {"s": sid, "w": wv})
        conn.execute(text("INSERT INTO core.product (sku,name,category,brand_tier,pack_size,unit,cost,currency,is_kvi,source,world_version) VALUES (:sku,:sku,'snacks','NATIONAL',1,'kg',6.0050,'GBP',false,'v3b_scn',:w)"), {"sku": sku, "w": wv})
        conn.execute(text("INSERT INTO facts.our_price (sku,price_date,price,source,world_version) VALUES (:sku,'2026-11-29',10.00,'v3b_scn',:w)"), {"sku": sku, "w": wv})
        conn.execute(text("INSERT INTO facts.stock_snapshot (sku,store_id,snapshot_date,on_hand,source,world_version) VALUES (:sku,:s,'2026-11-29',160,'v3b_scn',:w)"), {"sku": sku, "s": sid, "w": wv})
        create_planning_cycle(conn, cycle_id=cyc, world_version=wv, scenario_id="baseline", category="snacks", cycle_start=date(2026, 12, 1), cycle_end=date(2026, 12, 31), budget_limit=Decimal("500.00"))

    # Exercise actual CLI path for persist A, replay A, conflict B (same key), fresh B (new key)!
    fa_path = tmp_path / "cand_a.json"
    fb_path = tmp_path / "cand_b.json"
    fa_path.write_text(json.dumps(spec_a), encoding="utf-8")
    fb_path.write_text(json.dumps(spec_b), encoding="utf-8")
    env = {**os.environ, "DATABASE_URL": get_settings().database_url}
    base_cmd = [
        sys.executable, "-m", "scripts.plan_promotions",
        "--world-version", wv, "--scenario-id", "baseline", "--category", "snacks",
        "--cycle-id", cyc, "--business-date", "2026-11-29", "--persist",
    ]
    p_a1 = subprocess.run([*base_cmd, "--candidates-json", str(fa_path), "--idempotency-key", ik_a], env=env, capture_output=True, text=True)
    assert p_a1.returncode == 0, p_a1.stderr
    out_a1 = json.loads(p_a1.stdout)
    assert out_a1["replayed"] is False and out_a1["request_fingerprint"] == fp_a

    # Mutate stock after persist A -> legitimate replay A still succeeds without rebuilding evidence!
    with eng.begin() as conn:
        conn.execute(text("UPDATE facts.stock_snapshot SET on_hand=99 WHERE sku=:sku AND world_version=:w"), {"sku": sku, "w": wv})

    p_a2 = subprocess.run([*base_cmd, "--candidates-json", str(fa_path), "--idempotency-key", ik_a], env=env, capture_output=True, text=True)
    assert p_a2.returncode == 0, p_a2.stderr
    out_a2 = json.loads(p_a2.stdout)
    assert out_a2["replayed"] is True and out_a2["plan_id"] == out_a1["plan_id"]

    # Attempt B with A's idempotency key -> MUST fail with IDEMPOTENCY_CONTENT_CONFLICT and zero orphan rows!
    p_b_bad = subprocess.run([*base_cmd, "--candidates-json", str(fb_path), "--idempotency-key", ik_a], env=env, capture_output=True, text=True)
    assert p_b_bad.returncode != 0
    assert "IDEMPOTENCY_CONTENT_CONFLICT" in (p_b_bad.stderr + p_b_bad.stdout)
    with eng.connect() as conn:
        assert int(conn.execute(text("SELECT count(*) FROM promotion.portfolio_plan WHERE world_version=:w"), {"w": wv}).scalar_one()) == 1
        assert int(conn.execute(text("SELECT count(*) FROM promotion.recommendation WHERE world_version=:w"), {"w": wv}).scalar_one()) == 1

    # Restore stock and persist B with fresh key -> succeeds!
    with eng.begin() as conn:
        conn.execute(text("UPDATE facts.stock_snapshot SET on_hand=160 WHERE sku=:sku AND world_version=:w"), {"sku": sku, "w": wv})
    p_b_ok = subprocess.run([*base_cmd, "--candidates-json", str(fb_path), "--idempotency-key", ik_b], env=env, capture_output=True, text=True)
    assert p_b_ok.returncode == 0, p_b_ok.stderr
    out_b = json.loads(p_b_ok.stdout)
    assert out_b["replayed"] is False and out_b["request_fingerprint"] == fp_b and out_b["plan_id"] != out_a1["plan_id"]


def test_v3b_rejects_boolean_negative_malformed_scenario_quantities_and_zero_prices():
    _, pol_digest = load_promotion_policy()
    base_spec = {
        "candidate_id": "Q1", "sku": "SKU-1", "store_scope": "S1",
        "window_start": "2026-12-01", "window_end": "2026-12-08",
        "promo_price": "9.00", "baseline_fulfilled_units": 80,
        "expected_demand_units": 150, "incremental_fixed_cost": "20.00",
    }
    for bad_field, bad_val in (
        ("conservative_demand_units", True),
        ("upside_demand_units", False),
        ("conservative_demand_units", -1),
        ("upside_demand_units", 120),  # < expected_demand_units (150)
        ("conservative_demand_units", 160),  # > expected_demand_units (150)
        ("upside_demand_units", "180"),
        ("upside_demand_units", 180.5),
    ):
        with pytest.raises(ValueError):
            compute_caller_intent_fingerprint(
                mode="candidates_json", world_version="w", scenario_id="baseline", category="snacks",
                cycle_id="c", business_date=date(2026, 11, 29), explicit_knowledge_cutoff=None,
                budget_limit=None, raw_specs=[{**base_spec, bad_field: bad_val}], policy_digest=pol_digest,
            )

    with pytest.raises(ValueError):
        evaluate_promotion_economics(
            regular_price=Decimal("10.00"), promo_price=Decimal("9.00"), unit_cost=Decimal("6.0050"),
            baseline_fulfilled_units=80, expected_demand_units=150, available_stock_units=500,
            upside_demand_units=True,
        )

    # Zero and negative regular_price / promo_price rejected, 4dp unit_cost & funding preserved
    base_src = {
        "source_inputs_version": SOURCE_INPUTS_VERSION,
        "promo_price": "9.00", "unit_cost": "6.0050", "currency": "GBP",
        "funding_verified": True, "funding_id": str(uuid4()),
        "funding_per_unit": "0.1234", "funding_cap": "50.0000",
    }
    for bad_p in ("0", "0.00", "-1.00"):
        with pytest.raises(SourceInputsValidationError) as exc_info:
            validate_financial_source_inputs({**base_src, "regular_price": bad_p})
        assert exc_info.value.code == "INVALID_SOURCE_INPUTS"
    ok_src = validate_financial_source_inputs({**base_src, "regular_price": "10.00"})
    assert ok_src.unit_cost == Decimal("6.0050")
    assert ok_src.funding_per_unit == Decimal("0.1234")


def test_v3b_sequence_catalog_metadata_and_23000_exception(populated_b_db):
    _, _, db_url, _ = populated_b_db
    snap, _ = _capture_full_snapshot(db_url)
    assert snap["table_count"] == 64
    assert len(snap["sequences"]) >= 1
    required_keys = {"schema", "name", "data_type", "start_value", "increment_by", "min_value", "max_value", "cache_size", "cycle", "owner", "last_value", "is_called"}
    for seq_meta in snap["sequences"].values():
        assert required_keys.issubset(seq_meta.keys())

    eng = get_engine(db_url)
    with eng.connect() as conn:
        pid = conn.execute(text("SELECT plan_id FROM promotion.portfolio_plan LIMIT 1")).scalar_one()
    with pytest.raises(DBAPIError) as exc_info:
        with eng.begin() as conn:
            conn.execute(text("UPDATE promotion.portfolio_plan SET discovery_summary_json = '{}'::jsonb WHERE plan_id = :id"), {"id": pid})
    assert isinstance(exc_info.value.orig, pg_errors.IntegrityConstraintViolation)
    assert getattr(exc_info.value.orig, "sqlstate", None) == "23000"
