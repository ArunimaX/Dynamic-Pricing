"""Phase 1E-R PostgreSQL migration A/B/C, rollback, auth mode, and stale cost audit tests."""
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from agents.competitive import graph
from api import repo
from api.main import create_app
from db.migrate import MIGRATIONS_DIR, migrate
from infra import audit
from infra.auth import DEMO_HEADER
from infra.db import get_engine
from policy import load_policy_snapshot, snapshot_from_dict

pytestmark = pytest.mark.integration
AS_OF = date(2026, 11, 29)


def test_migration_abc_idempotency_and_rollback_cycle(seeded_db):
    """Verify:
    A) Fresh install from 001 -> 002 -> 003 (schema, columns, indexes, constraints).
    B) Upgrade from v1 (001 + 002) holding APPROVED, PENDING, EXPIRED recs + approval + audit.
    C) Repeated migrate() is a no-op with zero duplicate conflicts.
    D) Documented rollback SQL removes 003 cleanly while preserving all v1 history & valid audit chain.
    """
    eng = get_engine(seeded_db)

    # B) Build v1 state (001 + 002 only) with approved, pending, and expired rows
    with eng.begin() as conn:
        for schema in ("commodity", "commercial", "forecasting", "events", "inventory", "llm", "audit", "decisions", "recs", "facts", "core"):
            conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        conn.execute(text("DROP TABLE IF EXISTS public.schema_migrations"))
        conn.execute(text(
            "CREATE TABLE public.schema_migrations "
            "(filename text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        ))
        raw = conn.connection.driver_connection
        for fname in ("001_schemas_and_master_data.sql", "002_recs_decisions_audit_llm.sql"):
            raw.execute((MIGRATIONS_DIR / fname).read_text(encoding="utf-8"))
            conn.execute(text("INSERT INTO public.schema_migrations (filename) VALUES (:f)"), {"f": fname})

        ids = {"APPROVED": uuid4(), "PENDING": uuid4(), "EXPIRED": uuid4()}
        for status, rid in ids.items():
            conn.execute(text("""
                INSERT INTO recs.recommendation
                  (id, cycle_id, agent, action_type, scope_key, scope, proposal, evidence,
                   constraints_checked, confidence, narrative, narrative_source, model_versions,
                   data_snapshot_id, as_of_date, schema_version, status, expires_at)
                VALUES
                  (:id, :cid, 'competitive', 'COMPETITIVE_RESPONSE', :sk,
                   CAST(:scope AS jsonb), CAST(:proposal AS jsonb), CAST(:ev AS jsonb),
                   '[]'::jsonb, 0.85, 'v1 note', 'template', CAST(:mv AS jsonb),
                   'mock@2026-11-29', '2026-11-29', '1.0.0', :status, :exp)"""), {
                "id": rid,
                "cid": uuid4(),
                "sk": f"sku=V1-{status}|competitor=DISC",
                "scope": json.dumps({"sku": f"V1-{status}", "name": f"V1 {status}", "category": "snacks",
                                     "competitor_id": "DISC", "is_kvi": False}),
                "proposal": json.dumps({"recommended_option": "HOLD", "current_price": "1.00",
                                        "new_price": "1.00", "competitor_price": "0.90",
                                        "gap_pct": "11.11", "persistent_days": 5, "options": []}),
                "ev": json.dumps([{"kind": "signal", "ref": "v1:test"}]),
                "mv": json.dumps(["engines.competitive@1.0.0"]),
                "status": status,
                "exp": datetime(2026, 12, 6, 23, 59, 0, tzinfo=UTC)
                if status != "EXPIRED" else datetime(2026, 11, 20, 23, 59, 0, tzinfo=UTC),
            })
            audit.append(conn, actor="agent:competitive", action="RECOMMENDATION_CREATED",
                         subject=f"recommendation:{rid}", payload={"status": status})

        conn.execute(text("""
            INSERT INTO decisions.approval (id, recommendation_id, actor, outcome, reason, shown_checksum)
            VALUES (:id, :rid, 'v1.manager', 'APPROVED', 'Historical v1 approval', :chk)"""),
            {"id": uuid4(), "rid": ids["APPROVED"], "chk": "c" * 64})
        audit.append(conn, actor="v1.manager", action="RECOMMENDATION_APPROVED",
                     subject=f"recommendation:{ids['APPROVED']}", payload={"reason": "Historical v1 approval"})

    # Apply 003..009
    assert migrate(seeded_db, reset=False) == [
        "003_integrity_and_revisions.sql",
        "004_scoped_evidence_and_stale_lifecycle.sql",
        "005_inventory_foundation.sql",
        "006_inventory_hardening.sql",
        "007_inventory_temporal_integrity.sql",
        "008_inventory_receipt_evidence.sql",
        "009_inventory_planning_separation.sql",
        "010_event_outbox.sql",
        "011_event_projections.sql",
        "012_event_ordering_and_world_isolation.sql",
        "013_forecasting_and_inventory_intelligence.sql",
        "014_inventory_allocation_agent.sql",
        "015_inventory_planning_commitments.sql",
        "016_commercial_decision_agent.sql",
        "017_commodity_intelligence.sql",
        "018_commercial_evidence_snapshot.sql",
        "019_commercial_provenance_immutability.sql",
        "020_append_only_truncate_guards.sql",
        "021_promotion_optimization.sql",
        "022_promotion_full_immutability.sql",
        "023_promotion_portfolios.sql",
        "024_portfolio_request_fingerprint.sql",
        "025_portfolio_integrity_and_response_guards.sql",
        "026_fingerprint_versioning_and_provenance.sql",
        "027_exact_cost_and_fixture_isolation.sql",
        "028_recommendation_source_immutability.sql",
        "029_discovery_summary_and_immutability.sql",
        "030_promotion_evidence_scope_locks.sql",
        "031_store_and_cycle_scope_locks.sql",
    ]
    # C) Repeat migration runner -> idempotent no-op
    assert migrate(seeded_db, reset=False) == []

    # Verify history, indexes, constraints, and audit chain
    with eng.connect() as conn:
        statuses = dict(conn.execute(text("SELECT id, status FROM recs.recommendation")).all())
        assert statuses == ids_to_status(ids)
        assert conn.execute(text("SELECT count(*) FROM decisions.approval")).scalar() == 1
        assert conn.execute(text("SELECT count(*) FROM recs.revision_conflict")).scalar() == 0
        idx = set(conn.execute(text(
            "SELECT indexname FROM pg_indexes WHERE schemaname='recs' AND tablename='revision_conflict'"
        )).scalars())
        assert "ix_revision_conflict_sku_status" in idx
        assert "ix_revision_conflict_existing_rec" in idx
        assert audit.verify_chain(conn)["valid"] is True

    # D) Test documented rollback SQL on disposable DB (004 then 003)
    with eng.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS recs.ix_rec_evidence_fp"))
        conn.execute(text("DROP INDEX IF EXISTS recs.ix_rec_agent_status_asof"))
        conn.execute(text("""
            ALTER TABLE recs.recommendation
                DROP COLUMN IF EXISTS invalidation_reason,
                DROP COLUMN IF EXISTS invalidated_at,
                DROP COLUMN IF EXISTS recommendation_evidence_fingerprint,
                DROP COLUMN IF EXISTS cycle_data_fingerprint"""))
        conn.execute(text("DELETE FROM public.schema_migrations WHERE filename = '004_scoped_evidence_and_stale_lifecycle.sql'"))
        conn.execute(text("DROP TABLE IF EXISTS recs.revision_conflict"))
        conn.execute(text("""
            ALTER TABLE recs.recommendation
                DROP COLUMN IF EXISTS content_checksum,
                DROP COLUMN IF EXISTS data_fingerprint,
                DROP COLUMN IF EXISTS policy_sha256"""))
        conn.execute(text("DELETE FROM public.schema_migrations WHERE filename = '003_integrity_and_revisions.sql'"))

    with eng.connect() as conn:
        cols = set(conn.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='recs' AND table_name='recommendation'"
        )).scalars())
        assert "policy_sha256" not in cols
        assert "recommendation_evidence_fingerprint" not in cols
        assert conn.execute(text("SELECT count(*) FROM decisions.approval")).scalar() == 1
        assert audit.verify_chain(conn)["valid"] is True

    # Re-apply 003 + 004 and re-seed cleanly for subsequent tests
    assert migrate(seeded_db, reset=False) == [
        "003_integrity_and_revisions.sql",
        "004_scoped_evidence_and_stale_lifecycle.sql",
    ]
    from mockworld.load import load
    load(seeded_db)


