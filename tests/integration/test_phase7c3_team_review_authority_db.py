"""Phase 7C-3 PostgreSQL integration tests for canonical Team Review authority & legacy reconciliation.

Strictly targets TEST_DATABASE_URL (uc4_phase7c_preview). Never touches uc4, uc4_demo, or uc4_provenance_demo.
"""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from api.main import create_app
from db.migrate import migrate
from engines.commercial_decision import compute_comm_fp
from infra import audit
from infra.auth import DEMO_HEADER
from infra.db import get_engine
from policy import load_policy_snapshot

FORBIDDEN_DBS = {"uc4", "uc4_demo", "uc4_provenance_demo"}


def _safe_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    db_name = urlsplit(url).path.lstrip("/")
    assert db_name not in FORBIDDEN_DBS, f"Refusing to run against {db_name!r}"
    return url


def _insert_rec(
    conn,
    *,
    sku: str,
    category: str,
    status: str,
    escalation_required: bool,
    assumption_sensitive: bool = False,
    financial_status: str = "FINANCIALLY_BENEFICIAL",
) -> tuple[UUID, str]:
    run_id = uuid4()
    rec_id = uuid4()
    now_utc = datetime.now(UTC)
    origin_date = now_utc.date()
    expires_at = now_utc + timedelta(days=7)
    pol_sha = load_policy_snapshot("commercial_decision.v1").sha256

    conn.execute(
        text(
            """
            INSERT INTO commercial.agent_run
              (run_id, agent_id, agent_version, world_version, scenario_id, origin_date, status, recommendation_count, policy_version)
            VALUES
              (:rid, 'commercial_decision_agent', 'comm-agent@1.0.0', 'manual-intake', :sc, :od, 'COMPLETED', 1, 'uc4-policy-1.0')
            """
        ),
        {"rid": run_id, "sc": f"p7c3-{sku}-{uuid4().hex[:6]}", "od": origin_date},
    )
    ev_snap = {
        "snapshot_schema_version": "2.0",
        "source_type": "PHASE7C3_SYNTHETIC_FIXTURE",
        "evidence_origin": "DIRECT_CALL",
        "policy_file_sha256": pol_sha,
        "agent_contributions": [],
    }
    ev_fp = compute_comm_fp(ev_snap)
    chk = compute_comm_fp({"ev_fp": ev_fp, "action": "HOLD_CURRENT_PRICE"})

    conn.execute(
        text(
            """
            INSERT INTO commercial.recommendation (
              recommendation_id, run_id, agent_id, agent_version, world_version, scenario_id,
              sku, category, location_scope, origin_date, selected_action, alternatives,
              revenue_impact_vs_hold, gross_margin_impact_vs_hold, stock_feasible,
              financial_status, risk_classification, assumption_sensitive, escalation_required,
              status, execution_status, explanation, explanation_source,
              policy_version, calculation_version, evidence_fingerprint, content_checksum,
              requires_human_approval, estimation_flag, reason_codes, assumptions,
              evidence_snapshot, idempotency_key, expires_at
            ) VALUES (
              :rec_id, :run_id, 'commercial_decision_agent', 'comm-agent@1.0.0', 'manual-intake', :sc,
              :sku, :cat, 'NATIONAL', :od, 'HOLD_CURRENT_PRICE', '[]'::jsonb,
              0, 0, true,
              :fin, 'MODERATE', :asens, :esc,
              :st, 'DISABLED_NO_COMMERCIAL_ACTION_EXECUTED', :exp, 'template',
              'uc4-policy-1.0', 'p7c3@1.0.0', :efp, :chk,
              true, 'ESTIMATE', ARRAY['PHASE7C3_FIXTURE'], ARRAY[]::text[],
              CAST(:snap AS jsonb), :idem, :exps
            )
            """
        ),
        {
            "rec_id": rec_id,
            "run_id": run_id,
            "sc": f"p7c3-{sku}",
            "sku": sku,
            "cat": category,
            "od": origin_date,
            "fin": financial_status,
            "asens": assumption_sensitive,
            "esc": escalation_required,
            "st": status,
            "exp": f"Phase 7C-3 synthetic fixture for {sku}",
            "efp": ev_fp,
            "chk": chk,
            "snap": json.dumps(ev_snap),
            "idem": f"p7c3-{rec_id}",
            "exps": expires_at,
        },
    )
    return rec_id, chk


