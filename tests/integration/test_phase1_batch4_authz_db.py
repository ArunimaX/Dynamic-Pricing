"""Real PostgreSQL 16 integration tests for SEC-006 (Phase 1 Batch 4):
1. Category-scoped SQL summary queries across >1,000 mixed-category records
   (Commercial, Inventory, Commodity) — proving zero fixed-limit truncation.
2. Escalated recommendation rejection & approval authority across ALL three
   recommendation domains (Commercial, Commodity, Promotion), plus anti-IDOR
   and role boundaries.

Strictly targets disposable `uc4_batch4_authz_test` DB (never `uc4`, `uc4_demo`,
`uc4_provenance_demo`, `uc4_collaboration_demo`, or shared `uc4_test`).
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import json
import os
from urllib.parse import quote, urlsplit
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import psycopg
import pytest
from sqlalchemy import text

from api.main import create_app, get_principal
from db.migrate import migrate
from db.provision_roles import PROTECTED_DBS
from engines.commercial_decision import compute_comm_fp
from infra import audit
from infra.auth import Principal
from infra.db import get_engine
from infra.promotion_store import load_promotion_policy
from infra.settings import get_settings
from mockworld.load import load as load_mockworld
from policy import load_policy_snapshot

FORBIDDEN_DBS = set(PROTECTED_DBS) | {"uc4_test", "uc4_ci", "postgres", "template0", "template1"}
AUTHZ_TEST_DB = "uc4_batch4_authz_test"
HEX64_A = "a" * 64
HEX64_B = "b" * 64


def _to_psycopg_dsn(url: str) -> str:
    if url.startswith("postgresql+psycopg://"):
        return "postgresql://" + url[len("postgresql+psycopg://"):]
    return url


def _admin_maint_url() -> str:
    candidate = (
        os.environ.get("TEST_ADMIN_DATABASE_URL")
        or os.environ.get("TEST_DATABASE_URL")
        or ""
    ).strip()
    if not candidate:
        candidate = get_settings().test_database_url
    try:
        maint_url = urlsplit(candidate)._replace(path="/postgres").geturl()
        with psycopg.connect(_to_psycopg_dsn(maint_url), connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT rolsuper, rolcreatedb FROM pg_roles WHERE rolname = current_user"
                )
                row = cur.fetchone()
                if row is None or not (row[0] or row[1]):
                    pytest.skip("PostgreSQL admin/CREATEDB role required for Batch 4 disposable DB tests")
        return maint_url
    except pytest.skip.Exception:
        raise
    except Exception:
        pytest.skip("Reachable PostgreSQL instance required for Batch 4 integration tests")


def _drop_disposable_db(maint_url: str) -> None:
    with psycopg.connect(_to_psycopg_dsn(maint_url), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {AUTHZ_TEST_DB} WITH (FORCE)")


@pytest.fixture(scope="module")
def authz_db():
    maint_url = _admin_maint_url()
    _drop_disposable_db(maint_url)
    with psycopg.connect(_to_psycopg_dsn(maint_url), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(f"CREATE DATABASE {AUTHZ_TEST_DB}")

    db_url = urlsplit(maint_url)._replace(path=f"/{AUTHZ_TEST_DB}").geturl()
    migrate(db_url)
    load_mockworld(db_url)
    try:
        yield db_url
    finally:
        get_engine.cache_clear()
        _drop_disposable_db(maint_url)


def _fetch_category_skus(eng) -> tuple[str, dict[str, str]]:
    with eng.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO core.product "
                "(sku, name, category, brand_tier, pack_size, unit, cost, is_kvi, source, world_version) "
                "SELECT 'BEV-TEST-001', 'Batch4 Beverage Test 1L', 'beverages', "
                "brand_tier, pack_size, unit, cost, is_kvi, source, world_version "
                "FROM core.product LIMIT 1 "
                "ON CONFLICT DO NOTHING"
            )
        )
        rows = conn.execute(
            text(
                "SELECT category, sku, world_version FROM core.product "
                "WHERE category = ANY(:cats) ORDER BY sku"
            ),
            {"cats": ["cooking_oils", "snacks", "beverages"]},
        ).all()
    sku_by_cat: dict[str, str] = {}
    wv = ""
    for cat, sku, row_wv in rows:
        sku_by_cat.setdefault(str(cat), str(sku))
        wv = str(row_wv)
    assert set(sku_by_cat.keys()) == {"cooking_oils", "snacks", "beverages"}
    return wv, sku_by_cat


def _seed_commodity_refs(cur, sku_by_cat: dict[str, str], today: date, now: datetime) -> dict[str, str]:
    cur.execute(
        "INSERT INTO commodity.instrument "
        "(commodity_id, name, category, grade, market, canonical_unit, quote_currency, source_id, source_quality, valid_from) "
        "VALUES "
        "('TEST-PALM', 'Test Palm Oil', 'oils', 'RBD', 'MDE', 'MT', 'GBP', 'src-test', 'SYNTHETIC', %s), "
        "('TEST-CORN', 'Test Corn', 'grains', 'NO2', 'CBOT', 'MT', 'GBP', 'src-test', 'SYNTHETIC', %s), "
        "('TEST-SUGAR', 'Test Sugar', 'sweeteners', 'RAW', 'ICE', 'MT', 'GBP', 'src-test', 'SYNTHETIC', %s) "
        "ON CONFLICT (commodity_id) DO NOTHING",
        (today, today, today),
    )
    cid_by_cat = {"cooking_oils": "TEST-PALM", "snacks": "TEST-CORN", "beverages": "TEST-SUGAR"}
    for cat, cid in cid_by_cat.items():
        cur.execute(
            "INSERT INTO commodity.product_exposure "
            "(exposure_id, sku, commodity_id, exposure_basis, material_qty_per_unit, measurement_unit, yield_factor, "
            " processing_loss_pct, exposure_fraction, supplier_pass_through, procurement_lag_days, hedged_fraction, "
            " fixed_price_fraction, valid_from, evidence_origin, assumption_status) "
            "VALUES (%s, %s, %s, 'QUANTITY_BOM', 0.5, 'KG', 1.0, 0.0, 0.5, 0.8, 7, 0.0, 0.0, %s, 'POSTGRESQL', 'PROVISIONAL') "
            "ON CONFLICT (exposure_id) DO NOTHING",
            (f"exp-{cat}", sku_by_cat[cat], cid, today),
        )
    return cid_by_cat


# ---------------------------------------------------------------------------
# Test 1: > 1,000 mixed-category records summary SQL scoping
# ---------------------------------------------------------------------------


def test_sec006_summaries_aggregate_in_sql_beyond_1000_records(authz_db: str, monkeypatch: pytest.MonkeyPatch) -> None:
    eng = get_engine(authz_db)
    wv, sku_by_cat = _fetch_category_skus(eng)
    now = datetime.now(UTC)
    today = date(2026, 11, 29)
    expires = now + timedelta(days=7)

    # Counts per category chosen so total = 1,200 (> 1,000 old Python limit) AND
    # cooking_oils rows are inserted with OLDER timestamps so any `LIMIT 1000`
    # before filtering would silently drop cooking_oils rows!
    plan = [
        ("snacks", 400, timedelta(hours=3)),
        ("beverages", 350, timedelta(hours=2)),
        ("cooking_oils", 450, timedelta(hours=1)),
    ]

    comm_run = uuid4()
    inv_run = uuid4()
    cmd_run = uuid4()

    with psycopg.connect(_to_psycopg_dsn(authz_db)) as raw_conn:
        with raw_conn.cursor() as cur:
            cid_by_cat = _seed_commodity_refs(cur, sku_by_cat, today, now)
            cur.execute(
                "INSERT INTO commodity.market_quote "
                "(quote_id, source_obs_id, commodity_id, market, grade, quote_type, price, currency, unit, "
                " effective_at, published_at, ingested_at, source_revision, source_id, evidence_origin, status, quarantine_reasons, content_fingerprint) "
                "VALUES "
                "(%s, 'obs-palm-q', 'TEST-PALM', 'MDE', 'RBD', 'SPOT', 800, 'GBP', 'MT', %s, %s, %s, 1, 'src-test', 'POSTGRESQL', 'QUARANTINED', ARRAY['OUTLIER'], %s), "
                "(%s, 'obs-corn-q', 'TEST-CORN', 'CBOT', 'NO2', 'SPOT', 300, 'GBP', 'MT', %s, %s, %s, 1, 'src-test', 'POSTGRESQL', 'QUARANTINED', ARRAY['OUTLIER'], %s) "
                "ON CONFLICT DO NOTHING",
                (uuid4(), now, now, now, HEX64_A, uuid4(), now, now, now, HEX64_B),
            )
            cur.execute("SELECT location_id FROM inventory.location ORDER BY location_type DESC, location_id LIMIT 1")
            wh_row = cur.fetchone()
            src_loc = str(wh_row[0]) if wh_row else "WH-01"

            cur.execute(
                "INSERT INTO commercial.agent_run (run_id, agent_id, agent_version, world_version, scenario_id, origin_date, status, recommendation_count, policy_version) "
                "VALUES (%s, 'commercial_decision_agent', 'comm@test', %s, 'b4-sum', %s, 'COMPLETED', 1200, 'uc4-policy-1.0')",
                (comm_run, wv, today),
            )
            cur.execute(
                "INSERT INTO inventory.agent_run (run_id, agent_id, agent_version, world_version, scenario_id, origin_date, status, opportunity_count, recommendation_count, policy_version) "
                "VALUES (%s, 'inventory_agent', 'inv@test', %s, 'b4-sum', %s, 'COMPLETED', 1200, 1200, 'uc4-policy-1.0')",
                (inv_run, wv, today),
            )
            cur.execute(
                "INSERT INTO commodity.agent_run (run_id, agent_id, agent_version, world_version, scenario_id, business_date, status, recommendation_count, policy_version) "
                "VALUES (%s, 'commodity_agent', 'cmd@test', %s, 'b4-sum', %s, 'COMPLETED', 1200, 'uc4-policy-1.0')",
                (cmd_run, wv, today),
            )

            comm_rows = []
            inv_rows = []
            cmd_rows = []
            open_esc_oils_id = uuid4()
            open_esc_snacks_id = uuid4()
            first_oils_comm_id = None
            first_snacks_comm_id = None

            for cat, count, age_delta in plan:
                sku = sku_by_cat[cat]
                ts = now - timedelta(days=1) + age_delta
                for i in range(count):
                    st = "APPROVED" if i % 5 == 0 else "PENDING"
                    esc_req = (st == "PENDING" and i % 3 == 0)
                    cid_rec = uuid4()
                    if cat == "cooking_oils" and st == "PENDING" and esc_req and first_oils_comm_id is None:
                        first_oils_comm_id = cid_rec
                    if cat == "snacks" and st == "PENDING" and esc_req and first_snacks_comm_id is None:
                        first_snacks_comm_id = cid_rec

                    comm_rows.append((
                        cid_rec, comm_run, "commercial_decision_agent", "comm@test", wv, "b4-sum",
                        sku, cat, "NATIONAL", today, "HOLD_CURRENT_PRICE", "[]",
                        Decimal("0.00"), Decimal("0.00"), True, "FINANCIALLY_BENEFICIAL",
                        "LOW", False, esc_req, st, "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
                        "Bulk scale check", "template", "uc4-policy-1.0", "calc@1",
                        HEX64_A, HEX64_B, True, "ESTIMATE", ["TEST"], ["TEST"],
                        f"b4-comm:{cat}:{i}", expires, ts, "{}",
                    ))
                    inv_rows.append((
                        uuid4(), inv_run, "inventory_agent", "inv@test", wv, "b4-sum",
                        sku, None, "ST-M01", today, "HOLD" if i % 2 == 0 else "TRANSFER",
                        10, 0, 1, True, "LOW", "FINANCIALLY_BENEFICIAL", "{}",
                        st, "DISABLED_NO_STOCK_MOVED", "Bulk inv check", "template",
                        "uc4-policy-1.0", "calc@1", HEX64_A, HEX64_B, True, "ESTIMATE",
                        ["TEST"], ["TEST"], f"b4-inv:{cat}:{i}", expires, ts,
                    ))
                    cmd_rows.append((
                        uuid4(), cmd_run, "commodity_agent", "cmd@test", cid_by_cat[cat], sku, wv, "b4-sum",
                        today, now, [], "v1", "v1", "uc4-policy-1.0", "calc@1",
                        "LOW", "HOLD" if i % 2 == 0 else "MONITOR_MARKET", "[]", "LOW",
                        st, "DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED", "Bulk cmd check", "template",
                        "HIGH", ["TEST"], ["TEST"], False, esc_req, True, "ESTIMATE",
                        HEX64_A, HEX64_B, f"b4-cmd:{cat}:{i}", expires, ts,
                    ))

            cur.executemany(
                "INSERT INTO commercial.recommendation ("
                "recommendation_id, run_id, agent_id, agent_version, world_version, scenario_id, "
                "sku, category, location_scope, origin_date, selected_action, alternatives, "
                "revenue_impact_vs_hold, gross_margin_impact_vs_hold, stock_feasible, financial_status, "
                "risk_classification, assumption_sensitive, escalation_required, status, execution_status, "
                "explanation, explanation_source, policy_version, calculation_version, "
                "evidence_fingerprint, content_checksum, requires_human_approval, estimation_flag, "
                "reason_codes, assumptions, idempotency_key, expires_at, created_at, evidence_snapshot"
                ") VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                comm_rows,
            )
            cur.executemany(
                "INSERT INTO inventory.recommendation ("
                "recommendation_id, run_id, agent_id, agent_version, world_version, scenario_id, "
                "sku, source_location_id, destination_location_id, origin_date, action_type, "
                "proposed_qty, residual_shortage_qty, case_pack_qty, stock_feasible, risk_classification, "
                "financial_status, impact, status, execution_status, explanation, explanation_source, "
                "policy_version, calculation_version, evidence_fingerprint, content_checksum, "
                "requires_human_approval, estimation_flag, reason_codes, assumptions, idempotency_key, "
                "expires_at, created_at"
                ") VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                inv_rows,
            )
            cur.executemany(
                "INSERT INTO commodity.recommendation ("
                "recommendation_id, agent_run_id, agent_id, agent_version, commodity_id, sku, world_version, scenario_id, "
                "business_date, knowledge_cutoff, source_quote_ids, exposure_version, contract_version, policy_version, calculation_version, "
                "uncertainty, recommended_action, alternative_actions, risk_classification, "
                "status, execution_status, explanation, explanation_source, evidence_quality, reason_codes, assumptions, "
                "assumption_sensitive, escalation_required, requires_human_approval, estimation_flag, "
                "evidence_fingerprint, content_checksum, idempotency_key, expires_at, created_at"
                ") VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                cmd_rows,
            )
            # Active planning commitments split by category SKU
            cur.execute(
                "INSERT INTO inventory.planning_commitment (commitment_id, recommendation_id, world_version, scenario_id, sku, source_location_id, destination_location_id, committed_qty, status) "
                "VALUES (%s, %s, %s, 'b4-sum', %s, %s, 'ST-M01', 25, 'ACTIVE'), "
                "       (%s, %s, %s, 'b4-sum', %s, %s, 'ST-M01', 70, 'ACTIVE')",
                (uuid4(), inv_rows[-1][0], wv, sku_by_cat["cooking_oils"], src_loc, uuid4(), inv_rows[0][0], wv, sku_by_cat["snacks"], src_loc),
            )
            # Open Team Review escalations in two distinct categories
            assert first_oils_comm_id and first_snacks_comm_id
            cur.execute(
                "INSERT INTO collaboration.team_escalation "
                "(escalation_id, recommendation_id, category, submitting_manager_id, submitting_manager_role, shown_checksum, escalation_reason, status) "
                "VALUES (%s, %s, 'cooking_oils', 'simulated:demo.oils.manager', 'pricing_manager', %s, 'Oils escalation test', 'OPEN'), "
                "       (%s, %s, 'snacks', 'simulated:demo.pricing.manager', 'pricing_manager', %s, 'Snacks escalation test', 'OPEN')",
                (open_esc_oils_id, first_oils_comm_id, HEX64_B, open_esc_snacks_id, first_snacks_comm_id, HEX64_B),
            )
        raw_conn.commit()

    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("AUTH_MODE", "demo")
    get_settings.cache_clear()
    try:
        app = create_app(authz_db)
        with TestClient(app) as client:
            # 1. Unrestricted principal sees ALL >= 1,200 records
            app.dependency_overrides[get_principal] = lambda: Principal(
                actor_id="entra:director-all", role="category_director", allowed_categories=None, simulated=False
            )
            comm_all = client.get("/api/commercial/summary").json()
            inv_all = client.get("/api/inventory/summary").json()
            cmd_all = client.get("/api/commodity/summary").json()
            assert comm_all["total_recommendations"] >= 1200
            assert sum(inv_all["by_status"].values()) >= 1200
            assert inv_all["active_committed_units"] >= 95
            assert sum(cmd_all["by_status"].values()) >= 1200
            assert comm_all["pending_escalations"] == 2
            assert cmd_all["quarantined_quotes"] >= 2

            # 2. Single-category restricted manager (`cooking_oils` = 450, inserted AFTER 750 other rows)
            app.dependency_overrides[get_principal] = lambda: Principal(
                actor_id="entra:oils-mgr", role="pricing_manager", allowed_categories=frozenset({"cooking_oils"}), simulated=False
            )
            comm_oils = client.get("/api/commercial/summary").json()
            inv_oils = client.get("/api/inventory/summary").json()
            cmd_oils = client.get("/api/commodity/summary").json()
            assert comm_oils["total_recommendations"] == 450
            assert comm_oils["by_status"]["APPROVED"] == 90
            assert comm_oils["by_status"]["PENDING"] == 360
            assert comm_oils["pending_escalations"] == 1
            assert comm_oils["awaiting_director"] == 1
            assert comm_oils["scoped"] is True

            assert sum(inv_oils["by_status"].values()) == 450
            assert inv_oils["active_committed_units"] == 25
            assert inv_oils["scoped"] is True

            assert sum(cmd_oils["by_status"].values()) == 450
            assert cmd_oils["quarantined_quotes"] == 1
            assert cmd_oils["scoped"] is True

            # 3. Multi-category restricted principal (`cooking_oils` + `snacks` = 850)
            app.dependency_overrides[get_principal] = lambda: Principal(
                actor_id="entra:multi-mgr", role="pricing_manager", allowed_categories=frozenset({"cooking_oils", "snacks"}), simulated=False
            )
            assert client.get("/api/commercial/summary").json()["total_recommendations"] == 850
            assert client.get("/api/commercial/summary").json()["pending_escalations"] == 2
            assert sum(client.get("/api/inventory/summary").json()["by_status"].values()) == 850
            assert client.get("/api/inventory/summary").json()["active_committed_units"] == 95
            assert sum(client.get("/api/commodity/summary").json()["by_status"].values()) == 850

            # 4. Empty category scope (`frozenset()`) fails closed -> zero across all domains
            app.dependency_overrides[get_principal] = lambda: Principal(
                actor_id="entra:empty-scope", role="pricing_manager", allowed_categories=frozenset(), simulated=False
            )
            comm_zero = client.get("/api/commercial/summary").json()
            inv_zero = client.get("/api/inventory/summary").json()
            cmd_zero = client.get("/api/commodity/summary").json()
            assert comm_zero["total_recommendations"] == 0 and comm_zero["pending_escalations"] == 0
            assert inv_zero["by_status"] == {} and inv_zero["active_committed_units"] == 0
            assert cmd_zero["by_status"] == {} and cmd_zero["quarantined_quotes"] == 0
        app.dependency_overrides.clear()
    finally:
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Test 2: Escalated Rejection & Approval Authority Across Commercial, Commodity, Promotion
# ---------------------------------------------------------------------------


def test_sec006_escalated_rejection_and_approval_authority_all_three_domains(authz_db: str) -> None:
    eng = get_engine(authz_db)
    wv, sku_by_cat = _fetch_category_skus(eng)
    now = datetime.now(UTC)
    today = date(2026, 11, 29)
    expires = now + timedelta(days=7)
    comm_pol_sha = load_policy_snapshot("commercial_decision.v1").sha256
    _promo_pol, promo_pol_digest = load_promotion_policy()

    def _insert_comm(conn, *, sku: str, cat: str, escalation_required: bool) -> tuple[UUID, str]:
        rid = uuid4()
        run_id = uuid4()
        ev = {
            "evidence_origin": "DIRECT_CALL",
            "policy_file_sha256": comm_pol_sha,
            "forecast_run_id": None,
        }
        ev_fp = compute_comm_fp(ev)
        chk = compute_comm_fp({"ev_fp": ev_fp, "action": "HOLD_CURRENT_PRICE"})
        conn.execute(
            text(
                "INSERT INTO commercial.agent_run (run_id, agent_id, agent_version, world_version, scenario_id, origin_date, status, recommendation_count, policy_version) "
                "VALUES (:r, 'commercial_decision_agent', 'comm@b4', :wv, 'b4-authz', :od, 'COMPLETED', 1, 'uc4-policy-1.0')"
            ),
            {"r": run_id, "wv": wv, "od": today},
        )
        conn.execute(
            text(
                "INSERT INTO commercial.recommendation ("
                "recommendation_id, run_id, agent_id, agent_version, world_version, scenario_id, "
                "sku, category, location_scope, origin_date, selected_action, alternatives, "
                "revenue_impact_vs_hold, gross_margin_impact_vs_hold, stock_feasible, financial_status, "
                "risk_classification, assumption_sensitive, escalation_required, status, execution_status, "
                "explanation, explanation_source, policy_version, calculation_version, "
                "evidence_fingerprint, content_checksum, requires_human_approval, estimation_flag, "
                "reason_codes, assumptions, idempotency_key, expires_at, evidence_snapshot"
                ") VALUES ("
                ":id, :r, 'commercial_decision_agent', 'comm@b4', :wv, 'b4-authz', "
                ":sku, :cat, 'NATIONAL', :od, 'HOLD_CURRENT_PRICE', '[]', "
                "0, 0, true, 'FINANCIALLY_BENEFICIAL', "
                "'LOW', false, :esc, 'PENDING', 'DISABLED_NO_COMMERCIAL_ACTION_EXECUTED', "
                "'Authority boundary test', 'template', 'uc4-policy-1.0', 'calc@1', "
                ":fp, :chk, true, 'ESTIMATE', ARRAY['TEST'], ARRAY['TEST'], :ikey, :exp, CAST(:ev AS jsonb)"
                ")"
            ),
            {
                "id": rid, "r": run_id, "wv": wv, "sku": sku, "cat": cat, "od": today,
                "esc": escalation_required, "fp": ev_fp, "chk": chk, "ikey": f"b4-comm-a:{rid}",
                "exp": expires, "ev": json.dumps(ev),
            },
        )
        return rid, chk

    def _insert_cmd(conn, *, sku: str, escalation_required: bool) -> tuple[UUID, str]:
        rid = uuid4()
        run_id = uuid4()
        chk = f"{uuid4().hex}{uuid4().hex}"
        conn.execute(
            text(
                "INSERT INTO commodity.agent_run (run_id, agent_id, agent_version, world_version, scenario_id, business_date, status, recommendation_count, policy_version) "
                "VALUES (:r, 'commodity_agent', 'cmd@b4', :wv, 'b4-authz', :od, 'COMPLETED', 1, 'uc4-policy-1.0')"
            ),
            {"r": run_id, "wv": wv, "od": today},
        )
        conn.execute(
            text(
                "INSERT INTO commodity.recommendation ("
                "recommendation_id, agent_run_id, agent_id, agent_version, commodity_id, sku, world_version, scenario_id, "
                "business_date, knowledge_cutoff, source_quote_ids, exposure_version, contract_version, policy_version, calculation_version, "
                "uncertainty, recommended_action, alternative_actions, risk_classification, "
                "status, execution_status, explanation, explanation_source, evidence_quality, reason_codes, assumptions, "
                "assumption_sensitive, escalation_required, requires_human_approval, estimation_flag, "
                "evidence_fingerprint, content_checksum, idempotency_key, expires_at"
                ") VALUES ("
                ":id, :r, 'commodity_agent', 'cmd@b4', 'TEST-PALM', :sku, :wv, 'b4-authz', "
                ":od, :kc, ARRAY[]::uuid[], 'v1', 'v1', 'uc4-policy-1.0', 'calc@1', "
                "'LOW', 'HOLD', '[]', 'LOW', "
                "'PENDING', 'DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED', 'Cmd authority check', 'template', 'HIGH', ARRAY['TEST'], ARRAY['TEST'], "
                "false, :esc, true, 'ESTIMATE', :fp, :chk, :ikey, :exp"
                ")"
            ),
            {"id": rid, "r": run_id, "sku": sku, "wv": wv, "od": today, "kc": now, "esc": escalation_required, "fp": HEX64_A, "chk": chk, "ikey": f"b4-cmd-a:{rid}", "exp": expires},
        )
        return rid, chk

    def _insert_promo(conn, *, sku: str, cat: str, requires_escalation: bool) -> tuple[UUID, str]:
        rid = uuid4()
        run_id = uuid4()
        chk = f"{uuid4().hex}{uuid4().hex}"
        conn.execute(
            text(
                "INSERT INTO promotion.agent_run (run_id, agent_version, world_version, scenario_id, business_date, policy_version, policy_digest, status, recommendation_count) "
                "VALUES (:r, 'promo@b4', :wv, 'b4-authz', :od, 'uc4-promo-policy-1.0', :pd, 'COMPLETED', 1)"
            ),
            {"r": run_id, "wv": wv, "od": today, "pd": promo_pol_digest},
        )
        conn.execute(
            text(
                "INSERT INTO promotion.recommendation ("
                "recommendation_id, run_id, world_version, scenario_id, campaign_ref, campaign_revision, "
                "category, sku, store_scope, business_date, knowledge_cutoff, window_start, window_end, "
                "action, recommended_discount_pct, recommended_promo_price, regular_price, currency, "
                "net_contribution, delta_vs_baseline, conservative_delta, upside_delta, "
                "available_stock_units, fulfilled_units, unmet_demand_units, funding_applied, incremental_fixed_cost, "
                "requires_escalation, reason_codes, alternatives_json, explanation, policy_version, policy_digest, calculation_version, "
                "evidence_ids, evidence_fingerprint, content_checksum, impact_classification, execution_status, status, idempotency_key"
                ") VALUES ("
                ":id, :r, :wv, 'b4-authz', :cref, 1, :cat, :sku, 'ALL', :od, :kc, :ws, :we, "
                "'RETAIN_BASELINE', 0, 2.00, 2.00, 'GBP', 100, 0, 0, 0, "
                "100, 50, 0, 0, 0, :esc, '[\"TEST\"]', '[]', 'Promo authority check', "
                "'uc4-promo-policy-1.0', :pd, 'calc@1', '[]', :fp, :chk, 'ESTIMATE', 'DISABLED_NO_PROMOTION_EXECUTED', 'PENDING', :ikey"
                ")"
            ),
            {
                "id": rid, "r": run_id, "wv": wv, "cref": f"CAMP-{rid.hex[:8]}", "cat": cat, "sku": sku,
                "od": today, "kc": now, "ws": today + timedelta(days=5), "we": today + timedelta(days=12),
                "esc": requires_escalation, "pd": promo_pol_digest, "fp": HEX64_A, "chk": chk, "ikey": f"b4-promo-a:{rid}",
            },
        )
        return rid, chk

    with psycopg.connect(_to_psycopg_dsn(authz_db)) as raw_conn:
        with raw_conn.cursor() as cur:
            _seed_commodity_refs(cur, sku_by_cat, today, now)
        raw_conn.commit()

    with eng.begin() as conn:
        oils_sku = sku_by_cat["cooking_oils"]
        snacks_sku = sku_by_cat["snacks"]
        # Commercial fixtures
        comm_tr_id, comm_tr_chk = _insert_comm(conn, sku=oils_sku, cat="cooking_oils", escalation_required=False)
        comm_flag_rej_id, comm_flag_rej_chk = _insert_comm(conn, sku=oils_sku, cat="cooking_oils", escalation_required=True)
        comm_flag_app_id, comm_flag_app_chk = _insert_comm(conn, sku=oils_sku, cat="cooking_oils", escalation_required=True)
        comm_mgr_ok_id, comm_mgr_ok_chk = _insert_comm(conn, sku=oils_sku, cat="cooking_oils", escalation_required=False)
        # Commodity fixtures
        cmd_esc_rej_id, cmd_esc_rej_chk = _insert_cmd(conn, sku=oils_sku, escalation_required=True)
        cmd_esc_app_id, cmd_esc_app_chk = _insert_cmd(conn, sku=oils_sku, escalation_required=True)
        cmd_mgr_ok_id, cmd_mgr_ok_chk = _insert_cmd(conn, sku=oils_sku, escalation_required=False)
        cmd_snacks_id, cmd_snacks_chk = _insert_cmd(conn, sku=snacks_sku, escalation_required=False)
        # Promotion fixtures
        promo_esc_rej_id, promo_esc_rej_chk = _insert_promo(conn, sku=oils_sku, cat="cooking_oils", requires_escalation=True)
        promo_esc_app_id, promo_esc_app_chk = _insert_promo(conn, sku=oils_sku, cat="cooking_oils", requires_escalation=True)
        promo_mgr_ok_id, promo_mgr_ok_chk = _insert_promo(conn, sku=oils_sku, cat="cooking_oils", requires_escalation=False)
        promo_snacks_id, promo_snacks_chk = _insert_promo(conn, sku=snacks_sku, cat="snacks", requires_escalation=False)

    app = create_app(authz_db, app_env="testing", auth_mode="demo")
    mgr = {"X-UC4-Demo-Principal": "demo.pricing.manager"}
    oils_mgr = {"X-UC4-Demo-Principal": "demo.oils.manager"}
    director = {"X-UC4-Demo-Principal": "demo.category.director"}
    viewer = {"X-UC4-Demo-Principal": "demo.viewer"}
    employee = {"X-UC4-Demo-Principal": "demo.employee"}

    with TestClient(app) as client:
        # ---- DOMAIN 1: COMMERCIAL ----
        # Escalate comm_tr_id into Team Review
        esc_res = client.post(
            f"/api/commercial/recommendations/{comm_tr_id}/escalate",
            headers=mgr,
            json={"shown_checksum": comm_tr_chk, "reason": "Escalate for director decision"},
        )
        assert esc_res.status_code == 201, esc_res.text
        esc_id = esc_res.json()["escalation_id"]

        # Open Team Review escalation blocks generic /approve AND /reject for BOTH manager and director (409 USE_TEAM_REVIEW_ENDPOINT)
        for hdr in (mgr, oils_mgr, director):
            for action in ("approve", "reject"):
                r_bypass = client.post(
                    f"/api/commercial/recommendations/{comm_tr_id}/{action}",
                    headers=hdr,
                    json={"reason": "Attempted Team Review bypass", "shown_checksum": comm_tr_chk, "acknowledge_unvalidated_assumptions": True},
                )
                assert r_bypass.status_code == 409
                assert "USE_TEAM_REVIEW_ENDPOINT" in r_bypass.json()["detail"]["reason_codes"]

        # Manager cannot decide Team Review escalation either (403)
        assert client.post(
            f"/api/team-review/{esc_id}/reject",
            headers=mgr,
            json={"reason": "Manager unauthorized for Team Review", "shown_checksum": comm_tr_chk, "acknowledge_unvalidated_assumptions": False},
        ).status_code == 403

        # Director resolves Team Review escalation via dedicated /team-review endpoint -> REJECTED
        tr_rej = client.post(
            f"/api/team-review/{esc_id}/reject",
            headers=director,
            json={"reason": "Director rejects escalated proposal in Team Review", "shown_checksum": comm_tr_chk, "acknowledge_unvalidated_assumptions": False},
        )
        assert tr_rej.status_code == 200, tr_rej.text
        assert tr_rej.json()["outcome"] == "REJECTED"

        # Flagged escalation_required=true without Team Review row blocks pricing_manager on BOTH approve & reject (403)
        for action in ("approve", "reject"):
            assert client.post(
                f"/api/commercial/recommendations/{comm_flag_rej_id}/{action}",
                headers=mgr,
                json={"reason": "Manager blocked on escalated flag", "shown_checksum": comm_flag_rej_chk, "acknowledge_unvalidated_assumptions": True},
            ).status_code == 403

        # Viewer & Employee blocked (403)
        for non_decider in (viewer, employee):
            assert client.post(
                f"/api/commercial/recommendations/{comm_mgr_ok_id}/reject",
                headers=non_decider,
                json={"reason": "Non-decider rejection attempt", "shown_checksum": comm_mgr_ok_chk, "acknowledge_unvalidated_assumptions": False},
            ).status_code == 403

        # Director rejects and approves escalated commercial recs; Manager still rejects non-escalated
        assert client.post(
            f"/api/commercial/recommendations/{comm_flag_rej_id}/reject",
            headers=director,
            json={"reason": "Director rejects escalated commercial item", "shown_checksum": comm_flag_rej_chk, "acknowledge_unvalidated_assumptions": False},
        ).json()["outcome"] == "REJECTED"
        assert client.post(
            f"/api/commercial/recommendations/{comm_flag_app_id}/approve",
            headers=director,
            json={"reason": "Director approves escalated commercial item", "shown_checksum": comm_flag_app_chk, "acknowledge_unvalidated_assumptions": True},
        ).json()["outcome"] == "APPROVED"
        assert client.post(
            f"/api/commercial/recommendations/{comm_mgr_ok_id}/reject",
            headers=mgr,
            json={"reason": "Manager rejects non-escalated commercial item", "shown_checksum": comm_mgr_ok_chk, "acknowledge_unvalidated_assumptions": False},
        ).json()["outcome"] == "REJECTED"

        # ---- DOMAIN 2: COMMODITY ----
        for action in ("approve", "reject"):
            assert client.post(
                f"/api/commodity/recommendations/{cmd_esc_rej_id}/{action}",
                headers=mgr,
                json={"reason": "Manager blocked on escalated commodity", "shown_checksum": cmd_esc_rej_chk, "acknowledge_unvalidated_assumptions": True},
            ).status_code == 403

        # Out-of-category oils_mgr blocked on snacks (403); viewer & employee blocked (403)
        for action in ("approve", "reject"):
            assert client.post(
                f"/api/commodity/recommendations/{cmd_snacks_id}/{action}",
                headers=oils_mgr,
                json={"reason": "Cross-category denial", "shown_checksum": cmd_snacks_chk, "acknowledge_unvalidated_assumptions": True},
            ).status_code == 403
        for non_decider in (viewer, employee):
            assert client.post(
                f"/api/commodity/recommendations/{cmd_mgr_ok_id}/reject",
                headers=non_decider,
                json={"reason": "Non-decider denial", "shown_checksum": cmd_mgr_ok_chk, "acknowledge_unvalidated_assumptions": False},
            ).status_code == 403

        # Director approves/rejects escalated commodity recs; Manager still rejects non-escalated
        assert client.post(
            f"/api/commodity/recommendations/{cmd_esc_rej_id}/reject",
            headers=director,
            json={"reason": "Director rejects escalated commodity item", "shown_checksum": cmd_esc_rej_chk, "acknowledge_unvalidated_assumptions": False},
        ).json()["outcome"] == "REJECTED"
        assert client.post(
            f"/api/commodity/recommendations/{cmd_esc_app_id}/approve",
            headers=director,
            json={"reason": "Director approves escalated commodity item", "shown_checksum": cmd_esc_app_chk, "acknowledge_unvalidated_assumptions": True},
        ).json()["outcome"] == "APPROVED"
        assert client.post(
            f"/api/commodity/recommendations/{cmd_mgr_ok_id}/reject",
            headers=mgr,
            json={"reason": "Manager rejects non-escalated commodity item", "shown_checksum": cmd_mgr_ok_chk, "acknowledge_unvalidated_assumptions": False},
        ).json()["outcome"] == "REJECTED"

        # ---- DOMAIN 3: PROMOTION ----
        for outcome_path, decision_val in (("approve", "APPROVED"), ("reject", "REJECTED")):
            r_p_mgr = client.post(
                f"/api/promotion/recommendations/{promo_esc_rej_id}/{outcome_path}",
                headers=mgr,
                json={
                    "decision": decision_val,
                    "reason": "Manager blocked on escalated promo",
                    "shown_checksum": promo_esc_rej_chk,
                    "acknowledged_estimate": True,
                    "acknowledged_risks": True,
                },
            )
            assert r_p_mgr.status_code == 403, f"expected 403 for manager promo {outcome_path}, got {r_p_mgr.status_code}"

            assert client.post(
                f"/api/promotion/recommendations/{promo_snacks_id}/{outcome_path}",
                headers=oils_mgr,
                json={
                    "decision": decision_val,
                    "reason": "Cross-category promo denial",
                    "shown_checksum": promo_snacks_chk,
                    "acknowledged_estimate": True,
                    "acknowledged_risks": True,
                },
            ).status_code == 403

        for non_decider in (viewer, employee):
            assert client.post(
                f"/api/promotion/recommendations/{promo_mgr_ok_id}/reject",
                headers=non_decider,
                json={
                    "decision": "REJECTED",
                    "reason": "Non-decider promo denial",
                    "shown_checksum": promo_mgr_ok_chk,
                    "acknowledged_estimate": True,
                    "acknowledged_risks": False,
                },
            ).status_code == 403

        # Director approves/rejects escalated promotions; Manager rejects non-escalated promotion
        assert client.post(
            f"/api/promotion/recommendations/{promo_esc_rej_id}/reject",
            headers=director,
            json={
                "decision": "REJECTED",
                "reason": "Director rejects escalated promotion",
                "shown_checksum": promo_esc_rej_chk,
                "acknowledged_estimate": True,
                "acknowledged_risks": False,
            },
        ).json()["decision"] == "REJECTED"
        assert client.post(
            f"/api/promotion/recommendations/{promo_esc_app_id}/approve",
            headers=director,
            json={
                "decision": "APPROVED",
                "reason": "Director approves escalated promotion",
                "shown_checksum": promo_esc_app_chk,
                "acknowledged_estimate": True,
                "acknowledged_risks": True,
            },
        ).json()["decision"] == "APPROVED"
        assert client.post(
            f"/api/promotion/recommendations/{promo_mgr_ok_id}/reject",
            headers=mgr,
            json={
                "decision": "REJECTED",
                "reason": "Manager rejects non-escalated promotion",
                "shown_checksum": promo_mgr_ok_chk,
                "acknowledged_estimate": True,
                "acknowledged_risks": False,
            },
        ).json()["decision"] == "REJECTED"

    with eng.connect() as conn:
        assert audit.verify_chain(conn)["valid"] is True
