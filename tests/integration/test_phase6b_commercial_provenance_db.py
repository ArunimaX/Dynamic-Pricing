"""Phase 6B PostgreSQL integration tests (runs exclusively on `uc4_test`).

Covers:
- Scenario 5 (DB event path): `commodity.recommendation.created.v1` propagates
  `commodity.recommendation.recommendation_id` into `secondary_source_record`
  WITHOUT substituting it into `commodity_ref_id`.
- Scenario 12: Migration 019 immutability allows legitimate PENDING->APPROVED/SUPERSEDED
  transitions and blocks DELETE, terminal status rewrites, and mutations to
  `evidence_snapshot`, `evidence_fingerprint`, `content_checksum`, `*_ref_id`,
  and `selected_action`.
- Scenario 14: Upstream records changing after a Commercial decision do NOT alter
  the frozen v2 `evidence_snapshot` or API `agent_contributions`.
"""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import json
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from agents.commercial.consumer import handle_commercial_event
from agents.commercial.data import evidence_to_commercial_kwargs, load_commercial_evidence
from agents.commercial.graph import AGENT_VERSION, POLICY_VERSION, run_commercial_agent
from api.main import create_app
from contracts.events import CommodityRecommendationCreatedPayload, EventEnvelope
from infra import commercial_decision_store
from infra.db import get_engine


def _seed_upstream_bundle(conn, *, wv: str, sc: str, sku: str, as_of: date):
    comp_id = uuid4()
    inv_run = uuid4()
    inv_id = uuid4()
    est_id = uuid4()
    comm_run = uuid4()
    comm_rec_id = uuid4()
    comm_inst = f"CMD-{uuid4().hex[:6]}"
    now = datetime(2026, 11, 28, 9, 0, tzinfo=UTC)

    conn.execute(text("""
        INSERT INTO recs.recommendation (
            id, cycle_id, agent, action_type, scope_key, scope, proposal, evidence,
            constraints_checked, confidence, narrative, narrative_source, model_versions,
            data_snapshot_id, as_of_date, schema_version, status, expires_at,
            content_checksum, recommendation_evidence_fingerprint
        ) VALUES (
            :id, :cid, 'competitive', 'COMPETITIVE_RESPONSE', :sk,
            CAST(:scope AS jsonb), CAST(:prop AS jsonb), CAST(:ev AS jsonb),
            '[]'::jsonb, 0.900, 'Original competitive rationale.', 'template', '["v1"]'::jsonb,
            :ds, :od, '1.0', 'PENDING', :exp, :chk, :efp
        )
    """), {
        "id": comp_id, "cid": uuid4(), "sk": f"sku={sku}|competitor=DISC-P6B",
        "scope": json.dumps({"sku": sku, "competitor": "DISC-P6B", "name": "Test SKU"}),
        "prop": json.dumps({
            "current_price": "10.00", "competitor_price": "9.00", "new_price": "9.00",
            "gap_pct": "10.0", "persistent_days": 4, "recommended_option": "MATCH",
        }),
        "ev": json.dumps([{"kind": "competitor_price", "source": "facts.competitor_price", "value": "9.00"}]),
        "ds": f"{wv}@2026-11-28", "od": as_of, "exp": now + timedelta(days=7),
        "chk": "1" * 64, "efp": "2" * 64,
    })

    conn.execute(text("""
        INSERT INTO inventory.agent_run (
            run_id, agent_version, world_version, scenario_id, origin_date, status, policy_version
        ) VALUES (:rid, 'inv-agent@1.0.0', :wv, :sc, :od, 'COMPLETED', 'inv@1.0')
    """), {"rid": inv_run, "wv": wv, "sc": sc, "od": as_of})
    conn.execute(text("""
        INSERT INTO inventory.recommendation (
            recommendation_id, run_id, agent_id, agent_version, world_version, scenario_id,
            sku, source_location_id, destination_location_id, origin_date,
            action_type, proposed_qty, residual_shortage_qty, case_pack_qty,
            stock_feasible, risk_classification, financial_status, status,
            explanation, policy_version, calculation_version,
            evidence_fingerprint, content_checksum, idempotency_key, expires_at
        ) VALUES (
            :id, :rid, 'inventory_allocation_agent', 'inv-agent@1.0.0', :wv, :sc,
            :sku, NULL, 'S01', :od, 'HOLD', 0, 0, 1,
            true, 'LOW', 'FINANCIALLY_BENEFICIAL', 'PENDING',
            'Original inventory explanation.', 'inv@1.0', 'inv-eng@1.0',
            :efp, :chk, :ik, :exp
        )
    """), {
        "id": inv_id, "rid": inv_run, "wv": wv, "sc": sc, "sku": sku, "od": as_of,
        "efp": "3" * 64, "chk": "4" * 64, "ik": f"inv-{inv_id}", "exp": now + timedelta(days=7),
    })

    conn.execute(text("""
        INSERT INTO commodity.instrument (
            commodity_id, name, category, canonical_unit, quote_currency, source_id, valid_from
        ) VALUES (:cid, 'Test Cocoa', 'snacks', 'KG', 'GBP', 'SYNTH', '2026-01-01')
    """), {"cid": comm_inst})
    conn.execute(text("""
        INSERT INTO commodity.cost_estimate (
            estimate_id, sku, commodity_id, world_version, scenario_id, as_of_date,
            previous_unit_cost, projected_unit_cost, raw_material_saving_per_unit,
            effective_saving_per_unit, cost_change_pct, earliest_applicable_date,
            supplier_pass_through, cost_status, reason_codes, evidence_fingerprint
        ) VALUES (
            :eid, :sku, :cid, :wv, :sc, :od,
            0.7000, 0.7200, -0.0400, -0.0200, 2.8571, :od, 0.5000,
            'ESTIMATE', ARRAY['COST_INCREASE_ESTIMATE'], :efp
        )
    """), {"eid": est_id, "sku": sku, "cid": comm_inst, "wv": wv, "sc": sc, "od": as_of, "efp": "5" * 64})
    conn.execute(text("""
        INSERT INTO commodity.agent_run (
            run_id, agent_version, world_version, scenario_id, business_date, status, policy_version
        ) VALUES (:rid, 'comm-intel@1.0.0', :wv, :sc, :od, 'COMPLETED', 'comm-intel@1.0')
    """), {"rid": comm_run, "wv": wv, "sc": sc, "od": as_of})
    conn.execute(text("""
        INSERT INTO commodity.recommendation (
            recommendation_id, agent_run_id, agent_id, agent_version, commodity_id, sku,
            world_version, scenario_id, business_date, knowledge_cutoff, source_quote_ids,
            exposure_version, contract_version, policy_version, calculation_version,
            uncertainty, recommended_action, risk_classification, status,
            explanation, evidence_quality, evidence_fingerprint, content_checksum,
            idempotency_key, expires_at
        ) VALUES (
            :id, :rid, 'commodity_intelligence_agent', 'comm-intel@1.0.0', :cid, :sku,
            :wv, :sc, :od, :kc, ARRAY[]::uuid[],
            'exp@1', 'con@1', 'pol@1', 'calc@1',
            'MEDIUM', 'COST_INCREASE_RISK', 'MODERATE', 'PENDING',
            'Original commodity rationale.', 'MEDIUM', :efp, :chk, :ik, :exp
        )
    """), {
        "id": comm_rec_id, "rid": comm_run, "cid": comm_inst, "sku": sku,
        "wv": wv, "sc": sc, "od": as_of, "kc": now,
        "efp": "6" * 64, "chk": "7" * 64, "ik": f"commrec-{comm_rec_id}", "exp": now + timedelta(days=7),
    })
    return {
        "comp_id": comp_id,
        "inv_id": inv_id,
        "est_id": est_id,
        "comm_rec_id": comm_rec_id,
        "comm_inst": comm_inst,
    }