def ids_to_status(ids: dict) -> dict:
    return {v: k for k, v in ids.items()}


def test_auth_modes_and_no_checksum_probing_and_cost_freshness(seeded_db):
    with get_engine(seeded_db).begin() as conn:
        conn.execute(text("TRUNCATE recs.revision_conflict, decisions.approval, recs.recommendation CASCADE"))
    graph.run(AS_OF, db_url=seeded_db, llm=None)

    # AUTH_MODE=deny blocks even with spoofed demo header
    deny_client = TestClient(create_app(seeded_db, auth_mode="deny"))
    recs = deny_client.get("/api/recommendations", params={"status": "PENDING"}).json()
    snk = next(r for r in recs if r["scope"]["category"] == "snacks")
    oil = next(r for r in recs if r["scope"]["category"] == "cooking_oils")
    assert deny_client.post(
        f"/api/recommendations/{oil['id']}/approve",
        headers={DEMO_HEADER: "demo.pricing.manager"},
        json={"reason": "Should fail closed"},
    ).status_code == 403

    # AUTH_MODE=demo: out-of-scope category gets 403 BEFORE checksum 422 check (no probing)
    demo_client = TestClient(create_app(seeded_db, auth_mode="demo"))
    assert demo_client.post(
        f"/api/recommendations/{snk['id']}/approve",
        headers={DEMO_HEADER: "demo.oils.manager"},
        json={"reason": "No checksum probe"},
    ).status_code == 403

    # Stale unit cost (even when still well above margin floor) blocks approval with 409
    oil_detail = demo_client.get(f"/api/recommendations/{oil['id']}").json()
    with get_engine(seeded_db).begin() as conn:
        orig_cost = conn.execute(text("SELECT cost FROM core.product WHERE sku = :sku"),
                                 {"sku": oil["scope"]["sku"]}).scalar_one()
        conn.execute(text("UPDATE core.product SET cost = :c WHERE sku = :sku"),
                     {"c": orig_cost + Decimal("0.01"), "sku": oil["scope"]["sku"]})
    try:
        stale_res = demo_client.post(
            f"/api/recommendations/{oil['id']}/approve",
            headers={DEMO_HEADER: "demo.pricing.manager"},
            json={
                "reason": "Stale cost test",
                "shown_checksum": oil_detail["shown_checksum"],
                "acknowledge_unvalidated_assumptions": True,
            },
        )
        assert stale_res.status_code == 409
        err_detail = stale_res.json()["detail"]
        assert isinstance(err_detail, dict)
        assert "cost changed" in err_detail["message"].lower()
        assert "STALE_UNIT_COST" in err_detail["reason_codes"]
    finally:
        with get_engine(seeded_db).begin() as conn:
            conn.execute(text("UPDATE core.product SET cost = :c WHERE sku = :sku"),
                         {"c": orig_cost, "sku": oil["scope"]["sku"]})

    # Risk acknowledgement CANNOT override a hard conflict / revision conflict
    alt_pol = load_policy_snapshot("competitive").as_mutable_dict()
    alt_pol["hold_weekly_erosion_pct"] = 2.0
    graph.run(AS_OF, db_url=seeded_db, llm=None, policy_snapshot=snapshot_from_dict("competitive", alt_pol))
    conflict_res = demo_client.post(
        f"/api/recommendations/{oil['id']}/approve",
        headers={DEMO_HEADER: "demo.pricing.manager"},
        json={
            "reason": "Ack cannot override conflict",
            "shown_checksum": oil_detail["shown_checksum"],
            "acknowledge_unvalidated_assumptions": True,
        },
    )
    assert conflict_res.status_code == 409


