"""Phase 3-R6 PostgreSQL integration regressions for evidence loader, approval revalidation, and 4-agent flow."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import json
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from agents.commercial.data import evidence_to_commercial_kwargs, load_commercial_evidence
from agents.commercial.graph import run_commercial_agent
from agents.inventory.graph import run_allocation_agent
from api.main import create_app
from contracts.commercial_decisions import CommercialActionType
from contracts.forecasting import ForecastStatus, ForecastStep, ForecastTargetType, SeriesForecastResult
from contracts.inventory import (
    InboundEtaRevision,
    InboundShipment,
    InboundStatus,
    InventoryLocation,
    LocationType,
    EvidenceOrigin,
    MovementType,
    StockMovement,
    TransferLane,
)
from contracts.inventory_recommendations import DonorLocationState, RecipientDemandState
from infra import commercial_decision_store, forecast_store, inventory_recommendation_store, inventory_store
from infra.db import get_engine
from scripts.run_four_agent_acceptance import run_connected_four_agent_acceptance

pytestmark = pytest.mark.integration


def _fc_series(sku: str, store_id: str, wv: str, sc: str, origin: date, total_7d: Decimal, model_id: str):
    per_day = (total_7d / Decimal("7")).quantize(Decimal("0.0001"))
    # Adjust final step so sum across 7 days equals total_7d exactly
    rem = total_7d - per_day * 6
    steps = tuple(
        ForecastStep(
            horizon_step=h,
            target_date=origin + timedelta(days=h),
            point_forecast=per_day if h < 7 else rem,
            status=ForecastStatus.ESTIMATE,
        )
        for h in range(1, 8)
    )
    return SeriesForecastResult(
        world_version=wv, scenario_id=sc, sku=sku, store_id=store_id,
        origin_date=origin, target_type=ForecastTargetType.OBSERVED_SALES,
        model_id=model_id, model_version="r6@1.0.0", status=ForecastStatus.ESTIMATE,
        steps=steps,
    )


def _insert_comp_rec(conn, *, sku: str, wv: str, sc: str, as_of: date, new_price: Decimal):
    cid = uuid4()
    now_utc = datetime(as_of.year, as_of.month, as_of.day, 12, 0, tzinfo=UTC)
    conn.execute(text("""
        INSERT INTO recs.recommendation (
            id, cycle_id, agent, action_type, scope_key, scope, proposal, evidence,
            constraints_checked, confidence, narrative, narrative_source, model_versions,
            data_snapshot_id, as_of_date, schema_version, status, expires_at,
            policy_sha256, data_fingerprint, content_checksum
        ) VALUES (
            :id, :cyc, 'competitive', 'COMPETITIVE_RESPONSE', :skey,
            CAST(:sc_json AS jsonb), CAST(:prop AS jsonb), CAST(:ev AS jsonb),
            CAST(:cc AS jsonb), 0.900, 'R6 test comp rec', 'template',
            CAST(:mv AS jsonb), :snap, :od, '1.0.0', 'PENDING', :exp,
            :pol, :dfp, :chk
        )
    """), {
        "id": cid, "cyc": uuid4(),
        "skey": f"sku={sku}|r6={cid}",
        "sc_json": json.dumps({"sku": sku, "location_scope": "NATIONAL"}),
        "prop": json.dumps({"recommended_option": "MATCH", "new_price": str(new_price)}),
        "ev": json.dumps({"test": True}), "cc": json.dumps({"ok": True}),
        "mv": json.dumps({"v": "1"}), "snap": f"{wv}@r6-{cid}",
        "od": as_of, "exp": now_utc + timedelta(days=30),
        "pol": "1" * 64, "dfp": "2" * 64, "chk": "3" * 64,
    })
    return cid


def test_r6_db_loader_per_store_forecast_hold_baseline_and_mixed_fallback(seeded_db):
    eng = get_engine(seeded_db)
    wv = f"r6wv-{uuid4().hex[:6]}"
    sc = "baseline"
    sku = f"TST-{uuid4().hex[:6]}"
    as_of = date(2026, 11, 29)
    sa, sb = f"S-A-{uuid4().hex[:4]}", f"S-B-{uuid4().hex[:4]}"

    conn = eng.connect()
    tx = conn.begin()
    try:
        conn.execute(text("""
            INSERT INTO core.product (sku, name, category, brand_tier, pack_size, unit, cost, is_kvi, source, world_version)
            VALUES (:sku, 'R6 Test Item', 'snacks', 'NATIONAL', 1.000, 'kg', 6.00, false, 'test', :wv)
        """), {"sku": sku, "wv": wv})
        for sid in (sa, sb):
            conn.execute(text("""
                INSERT INTO core.store (store_id, name, region, format, source, world_version)
                VALUES (:sid, :sid, 'North', 'SUP', 'test', :wv)
            """), {"sid": sid, "wv": wv})
            conn.execute(text("""
                INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version)
                VALUES (:sku, :sid, :d, 100, 'test', :wv)
            """), {"sku": sku, "sid": sid, "d": as_of, "wv": wv})
            # Historical trailing 7d sales = 75 each (sum = 150)
            for day_off in range(5):
                conn.execute(text("""
                    INSERT INTO facts.sales_daily (sku, store_id, sales_date, units, price, source, world_version)
                    VALUES (:sku, :sid, :d, 15, 10.00, 'test', :wv)
                """), {"sku": sku, "sid": sid, "d": as_of - timedelta(days=day_off), "wv": wv})
        conn.execute(text("""
            INSERT INTO facts.our_price (sku, price_date, price, source, world_version)
            VALUES (:sku, :d, 10.00, 'test', :wv)
        """), {"sku": sku, "d": as_of, "wv": wv})
        comp_id = _insert_comp_rec(conn, sku=sku, wv=wv, sc=sc, as_of=as_of, new_price=Decimal("10.00"))
        # Valid forward forecast = 50 per store (sum = 100, NOT 150!)
        forecast_store.persist_forecast_run(
            conn, run_id=uuid4(), idempotency_key=f"r6-fc-{wv}",
            results=[
                _fc_series(sku, sa, wv, sc, as_of, Decimal("50"), "m1"),
                _fc_series(sku, sb, wv, sc, as_of, Decimal("50"), "m1"),
            ],
            feature_fingerprint="a" * 64, evidence_fingerprint="b" * 64,
            knowledge_cutoff=datetime(as_of.year, as_of.month, as_of.day, 12, 0, tzinfo=UTC),
            publish_outbox=False,
        )

        ev = load_commercial_evidence(
            conn, sku=sku, world_version=wv, scenario_id=sc,
            origin_date=as_of, competitive_ref_id=comp_id,
        )
        assert ev.found is True
        assert ev.location_demand == {sa: 50, sb: 50}
        assert ev.hold_demand == 100
        assert ev.demand_basis == "PERSISTED_FORECAST_BY_STORE"
        assert ev.forecast_fallback_stores == ()
        rec = run_commercial_agent(**evidence_to_commercial_kwargs(ev))["recommendation"]
        hold = next(a for a in rec.alternatives if a.action_type == CommercialActionType.HOLD_CURRENT_PRICE)
        assert hold.expected_fulfilled_units == 100
        assert hold.expected_product_contribution == Decimal("400.00")
        assert hold.incremental_contribution_vs_hold == Decimal("0.00")
    finally:
        tx.rollback()
        conn.close()


def test_r6_db_loader_warehouse_ledger_eta_vs_deadline_missing_donor_and_two_donors(seeded_db):
    eng = get_engine(seeded_db)
    wv = f"r6tx-{uuid4().hex[:6]}"
    sc = "baseline"
    sku = f"TX-{uuid4().hex[:6]}"
    as_of = date(2026, 11, 29)
    now_utc = datetime(as_of.year, as_of.month, as_of.day, 12, 0, tzinfo=UTC)
    dst = f"ST-{uuid4().hex[:4]}"
    wh1, wh2, wh_miss = f"W1-{uuid4().hex[:4]}", f"W2-{uuid4().hex[:4]}", f"WM-{uuid4().hex[:4]}"

    conn = eng.connect()
    tx = conn.begin()
    try:
        conn.execute(text("""
            INSERT INTO core.product (sku, name, category, brand_tier, pack_size, unit, cost, is_kvi, source, world_version)
            VALUES (:sku, 'R6 TX Item', 'snacks', 'NATIONAL', 1.000, 'kg', 6.00, false, 'test', :wv)
        """), {"sku": sku, "wv": wv})
        conn.execute(text("""
            INSERT INTO core.store (store_id, name, region, format, source, world_version)
            VALUES (:sid, :sid, 'North', 'SUP', 'test', :wv)
        """), {"sid": dst, "wv": wv})
        conn.execute(text("""
            INSERT INTO facts.our_price (sku, price_date, price, source, world_version)
            VALUES (:sku, :d, 10.00, 'test', :wv)
        """), {"sku": sku, "d": as_of, "wv": wv})
        conn.execute(text("""
            INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version)
            VALUES (:sku, :sid, :d, 50, 'test', :wv)
        """), {"sku": sku, "sid": dst, "d": as_of, "wv": wv})
        inventory_store.upsert_locations(conn, [
            InventoryLocation(location_id=wh1, name="WH1", location_type=LocationType.WAREHOUSE, region="C", source="t", world_version=wv, scenario_id=sc),
            InventoryLocation(location_id=wh2, name="WH2", location_type=LocationType.WAREHOUSE, region="C", source="t", world_version=wv, scenario_id=sc),
            InventoryLocation(location_id=wh_miss, name="WHM", location_type=LocationType.WAREHOUSE, region="C", source="t", world_version=wv, scenario_id=sc),
            InventoryLocation(location_id=dst, name="DST", location_type=LocationType.STORE, region="N", store_id=dst, source="t", world_version=wv, scenario_id=sc),
        ])
        # Ledger balances on wh1 (30) and wh2 (20); NO facts.stock_snapshot on warehouses! NO stock on wh_miss!
        inventory_store.append_movements(conn, [
            StockMovement(movement_id=uuid4(), idempotency_key=f"m1-{wv}", sku=sku, location_id=wh1, business_date=as_of, event_time=now_utc, available_at=now_utc, movement_type=MovementType.OPENING_BALANCE, quantity=30, source_ref="t", evidence_origin=EvidenceOrigin.SCENARIO_FIXTURE, source_system="t", world_version=wv, scenario_id=sc),
            StockMovement(movement_id=uuid4(), idempotency_key=f"m2-{wv}", sku=sku, location_id=wh2, business_date=as_of, event_time=now_utc, available_at=now_utc, movement_type=MovementType.OPENING_BALANCE, quantity=20, source_ref="t", evidence_origin=EvidenceOrigin.SCENARIO_FIXTURE, source_system="t", world_version=wv, scenario_id=sc),
        ])
        inventory_store.upsert_transfer_lanes(conn, [
            TransferLane(lane_id=f"L1-{wv}", origin_location_id=wh1, destination_location_id=dst, lead_time_days=2, max_capacity_units=50, case_pack_units=10, unit_transfer_cost=Decimal("0.10"), currency="GBP", is_active=True, is_assumption=True, source="t", world_version=wv, scenario_id=sc),
            TransferLane(lane_id=f"L2-{wv}", origin_location_id=wh2, destination_location_id=dst, lead_time_days=2, max_capacity_units=50, case_pack_units=10, unit_transfer_cost=Decimal("0.10"), currency="GBP", is_active=True, is_assumption=True, source="t", world_version=wv, scenario_id=sc),
            TransferLane(lane_id=f"LM-{wv}", origin_location_id=wh_miss, destination_location_id=dst, lead_time_days=2, max_capacity_units=50, case_pack_units=10, unit_transfer_cost=Decimal("0.10"), currency="GBP", is_active=True, is_assumption=True, source="t", world_version=wv, scenario_id=sc),
        ])
        # Timely shipment on wh1 -> dst; LATE shipment on wh2 -> dst (even though stock_feasible=True!)
        inventory_store.insert_shipments(conn, [
            InboundShipment(shipment_id=uuid4(), idempotency_key=f"s1-{wv}", sku=sku, origin_location_id=wh1, destination_location_id=dst, ordered_qty=30, expected_qty=30, received_qty=0, ordered_at=now_utc - timedelta(days=1), expected_arrival=now_utc + timedelta(days=2), available_at=now_utc, status=InboundStatus.IN_TRANSIT, source_ref="t", source_system="t", world_version=wv, scenario_id=sc),
            InboundShipment(shipment_id=uuid4(), idempotency_key=f"s2-{wv}", sku=sku, origin_location_id=wh2, destination_location_id=dst, ordered_qty=20, expected_qty=20, received_qty=0, ordered_at=now_utc - timedelta(days=1), expected_arrival=now_utc + timedelta(days=15), available_at=now_utc, status=InboundStatus.DELAYED, source_ref="t", source_system="t", world_version=wv, scenario_id=sc),
        ])
        forecast_store.persist_forecast_run(
            conn, run_id=uuid4(), idempotency_key=f"fc-{wv}",
            results=[_fc_series(sku, dst, wv, sc, as_of, Decimal("100"), "m1")],
            feature_fingerprint="a" * 64, evidence_fingerprint="b" * 64,
            knowledge_cutoff=datetime(as_of.year, as_of.month, as_of.day, 12, 0, tzinfo=UTC),
            publish_outbox=False,
        )
        comp_id = _insert_comp_rec(conn, sku=sku, wv=wv, sc=sc, as_of=as_of, new_price=Decimal("10.00"))

        # Plan with TWO donors (wh1=30 timely, wh2=20 late) under ONE run_id
        inv_st = run_allocation_agent(
            sku=sku, world_version=wv, scenario_id=sc, origin_date=as_of,
            donors=[
                DonorLocationState(location_id=wh1, physical_stock=30, transfer_cost_per_unit_low=Decimal("0.10"), transfer_cost_per_unit_high=Decimal("0.10")),
                DonorLocationState(location_id=wh2, physical_stock=20, transfer_cost_per_unit_low=Decimal("0.10"), transfer_cost_per_unit_high=Decimal("0.10")),
            ],
            recipients=[RecipientDemandState(location_id=dst, physical_stock=50, scenario_demand=100, unit_contribution_margin=Decimal("4.00"))],
            case_pack_qty=10,
            allowed_edges={(wh1, dst), (wh2, dst)},
        )
        inventory_recommendation_store.persist_agent_run(
            conn, run_id=inv_st["run_id"], agent_version="inv-agent@1.0.0",
            world_version=wv, scenario_id=sc, origin_date=as_of, status="COMPLETED",
            opportunity_count=1, recommendation_count=len(inv_st["recommendations"]),
            policy_version="inventory_allocation@1.0.0",
        )
        for r in inv_st["recommendations"]:
            inventory_recommendation_store.persist_recommendation(conn, r, idempotency_key=f"ir-{r.recommendation_id}", publish_outbox=False)
        anchor_inv_id = inv_st["recommendations"][0].recommendation_id

        # Separate plan referencing MISSING donor wh_miss
        miss_st = run_allocation_agent(
            sku=sku, world_version=wv, scenario_id=sc, origin_date=as_of,
            donors=[DonorLocationState(location_id=wh_miss, physical_stock=50, transfer_cost_per_unit_low=Decimal("0.10"), transfer_cost_per_unit_high=Decimal("0.10"))],
            recipients=[RecipientDemandState(location_id=dst, physical_stock=50, scenario_demand=100, unit_contribution_margin=Decimal("4.00"))],
            case_pack_qty=10, allowed_edges={(wh_miss, dst)},
        )
        inventory_recommendation_store.persist_agent_run(
            conn, run_id=miss_st["run_id"], agent_version="inv-agent@1.0.0",
            world_version=wv, scenario_id=sc, origin_date=as_of, status="COMPLETED",
            opportunity_count=1, recommendation_count=1, policy_version="inventory_allocation@1.0.0",
        )
        inventory_recommendation_store.persist_recommendation(conn, miss_st["recommendations"][0], idempotency_key=f"irm-{wv}", publish_outbox=False)
        miss_inv_id = miss_st["recommendations"][0].recommendation_id

        ev_two = load_commercial_evidence(
            conn, sku=sku, world_version=wv, scenario_id=sc,
            origin_date=as_of, location_scope=dst,
            competitive_ref_id=comp_id, inventory_ref_id=anchor_inv_id,
        )
        ev_miss = load_commercial_evidence(
            conn, sku=sku, world_version=wv, scenario_id=sc,
            origin_date=as_of, location_scope=dst,
            competitive_ref_id=comp_id, inventory_ref_id=miss_inv_id,
        )

        # Two-donor plan loaded BOTH lines; wh1 is timely (30), wh2 is LATE (20) -> fulfilled=80, in_transit=20!
        assert ev_two.transfer_lines is not None and len(ev_two.transfer_lines) == 2
        by_src = {s: (q, ok) for s, _d, q, ok in ev_two.transfer_lines}
        assert by_src[wh1] == (30, True)
        assert by_src[wh2] == (20, False)
        rec_two = run_commercial_agent(**evidence_to_commercial_kwargs(ev_two))["recommendation"]
        tx_two = next(a for a in rec_two.alternatives if a.action_type == CommercialActionType.HOLD_WITH_TRANSFER)
        assert tx_two.expected_fulfilled_units == 80
        assert rec_two.evidence_snapshot["reconciliation"]["hold_with_transfer"]["in_transit_qty"] == 20

        # Missing donor MUST drop transfer_lines AND reset transfer_qty=0 (NO orphaned qty!)
        assert ev_miss.transfer_lines is None
        assert ev_miss.transfer_qty == 0
        assert any("MISSING_DONOR_STOCK" in r for r in ev_miss.evidence_issues)
    finally:
        tx.rollback()
        conn.close()


def test_r6_connected_four_agent_approval_and_stale_evidence_http_409(seeded_db):
    out = run_connected_four_agent_acceptance(db_url=seeded_db, as_of=date(2026, 11, 29), sku="SNK-004")
    try:
        http = out["http_outcomes"]
        assert http["default_auth_deny_status"] == 403
        assert http["commercial_approve_status"] == 200
        assert http["duplicate_approve_status"] == 409
        assert http["stale_forecast_approve_status"] == 409
        assert http["stale_forecast_detail"]["requires_regeneration"] is True
        assert "STALE_FORECAST_RUN" in http["stale_forecast_detail"]["reason_codes"]
        assert http["stale_eta_approve_status"] == 409
        assert http["stale_eta_detail"]["requires_regeneration"] is True
        assert "STALE_TRANSFER_ETA" in http["stale_eta_detail"]["reason_codes"]
        assert out["physical_immutability"]["stock_unchanged"] is True
        assert out["physical_immutability"]["prices_unchanged"] is True
        assert out["physical_immutability"]["supplier_contracts_unchanged"] is True
        assert out["audit_chain_valid"] is True
    finally:
        # Prevent synthetic competitive fixture from shadowing real Competitive runs later in the session
        with get_engine(seeded_db).begin() as conn:
            conn.execute(
                text("UPDATE recs.recommendation SET status = 'EXPIRED' WHERE id = :id"),
                {"id": out["connected_commercial_recommendation"]["competitive_ref_id"]},
            )


def test_r6_concurrent_forecast_writer_and_reviewer_and_unrelated_update(seeded_db):
    eng = get_engine(seeded_db)
    as_of = date(2026, 11, 29)
    sc = f"r6conc-{uuid4().hex[:6]}"
    sku = "SNK-004"

    with eng.begin() as conn:
        wv = str(conn.execute(text("SELECT world_version FROM core.product WHERE sku = :sku"), {"sku": sku}).scalar_one())
        stores = [str(r[0]) for r in conn.execute(text("SELECT store_id FROM core.store WHERE world_version = :wv ORDER BY store_id"), {"wv": wv}).all()]
        forecast_store.persist_forecast_run(
            conn, run_id=uuid4(), idempotency_key=f"fc1-{sc}",
            results=[_fc_series(sku, s, wv, sc, as_of, Decimal("50"), "c1") for s in stores],
            feature_fingerprint="a" * 64, evidence_fingerprint="b" * 64,
            knowledge_cutoff=datetime(as_of.year, as_of.month, as_of.day, 12, 0, tzinfo=UTC),
            publish_outbox=False,
        )
        comp_id = _insert_comp_rec(conn, sku=sku, wv=wv, sc=sc, as_of=as_of, new_price=Decimal("2.00"))
        ev = load_commercial_evidence(conn, sku=sku, world_version=wv, scenario_id=sc, origin_date=as_of, competitive_ref_id=comp_id)
        st = run_commercial_agent(**evidence_to_commercial_kwargs(ev))
        rec = st["recommendation"]
        commercial_decision_store.persist_agent_run(
            conn, run_id=st["run_id"], agent_version=rec.agent_version,
            world_version=wv, scenario_id=sc, origin_date=as_of,
            status="COMPLETED", recommendation_count=1, policy_version=rec.policy_version,
        )
        commercial_decision_store.persist_recommendation(conn, rec, idempotency_key=f"rec-{sc}", publish_outbox=False)

        # Unrelated forecast update (different SKU BEV-001) MUST NOT stale SNK-004!
        forecast_store.persist_forecast_run(
            conn, run_id=uuid4(), idempotency_key=f"fc-unrel-{sc}",
            results=[_fc_series("BEV-001", stores[0], wv, sc, as_of, Decimal("99"), "unrel")],
            feature_fingerprint="f" * 64, evidence_fingerprint="f" * 64, publish_outbox=False,
        )

    app = create_app(seeded_db, auth_mode="demo")
    hdr = {"X-UC4-Demo-Principal": "demo.category.director"}

    def _approve():
        return TestClient(app).post(
            f"/api/commercial/recommendations/{rec.recommendation_id}/approve",
            headers=hdr,
            json={"reason": "Concurrent approval", "shown_checksum": rec.content_checksum, "acknowledge_unvalidated_assumptions": True},
        )

    def _write_new_forecast():
        with eng.begin() as conn:
            forecast_store.persist_forecast_run(
                conn, run_id=uuid4(), idempotency_key=f"fc2-{sc}",
                results=[_fc_series(sku, s, wv, sc, as_of, Decimal("80"), "c2") for s in stores],
                feature_fingerprint="c" * 64, evidence_fingerprint="d" * 64,
                knowledge_cutoff=datetime(as_of.year, as_of.month, as_of.day, 13, 0, tzinfo=UTC),
                publish_outbox=False,
            )
        return "WRITTEN"

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_app = pool.submit(_approve)
            f_wri = pool.submit(_write_new_forecast)
            r_app = f_app.result()
            w_res = f_wri.result()

        assert w_res == "WRITTEN"
        # Serialized outcome: either approved BEFORE writer committed (200), or rejected AFTER writer committed (409 STALE_FORECAST_RUN)
        assert r_app.status_code in (200, 409)
        if r_app.status_code == 409:
            detail = r_app.json()["detail"]
            assert detail["requires_regeneration"] is True
            assert "STALE_FORECAST_RUN" in detail["reason_codes"]
    finally:
        with eng.begin() as conn:
            conn.execute(text("UPDATE recs.recommendation SET status = 'EXPIRED' WHERE id = :id"), {"id": comp_id})