def test_db_05_12_14_immutability_consumer_link_and_historical_freeze(seeded_db):
    eng = get_engine(seeded_db)
    wv = "w1-44d77103e6"
    sc = f"p6b-{uuid4().hex[:6]}"
    sku = "SNK-004"
    as_of = date(2026, 11, 28)
    now = datetime(2026, 11, 28, 9, 0, tzinfo=UTC)

    with eng.begin() as conn:
        ids = _seed_upstream_bundle(conn, wv=wv, sc=sc, sku=sku, as_of=as_of)
        env = EventEnvelope(
            event_id=uuid4(),
            event_type="commodity.recommendation.created.v1",
            producer="commodity_intelligence_agent",
            aggregate_type="commodity_recommendation",
            aggregate_id=str(ids["comm_rec_id"]),
            aggregate_version=1,
            occurred_at=now,
            available_at=now,
            correlation_id=uuid4(),
            idempotency_key=f"p6b-evt-{uuid4().hex[:8]}",
            world_version=wv,
            scenario_id=sc,
            scope_key=f"{sku}:NATIONAL",
            evidence_fingerprint="6" * 64,
            payload=CommodityRecommendationCreatedPayload(
                recommendation_id=ids["comm_rec_id"],
                agent_run_id=uuid4(),
                commodity_id=ids["comm_inst"],
                sku=sku,
                recommended_action="COST_INCREASE_RISK",
                escalation_required=False,
                evidence_fingerprint="6" * 64,
                content_checksum="7" * 64,
            ),
        )
        out = handle_commercial_event(conn, env)
        assert out.startswith("COMM_REC:"), out
        rec_id = out.split(":", 1)[1]

        # Scenario 5: distinct commodity.recommendation linked without replacing commodity_ref_id
        row = conn.execute(text(
            "SELECT * FROM commercial.recommendation WHERE recommendation_id = :id"
        ), {"id": rec_id}).mappings().one()
        assert row["commodity_ref_id"] == ids["est_id"]
        assert row["commodity_ref_id"] != ids["comm_rec_id"]
        snap = row["evidence_snapshot"]
        assert snap["snapshot_schema_version"] == "2.0"
        by_a = {c["agent"]: c for c in snap["agent_contributions"]}
        assert by_a["competitive"]["source_record_id"] == str(ids["comp_id"])
        assert by_a["competitive"]["rationale"] == "Original competitive rationale."
        assert by_a["inventory"]["source_record_id"] == str(ids["inv_id"])
        assert by_a["inventory"]["rationale"] == "Original inventory explanation."
        assert by_a["commodity"]["source_record_id"] == str(ids["est_id"])
        assert by_a["commodity"]["secondary_source_record"]["source_record_id"] == str(ids["comm_rec_id"])
        assert by_a["commodity"]["secondary_source_record"]["rationale"] == "Original commodity rationale."
        assert by_a["commodity"]["secondary_source_record"]["consumption_status"] == "NOT_CONSUMED"

        # Scenario 14: mutate upstream rows AFTER Commercial decision creation
        conn.execute(text(
            "UPDATE recs.recommendation SET status = 'EXPIRED', narrative = 'MUTATED LATER' WHERE id = :id"
        ), {"id": ids["comp_id"]})
        conn.execute(text(
            "UPDATE commodity.recommendation SET status = 'SUPERSEDED', explanation = 'MUTATED LATER' WHERE recommendation_id = :id"
        ), {"id": ids["comm_rec_id"]})

    # Verify API still returns the frozen creation-time evidence verbatim
    client = TestClient(create_app(seeded_db, auth_mode="demo"))
    r = client.get(
        f"/api/commercial/recommendations/{rec_id}",
        headers={"X-UC4-Demo-Principal": "demo.pricing.manager"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["provenance_schema_version"] == "2.0"
    by_a_api = {c["agent"]: c for c in body["agent_contributions"]}
    assert by_a_api["competitive"]["source_status"] == "PENDING"
    assert by_a_api["competitive"]["rationale"] == "Original competitive rationale."
    assert by_a_api["commodity"]["secondary_source_record"]["source_status"] == "PENDING"
    assert by_a_api["commodity"]["secondary_source_record"]["rationale"] == "Original commodity rationale."

    # Scenario 12: Migration 019 immutability checks
    with pytest.raises(Exception, match="immutable provenance/content fields cannot be modified"):
        with eng.begin() as conn:
            conn.execute(text(
                "UPDATE commercial.recommendation SET evidence_snapshot = '{}'::jsonb WHERE recommendation_id = :id"
            ), {"id": rec_id})

    with pytest.raises(Exception, match="immutable provenance/content fields cannot be modified"):
        with eng.begin() as conn:
            conn.execute(text(
                "UPDATE commercial.recommendation SET commodity_ref_id = :new_id WHERE recommendation_id = :id"
            ), {"new_id": uuid4(), "id": rec_id})

    with pytest.raises(Exception, match="immutable provenance/content fields cannot be modified"):
        with eng.begin() as conn:
            conn.execute(text(
                "UPDATE commercial.recommendation SET evidence_fingerprint = :fp WHERE recommendation_id = :id"
            ), {"fp": "f" * 64, "id": rec_id})

    with pytest.raises(Exception, match="immutable provenance/content fields cannot be modified"):
        with eng.begin() as conn:
            conn.execute(text(
                "UPDATE commercial.recommendation SET content_checksum = :chk WHERE recommendation_id = :id"
            ), {"chk": "e" * 64, "id": rec_id})

    with pytest.raises(Exception, match="immutable provenance/content fields cannot be modified"):
        with eng.begin() as conn:
            conn.execute(text(
                "UPDATE commercial.recommendation SET selected_action = 'BEAT_COMPETITOR' WHERE recommendation_id = :id"
            ), {"id": rec_id})

    with pytest.raises(Exception, match="DELETE not allowed"):
        with eng.begin() as conn:
            conn.execute(text(
                "DELETE FROM commercial.recommendation WHERE recommendation_id = :id"
            ), {"id": rec_id})

    # Real store function: supersede_pending_recommendations (PENDING -> SUPERSEDED)
    st_sup = run_commercial_agent(
        sku=sku,
        category="snacks",
        world_version=wv,
        scenario_id=sc,
        origin_date=as_of + timedelta(days=1),
        current_price=Decimal("10.00"),
        match_price=Decimal("10.00"),
        unit_cost=Decimal("6.00"),
        hold_demand=100,
        match_demand=100,
        available_inventory=100,
    )
    sup_rec = st_sup["recommendation"]
    with eng.begin() as conn:
        commercial_decision_store.persist_agent_run(
            conn,
            run_id=st_sup["run_id"],
            agent_version=AGENT_VERSION,
            world_version=sup_rec.world_version,
            scenario_id=sup_rec.scenario_id,
            origin_date=sup_rec.origin_date,
            status=st_sup["status"],
            recommendation_count=1,
            policy_version=POLICY_VERSION,
        )
        commercial_decision_store.persist_recommendation(
            conn, sup_rec, idempotency_key=f"p6b-sup-{sup_rec.recommendation_id}", publish_outbox=False,
        )
        sup_count = commercial_decision_store.supersede_pending_recommendations(
            conn,
            world_version=wv,
            scenario_id=sc,
            sku=sku,
            location_scope="NATIONAL",
            exclude_recommendation_id=sup_rec.recommendation_id,
        )
        assert sup_count >= 1
        old_status = conn.execute(
            text("SELECT status FROM commercial.recommendation WHERE recommendation_id = :id"),
            {"id": rec_id},
        ).scalar_one()
        assert old_status == "SUPERSEDED"

    # Terminal SUPERSEDED -> PENDING rewrite blocked
    with pytest.raises(Exception, match="terminal status SUPERSEDED cannot transition to PENDING"):
        with eng.begin() as conn:
            conn.execute(text(
                "UPDATE commercial.recommendation SET status = 'PENDING' WHERE recommendation_id = :id"
            ), {"id": rec_id})

    # Real store function: escalated sup_rec blocks pricing_manager rejection (SEC-006)
    # and transitions PENDING -> REJECTED only under category_director authority.
    assert sup_rec.escalation_required is True
    with pytest.raises(commercial_decision_store.CommercialAuthorityError):
        commercial_decision_store.decide_recommendation(
            eng,
            recommendation_id=sup_rec.recommendation_id,
            outcome="REJECTED",
            actor_id="demo.pricing.manager",
            actor_role="pricing_manager",
            reason="Manager cannot reject escalated recommendation",
            shown_checksum=sup_rec.content_checksum,
        )

    rej_res = commercial_decision_store.decide_recommendation(
        eng,
        recommendation_id=sup_rec.recommendation_id,
        outcome="REJECTED",
        actor_id="demo.category.director",
        actor_role="category_director",
        reason="Rejected in Phase 6B.1 trigger verification",
        shown_checksum=sup_rec.content_checksum,
    )
    assert rej_res["outcome"] == "REJECTED"
    with pytest.raises(Exception, match="terminal status REJECTED cannot transition to PENDING"):
        with eng.begin() as conn:
            conn.execute(text(
                "UPDATE commercial.recommendation SET status = 'PENDING' WHERE recommendation_id = :id"
            ), {"id": sup_rec.recommendation_id})

    # Approval transition (PENDING -> APPROVED) & terminal lock
    st_app = run_commercial_agent(
        sku=sku,
        category="snacks",
        world_version=wv,
        scenario_id=sc,
        origin_date=as_of + timedelta(days=2),
        current_price=Decimal("10.00"),
        match_price=Decimal("10.00"),
        unit_cost=Decimal("6.00"),
        hold_demand=100,
        match_demand=100,
        available_inventory=100,
    )
    app_rec = st_app["recommendation"]
    with eng.begin() as conn:
        commercial_decision_store.persist_agent_run(
            conn,
            run_id=st_app["run_id"],
            agent_version=AGENT_VERSION,
            world_version=app_rec.world_version,
            scenario_id=app_rec.scenario_id,
            origin_date=app_rec.origin_date,
            status=st_app["status"],
            recommendation_count=1,
            policy_version=POLICY_VERSION,
        )
        commercial_decision_store.persist_recommendation(
            conn, app_rec, idempotency_key=f"p6b-app-{app_rec.recommendation_id}", publish_outbox=False,
        )
        conn.execute(text(
            "UPDATE commercial.recommendation SET status = 'APPROVED' WHERE recommendation_id = :id"
        ), {"id": app_rec.recommendation_id})

    with pytest.raises(Exception, match="terminal status APPROVED cannot transition to PENDING"):
        with eng.begin() as conn:
            conn.execute(text(
                "UPDATE commercial.recommendation SET status = 'PENDING' WHERE recommendation_id = :id"
            ), {"id": app_rec.recommendation_id})