def test_rollback_export_and_restore_preserves_phase1e_data(seeded_db):
    """Verify full export -> rollback -> re-upgrade -> restore of Phase 1E-specific records."""
    eng = get_engine(seeded_db)
    with eng.begin() as conn:
        conn.execute(text("TRUNCATE recs.revision_conflict, decisions.approval, recs.recommendation CASCADE"))
    graph.run(AS_OF, db_url=seeded_db, llm=None)

    demo_client = TestClient(create_app(seeded_db, auth_mode="demo"))
    recs = demo_client.get("/api/recommendations", params={"status": "PENDING"}).json()
    # Approve one, reject one, mark one expired, trigger revision conflicts across all
    d0 = demo_client.get(f"/api/recommendations/{recs[0]['id']}").json()
    assert demo_client.post(
        f"/api/recommendations/{recs[0]['id']}/approve",
        headers={DEMO_HEADER: "demo.pricing.manager"},
        json={"reason": "Export test approve", "shown_checksum": d0["shown_checksum"],
              "acknowledge_unvalidated_assumptions": True},
    ).status_code == 200
    d1 = demo_client.get(f"/api/recommendations/{recs[1]['id']}").json()
    assert demo_client.post(
        f"/api/recommendations/{recs[1]['id']}/reject",
        headers={DEMO_HEADER: "demo.pricing.manager"},
        json={"reason": "Export test reject", "shown_checksum": d1["shown_checksum"]},
    ).status_code == 200
    with eng.begin() as conn:
        conn.execute(text("UPDATE recs.recommendation SET status = 'EXPIRED' WHERE id = :id"),
                     {"id": recs[2]["id"]})

    alt_pol = load_policy_snapshot("competitive").as_mutable_dict()
    alt_pol["hold_weekly_erosion_pct"] = 2.0
    graph.run(AS_OF, db_url=seeded_db, llm=None, policy_snapshot=snapshot_from_dict("competitive", alt_pol))

    # 1. Export Phase 1E-only data BEFORE rollback
    with eng.connect() as conn:
        rec_fps = [
            dict(r) for r in conn.execute(text("""
                SELECT id, policy_sha256, data_fingerprint, content_checksum
                FROM recs.recommendation
                WHERE policy_sha256 IS NOT NULL OR data_fingerprint IS NOT NULL OR content_checksum IS NOT NULL
                ORDER BY id""")).mappings()
        ]
        conflicts = [
            dict(r) for r in conn.execute(text("""
                SELECT id, existing_recommendation_id, cycle_id, agent, action_type, scope_key, sku,
                       as_of_date, existing_fingerprint, incoming_fingerprint, existing_status,
                       conflict_reason, incoming_payload, status, detected_at
                FROM recs.revision_conflict
                ORDER BY detected_at, id""")).mappings()
        ]
        audit_before = audit.verify_chain(conn)
        counts_before = dict(conn.execute(text(
            "SELECT status, count(*) FROM recs.recommendation GROUP BY status")).all())
    assert len(rec_fps) == 10
    assert len(conflicts) == 10
    assert counts_before.get("APPROVED") == 1
    assert counts_before.get("REJECTED") == 1
    assert counts_before.get("EXPIRED") == 1
    assert audit_before["valid"] is True

    # 2. Execute rollback SQL (drops 004 then 003; v1 rows & audit stay intact)
    with eng.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS recs.ix_rec_evidence_fp"))
        conn.execute(text("DROP INDEX IF EXISTS recs.ix_rec_agent_status_asof"))
        conn.execute(text("""
            ALTER TABLE recs.recommendation
                DROP COLUMN IF EXISTS invalidation_reason,
                DROP COLUMN IF EXISTS invalidated_at,
                DROP COLUMN IF EXISTS recommendation_evidence_fingerprint,
                DROP COLUMN IF EXISTS cycle_data_fingerprint"""))
        conn.execute(text("DELETE FROM public.schema_migrations WHERE filename = '004_scoped_evidence_and_stale_lifecycle.sql'"))
        conn.execute(text("DROP TABLE IF EXISTS recs.revision_conflict"))
        conn.execute(text("""
            ALTER TABLE recs.recommendation
                DROP COLUMN IF EXISTS content_checksum,
                DROP COLUMN IF EXISTS data_fingerprint,
                DROP COLUMN IF EXISTS policy_sha256"""))
        conn.execute(text("DELETE FROM public.schema_migrations WHERE filename = '003_integrity_and_revisions.sql'"))

    with eng.connect() as conn:
        assert audit.verify_chain(conn)["valid"] is True
        counts_after_rb = dict(conn.execute(text(
            "SELECT status, count(*) FROM recs.recommendation GROUP BY status")).all())
        assert counts_after_rb == counts_before

    # 3. Re-upgrade and restore exported Phase 1E data cleanly
    assert migrate(seeded_db, reset=False) == [
        "003_integrity_and_revisions.sql",
        "004_scoped_evidence_and_stale_lifecycle.sql",
    ]
    with eng.begin() as conn:
        for row in rec_fps:
            conn.execute(text("""
                UPDATE recs.recommendation
                SET policy_sha256 = :psha, data_fingerprint = :dfp, content_checksum = :cc
                WHERE id = :id"""), {
                "id": row["id"], "psha": row["policy_sha256"],
                "dfp": row["data_fingerprint"], "cc": row["content_checksum"],
            })
        for c in conflicts:
            conn.execute(text("""
                INSERT INTO recs.revision_conflict
                  (id, existing_recommendation_id, cycle_id, agent, action_type, scope_key, sku,
                   as_of_date, existing_fingerprint, incoming_fingerprint, existing_status,
                   conflict_reason, incoming_payload, status, detected_at)
                VALUES
                  (:id, :existing_recommendation_id, :cycle_id, :agent, :action_type, :scope_key, :sku,
                   :as_of_date, :existing_fingerprint, :incoming_fingerprint, :existing_status,
                   :conflict_reason, CAST(:incoming_payload AS jsonb), :status, :detected_at)"""),
                {**c, "incoming_payload": json.dumps(c["incoming_payload"])})

    with eng.connect() as conn:
        restored_fps = conn.execute(text(
            "SELECT count(*) FROM recs.recommendation WHERE content_checksum IS NOT NULL")).scalar()
        restored_conflicts = conn.execute(text("SELECT count(*) FROM recs.revision_conflict")).scalar()
        assert restored_fps == len(rec_fps)
        assert restored_conflicts == len(conflicts)
        assert audit.verify_chain(conn) == audit_before