def test_canonical_team_review_authority_counters_and_legacy_reconciliation(monkeypatch):
    url = _safe_url()
    eng = get_engine(url)
    with eng.connect() as c:
        assert c.execute(text("SELECT current_database()")).scalar() not in FORBIDDEN_DBS
    migrate(url)

    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("AUTH_MODE", "demo")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    from infra import settings as settings_mod
    settings_mod.get_settings.cache_clear()

    # Seed the 5 exact synthetic states (no deletes from immutable commercial.recommendation).
    with eng.begin() as conn:
        mgr_pending_id, mgr_pending_chk = _insert_rec(conn, sku="P7C3-MGR", category="cooking_oils", status="PENDING", escalation_required=False)
        esc_id_rec, esc_chk = _insert_rec(conn, sku="P7C3-ESC", category="snacks", status="PENDING", escalation_required=True)
        legacy_id, _ = _insert_rec(conn, sku="P7C3-LEG", category="snacks", status="PENDING", escalation_required=True)
        _insert_rec(conn, sku="P7C3-APP", category="cooking_oils", status="APPROVED", escalation_required=False)
        _insert_rec(conn, sku="P7C3-REJ", category="cooking_oils", status="REJECTED", escalation_required=False)

    app = create_app(db_url=url, app_env="testing", auth_mode="demo")
    mgr = {DEMO_HEADER: "demo.pricing.manager"}
    director = {DEMO_HEADER: "demo.category.director"}

    try:
        with TestClient(app) as client:
            # Formally escalate P7C3-ESC through the API so a real collaboration.team_escalation row exists
            esc_resp = client.post(
                f"/api/commercial/recommendations/{esc_id_rec}/escalate",
                headers=mgr,
                json={"shown_checksum": esc_chk, "reason": "Requesting director approval for snacks shortage"},
            )
            assert esc_resp.status_code == 201, esc_resp.text
            team_esc_id = esc_resp.json()["escalation_id"]

            # 1. Verify exact distinct summary counters (no conflation of legacy flag vs persisted row!)
            s = client.get("/api/commercial/summary", headers=director).json()
            assert s["team_review_schema_available"] is True
            assert s["pending_escalations"] == s["awaiting_director"]
            assert s["awaiting_director"] >= 1
            assert s["awaiting_manager"] >= 1
            assert s["legacy_escalations_needing_reconciliation"] >= 1
            assert s["total_recommendations"] == sum(s["by_status"].values())

            # 2. Verify reconciliation states on each recommendation detail
            d_mgr = client.get(f"/api/commercial/recommendations/{mgr_pending_id}", headers=mgr).json()
            assert d_mgr["team_escalation_state"] == "NONE"
            assert d_mgr["open_team_escalation"] is None

            d_esc = client.get(f"/api/commercial/recommendations/{esc_id_rec}", headers=director).json()
            assert d_esc["team_escalation_state"] == "OPEN_TEAM_REVIEW"
            assert d_esc["open_team_escalation"]["escalation_id"] == team_esc_id
            assert d_esc["open_team_escalation"]["submitting_manager_id"] == "simulated:demo.pricing.manager"

            d_leg = client.get(f"/api/commercial/recommendations/{legacy_id}", headers=director).json()
            assert d_leg["team_escalation_state"] == "LEGACY_ESCALATION_REQUIRES_RECONCILIATION"
            assert d_leg["open_team_escalation"] is None

            # 3. EXCLUSIVE AUTHORITY: Director CANNOT decide open-escalated rec via generic commercial endpoint!
            bypass_dir = client.post(
                f"/api/commercial/recommendations/{esc_id_rec}/approve",
                headers=director,
                json={"shown_checksum": esc_chk, "reason": "Attempted generic endpoint bypass", "acknowledge_unvalidated_assumptions": True},
            )
            assert bypass_dir.status_code == 409
            assert "USE_TEAM_REVIEW_ENDPOINT" in bypass_dir.json()["detail"]["reason_codes"]

            bypass_mgr = client.post(
                f"/api/commercial/recommendations/{esc_id_rec}/reject",
                headers=mgr,
                json={"shown_checksum": esc_chk, "reason": "Manager bypass attempt", "acknowledge_unvalidated_assumptions": False},
            )
            assert bypass_mgr.status_code == 409
            assert "USE_TEAM_REVIEW_ENDPOINT" in bypass_mgr.json()["detail"]["reason_codes"]

            # 4. Director decides EXCLUSIVELY through Team Review endpoint
            ok = client.post(
                f"/api/team-review/{team_esc_id}/approve",
                headers=director,
                json={"shown_checksum": esc_chk, "reason": "Approved in canonical Team Review workflow", "acknowledge_unvalidated_assumptions": True},
            )
            assert ok.status_code == 200, ok.text
            assert ok.json()["escalation_status"] == "APPROVED"

            # 5. Duplicate decision returns 409
            dup = client.post(
                f"/api/team-review/{team_esc_id}/approve",
                headers=director,
                json={"shown_checksum": esc_chk, "reason": "Duplicate click", "acknowledge_unvalidated_assumptions": True},
            )
            assert dup.status_code == 409

            # 6. Completed escalation reflects COMPLETED_TEAM_REVIEW
            d_done = client.get(f"/api/commercial/recommendations/{esc_id_rec}", headers=director).json()
            assert d_done["team_escalation_state"] == "COMPLETED_TEAM_REVIEW"
            assert d_done["open_team_escalation"] is None

            # 7. Manager CAN still decide a pending non-escalated recommendation
            m_ok = client.post(
                f"/api/commercial/recommendations/{mgr_pending_id}/approve",
                headers=mgr,
                json={"shown_checksum": mgr_pending_chk, "reason": "Manager approves non-escalated hold", "acknowledge_unvalidated_assumptions": False},
            )
            assert m_ok.status_code == 200, m_ok.text

        with eng.connect() as conn:
            assert audit.verify_chain(conn)["valid"] is True
    finally:
        settings_mod.get_settings.cache_clear()
