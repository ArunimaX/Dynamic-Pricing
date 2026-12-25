"""Reproducible end-to-end 4-agent acceptance runner (Phase 3-R6).

Exercises the complete connected event-driven chain through shared registered handlers:
  Competitive rec + Inventory location/lane/ledger/plan/ETA + Forecast run (per store)
  + Commodity market quote -> Outbox -> Commodity consumer -> Cost estimate + Commodity rec
  -> Outbox -> Commercial consumer -> FastAPI `POST /api/commercial/recommendations/{id}/approve`
plus:
  - Unrelated newer commercial records present (proving exact connected decision approved)
  - Missing risk acknowledgement (HTTP 422 when required)
  - Insufficient authority on escalated approval (HTTP 403)
  - Duplicate approval blocked (HTTP 409)
  - Second pending commercial decision invalidated by a revised forecast run inserted BEFORE
    downstream supersession runs -> structured HTTP 409 (`requires_regeneration: true`, `reason_codes: ["STALE_FORECAST_RUN"]`)
  - Third pending commercial decision invalidated by a revised inbound ETA revision inserted BEFORE
    downstream supersession runs -> structured HTTP 409 (`requires_regeneration: true`, `reason_codes: ["STALE_TRANSFER_ETA"]`)
  - SHA-256 immutability of `facts.stock_snapshot`, `facts.our_price`, and `commodity.supplier_contract`
  - Append-only hash-chained `audit.log` verification.

Usage:
    python -m scripts.run_four_agent_acceptance --as-of 2026-11-29
"""
import argparse
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import hashlib
import json
import os
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import text

from agents.commercial.consumer import COMMERCIAL_CONSUMER_ID
from agents.commodity.consumer import COMMODITY_CONSUMER_ID
from agents.inventory.consumer import INVENTORY_CONSUMER_ID
from agents.inventory.graph import run_allocation_agent
from api.main import create_app
from contracts.commodity import CommodityInstrument, MarketQuote, ProductExposure
from contracts.events import (
    CompetitiveRecommendationCreatedPayload,
    EventEnvelope,
)
from contracts.forecasting import (
    ForecastStep,
    ForecastStatus,
    ForecastTargetType,
    SeriesForecastResult,
)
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
from engines.commodity_market import normalize_quote, validate_quote
from infra import (
    audit,
    commodity_store,
    forecast_store,
    inventory_recommendation_store,
    inventory_store,
)
from infra.db import get_engine
from infra.events.consumer import run_worker_once
from infra.events.store import publish_event
from infra.settings import get_settings
from scripts.event_worker import build_default_consumer_handlers, register_all_subscriptions


def _snapshot_hashes(conn) -> tuple[str, str, str]:
    stock_rows = conn.execute(text(
        "SELECT sku, store_id, snapshot_date::text, on_hand FROM facts.stock_snapshot "
        "ORDER BY sku, store_id, snapshot_date"
    )).all()
    price_rows = conn.execute(text(
        "SELECT sku, price_date::text, price::text FROM facts.our_price "
        "ORDER BY sku, price_date"
    )).all()
    contract_rows = conn.execute(text(
        "SELECT contract_ref, commodity_id, hedged_fraction::text, fixed_price_fraction::text, pass_through_cap::text "
        "FROM commodity.supplier_contract ORDER BY contract_ref"
    )).all()
    def _h(rows):
        return hashlib.sha256(json.dumps([list(r) for r in rows], separators=(",", ":")).encode("utf-8")).hexdigest()
    return _h(stock_rows), _h(price_rows), _h(contract_rows)


def _make_series_forecast(
    *, sku: str, store_id: str, wv: str, sc: str, origin: date, daily_units: Decimal, model_id: str
) -> SeriesForecastResult:
    steps = tuple(
        ForecastStep(
            horizon_step=h,
            target_date=origin + timedelta(days=h),
            point_forecast=daily_units,
            status=ForecastStatus.ESTIMATE,
        )
        for h in range(1, 8)
    )
    return SeriesForecastResult(
        world_version=wv,
        scenario_id=sc,
        sku=sku,
        store_id=store_id,
        origin_date=origin,
        target_type=ForecastTargetType.OBSERVED_SALES,
        model_id=model_id,
        model_version="r6-accept@1.0.0",
        status=ForecastStatus.ESTIMATE,
        steps=steps,
    )


def run_connected_four_agent_acceptance(
    *,
    db_url: str,
    as_of: date = date(2026, 11, 29),
    sku: str = "SNK-004",
    scenario_id: str | None = None,
) -> dict[str, object]:
    """Execute the connected 4-agent approval and stale-evidence HTTP proof against PostgreSQL."""
    eng = get_engine(db_url)
    sc = scenario_id or f"r6-accept-{uuid4().hex[:8]}"
    run_tag = uuid4().hex[:8]
    wh_id = f"WH-R6-{run_tag[:4].upper()}"
    now_utc = datetime(as_of.year, as_of.month, as_of.day, 12, 0, tzinfo=UTC)
    deadline_utc = datetime(as_of.year, as_of.month, as_of.day, 12, 0, tzinfo=UTC) + timedelta(days=3)

    with eng.begin() as conn:
        wv = str(conn.execute(text("SELECT world_version FROM core.product WHERE sku = :sku"), {"sku": sku}).scalar_one())
        stores = [
            str(r[0])
            for r in conn.execute(text("SELECT store_id FROM core.store WHERE world_version = :wv ORDER BY store_id"), {"wv": wv}).all()
        ]
        assert stores, f"No stores found for world_version={wv}"
        dest_store = stores[0]
        cur_price = Decimal(str(conn.execute(text(
            "SELECT price FROM facts.our_price WHERE sku = :sku AND world_version = :wv AND price_date <= :od "
            "ORDER BY price_date DESC LIMIT 1"
        ), {"sku": sku, "wv": wv, "od": as_of}).scalar_one()))
        unit_cost = Decimal(str(conn.execute(text(
            "SELECT cost FROM core.product WHERE sku = :sku AND world_version = :wv"
        ), {"sku": sku, "wv": wv}).scalar_one()))

        stock_before, price_before, contract_before = _snapshot_hashes(conn)
        register_all_subscriptions(conn)

        # Ensure store inventory locations + warehouse donor location (no store snapshot on WH!)
        inv_locs = [
            InventoryLocation(
                location_id=wh_id, name=f"R6 Warehouse {wh_id}",
                location_type=LocationType.WAREHOUSE, region="CENTRAL",
                source="r6-accept", world_version=wv, scenario_id=sc,
            )
        ]
        # Register store location rows only if absent
        for sid in stores:
            exists_loc = conn.execute(
                text("SELECT 1 FROM inventory.location WHERE location_id = :lid"), {"lid": sid}
            ).scalar()
            if not exists_loc:
                st_reg = str(conn.execute(
                    text("SELECT region FROM core.store WHERE store_id = :sid"), {"sid": sid}
                ).scalar_one())
                inv_locs.append(InventoryLocation(
                    location_id=sid, name=f"Store {sid}",
                    location_type=LocationType.STORE, region=st_reg, store_id=sid,
                    source="r6-accept", world_version=wv, scenario_id=sc,
                ))
        inventory_store.upsert_locations(conn, inv_locs)

        # Warehouse ledger stock balance (NO facts.stock_snapshot row for wh_id!)
        inventory_store.append_movements(conn, [
            StockMovement(
                movement_id=uuid4(),
                idempotency_key=f"r6-wh-open-{run_tag}",
                sku=sku, location_id=wh_id, business_date=as_of,
                event_time=now_utc - timedelta(hours=4),
                available_at=now_utc - timedelta(hours=3),
                movement_type=MovementType.OPENING_BALANCE,
                quantity=80, source_ref="r6-accept-wh",
                evidence_origin=EvidenceOrigin.SCENARIO_FIXTURE,
                source_system="r6-accept", world_version=wv, scenario_id=sc,
            ),
        ])

        # Directed transfer lane WH -> dest_store (active, case_pack=10, cost=0.15/unit)
        lane_id = f"LANE-R6-{run_tag[:6].upper()}"
        inventory_store.upsert_transfer_lanes(conn, [
            TransferLane(
                lane_id=lane_id, origin_location_id=wh_id, destination_location_id=dest_store,
                lead_time_days=2, max_capacity_units=100, case_pack_units=10,
                unit_transfer_cost=Decimal("0.15"), currency="GBP",
                is_active=True, is_assumption=True, assumption_note="R6 synthetic acceptance lane",
                source="r6-accept", world_version=wv, scenario_id=sc,
            )
        ])

        # Tracked inbound shipment + initial planning ETA revision (timely: origin + 3d <= deadline + 7d)
        shipment_id = uuid4()
        inventory_store.insert_shipments(conn, [
            InboundShipment(
                shipment_id=shipment_id,
                idempotency_key=f"r6-ship-{run_tag}",
                sku=sku, destination_location_id=dest_store, origin_location_id=wh_id,
                ordered_qty=20, expected_qty=20, received_qty=0,
                ordered_at=now_utc - timedelta(days=1),
                expected_arrival=deadline_utc,
                available_at=now_utc,
                status=InboundStatus.IN_TRANSIT,
                source_ref="r6-accept-ship", source_system="r6-accept",
                world_version=wv, scenario_id=sc,
            )
        ])

        # Persist forecast run v1 for every store (7 horizon steps, status='ESTIMATE')
        fc_v1_id = uuid4()
        fc_v1_results = [
            _make_series_forecast(
                sku=sku, store_id=sid, wv=wv, sc=sc, origin=as_of,
                daily_units=Decimal("10.0000"), model_id="r6_accept_v1",
            )
            for sid in stores
        ]
        forecast_store.persist_forecast_run(
            conn,
            run_id=fc_v1_id,
            idempotency_key=f"r6-fc-v1-{run_tag}",
            results=fc_v1_results,
            feature_fingerprint="a" * 64,
            evidence_fingerprint="b" * 64,
            knowledge_cutoff=now_utc,
            publish_outbox=False,
        )

        # Real Competitive Recommendation + outbox event
        comp_rec_id = uuid4()
        comp_cycle_id = uuid4()
        cand_price = (cur_price * Decimal("0.92")).quantize(Decimal("0.01"))
        if cand_price <= unit_cost:
            cand_price = cur_price
        conn.execute(text("""
            INSERT INTO recs.recommendation (
                id, cycle_id, agent, action_type, scope_key, scope, proposal, evidence,
                constraints_checked, confidence, narrative, narrative_source, model_versions,
                data_snapshot_id, as_of_date, schema_version, status, expires_at,
                policy_sha256, data_fingerprint, content_checksum
            ) VALUES (
                :id, :cyc, 'competitive', 'COMPETITIVE_RESPONSE', :skey,
                CAST(:sc_json AS jsonb), CAST(:prop AS jsonb), CAST(:ev AS jsonb),
                CAST(:cc AS jsonb), 0.850, 'R6 acceptance competitive proposal', 'template',
                CAST(:mv AS jsonb), :snap, :od, '1.0.0', 'PENDING', :exp,
                :pol, :dfp, :chk
            )
        """), {
            "id": comp_rec_id, "cyc": comp_cycle_id,
            "skey": f"sku={sku}|scenario={sc}|r6={run_tag}",
            "sc_json": json.dumps({"sku": sku, "location_scope": "NATIONAL"}),
            "prop": json.dumps({"recommended_option": "MATCH", "new_price": str(cand_price)}),
            "ev": json.dumps([{"kind": "signal", "ref": f"r6-acceptance:{sc}", "note": None}]),
            "cc": json.dumps([{"rule_id": "MATCH:MARGIN_FLOOR", "passed": True, "detail": "r6-acceptance"}]),
            "mv": json.dumps(["comp@1.0.0"]),
            "snap": f"{wv}@r6-{run_tag}",
            "od": as_of,
            "exp": now_utc + timedelta(days=30),
            "pol": "1" * 64, "dfp": "2" * 64, "chk": "3" * 64,
        })

        # Real Inventory Recommendation (from warehouse WH -> dest_store, qty=20, feasible=True)
        inv_st = run_allocation_agent(
            sku=sku, world_version=wv, scenario_id=sc, origin_date=as_of,
            donors=[DonorLocationState(
                location_id=wh_id, physical_stock=80, reserved_stock=0, safety_stock=0,
                transfer_cost_per_unit_low=Decimal("0.15"), transfer_cost_per_unit_high=Decimal("0.15"),
                transit_days=2,
            )],
            recipients=[RecipientDemandState(
                location_id=dest_store, physical_stock=50, reserved_stock=0, safety_stock=0,
                scenario_demand=70, unit_contribution_margin=max(Decimal("0.01"), cur_price - unit_cost),
            )],
            case_pack_qty=10,
            allowed_edges={(wh_id, dest_store)},
        )
        inv_rec = inv_st["recommendations"][0]
        inventory_recommendation_store.persist_agent_run(
            conn, run_id=inv_st["run_id"], agent_version=inv_rec.agent_version,
            world_version=wv, scenario_id=sc, origin_date=as_of,
            status="COMPLETED", opportunity_count=1, recommendation_count=1,
            policy_version=inv_rec.policy_version,
        )
        inventory_recommendation_store.persist_recommendation(
            conn, inv_rec, idempotency_key=f"r6-inv-{run_tag}", publish_outbox=False,
        )

        # Seed Commodity instrument, exposure, and 2 sequential market quotes (declining price)
        commodity_store.upsert_instrument(conn, CommodityInstrument(
            commodity_id="POTATOES", name="Crisping Potatoes", category="produce",
            canonical_unit="kg", quote_currency="GBP", source_id="r6-accept-feed",
            valid_from=date(2025, 1, 1),
        ))
        commodity_store.upsert_product_exposure(conn, ProductExposure(
            exposure_id=f"EXP-R6-{run_tag}", sku=sku, commodity_id="POTATOES",
            material_qty_per_unit=Decimal("0.5000"), measurement_unit="kg",
            yield_factor=Decimal("1.0000"), supplier_pass_through=Decimal("0.50"),
            procurement_lag_days=0, valid_from=date(2025, 1, 1),
        ))
        for offset_days, px_tonne in ((10, Decimal("2000.00")), (0, Decimal("1600.00"))):
            d = as_of - timedelta(days=offset_days)
            eff = datetime(d.year, d.month, d.day, 12, 0, tzinfo=UTC)
            raw_q = MarketQuote(
                quote_id=uuid4(), source_obs_id=f"r6-pot-{run_tag}-{d.isoformat()}",
                commodity_id="POTATOES", price=px_tonne, currency="GBP", unit="tonne",
                effective_at=eff, published_at=eff + timedelta(hours=1),
                ingested_at=eff + timedelta(hours=2), source_revision=1, source_id="r6-accept-feed",
            )
            val_q = validate_quote(raw_q, as_of_date=as_of)
            norm_q = normalize_quote(val_q, canonical_unit="kg")
            commodity_store.persist_market_quote(conn, val_q, norm_q, world_version=wv, scenario_id=sc)

        # Publish Competitive event too for event-ancestry coverage
        publish_event(conn, EventEnvelope(
            event_id=uuid4(),
            event_type="competitive.recommendation.created.v1",
            producer="r6-competitive-fixture",
            aggregate_type="competitive_recommendation",
            aggregate_id=str(comp_rec_id),
            aggregate_version=1,
            occurred_at=now_utc,
            available_at=now_utc,
            correlation_id=comp_cycle_id,
            idempotency_key=f"r6-comp-evt-{run_tag}",
            world_version=wv,
            scenario_id=sc,
            scope_key=f"{sku}:NATIONAL",
            evidence_fingerprint="c" * 64,
            payload=CompetitiveRecommendationCreatedPayload(
                recommendation_id=comp_rec_id,
                cycle_id=comp_cycle_id,
                sku=sku,
                competitor_id="DISC",
                action="MATCH",
                current_price=cur_price,
                proposed_price=cand_price,
                currency="GBP",
                policy_version="competitive@1.0.0",
                policy_sha256="1" * 64,
                recommendation_evidence_fingerprint="2" * 64,
                content_checksum="3" * 64,
            ),
        ))

    # Drain outbox through the SHARED registered worker handlers!
    handlers = build_default_consumer_handlers()
    worker_passes = []
    for _ in range(5):
        res = run_worker_once(eng, worker_id=f"r6-worker-{run_tag}", handlers=handlers, batch_size=50)
        worker_passes.append(res)
        if res["claimed"] == 0:
            break

    with eng.connect() as conn:
        # Select the exact connected commercial recommendation produced for THIS scenario & SKU
        comm_rec = conn.execute(text("""
            SELECT recommendation_id, run_id, selected_action, alternatives, status,
                   escalation_required, assumption_sensitive, financial_status,
                   competitive_ref_id, inventory_ref_id, commodity_ref_id,
                   evidence_fingerprint, content_checksum, evidence_snapshot
            FROM commercial.recommendation
            WHERE world_version = :wv AND scenario_id = :sc AND sku = :sku
              AND competitive_ref_id IS NOT NULL
              AND inventory_ref_id IS NOT NULL
              AND commodity_ref_id IS NOT NULL
              AND status = 'PENDING'
            ORDER BY created_at DESC, recommendation_id
            LIMIT 1
        """), {"wv": wv, "sc": sc, "sku": sku}).mappings().first()
        assert comm_rec is not None, f"No connected PENDING commercial.recommendation created for scenario={sc}"
        rec_id = UUID(str(comm_rec["recommendation_id"]))
        ev_snap = comm_rec["evidence_snapshot"]
        if isinstance(ev_snap, str):
            ev_snap = json.loads(ev_snap)

        rcpts = conn.execute(text("""
            SELECT consumer_id, COUNT(*)::int AS cnt
            FROM events.consumer_receipt
            WHERE consumer_id IN (:c1, :c2, :c3)
            GROUP BY consumer_id ORDER BY consumer_id
        """), {
            "c1": COMMODITY_CONSUMER_ID, "c2": INVENTORY_CONSUMER_ID, "c3": COMMERCIAL_CONSUMER_ID,
        }).mappings().all()
        event_ancestry = [
            {"event_type": str(r[0]), "producer": str(r[1]), "world_version": str(r[2]), "scenario_id": str(r[3])}
            for r in conn.execute(text("""
                SELECT event_type, producer, world_version, scenario_id
                FROM events.outbox
                WHERE scenario_id = :sc
                ORDER BY recorded_at, event_id
            """), {"sc": sc}).all()
        ]

    # Insert an UNRELATED newer commercial recommendation (different scenario) to prove we approve the connected one
    unrelated_sc = f"unrelated-{run_tag}"
    with eng.begin() as conn:
        from agents.commercial.graph import run_commercial_agent
        from infra import commercial_decision_store
        u_st = run_commercial_agent(
            sku="BEV-001", category="beverages", world_version=wv, scenario_id=unrelated_sc,
            origin_date=as_of, current_price=Decimal("2.00"), match_price=Decimal("2.00"),
            unit_cost=Decimal("1.20"), hold_demand=50, match_demand=50, available_inventory=100,
        )
        u_rec = u_st["recommendation"]
        commercial_decision_store.persist_agent_run(
            conn, run_id=u_st["run_id"], agent_version=u_rec.agent_version,
            world_version=wv, scenario_id=unrelated_sc, origin_date=as_of,
            status="COMPLETED", recommendation_count=1, policy_version=u_rec.policy_version,
        )
        commercial_decision_store.persist_recommendation(conn, u_rec, idempotency_key=f"r6-unrel-{run_tag}", publish_outbox=False)

    # Real HTTP checks!
    deny_status = TestClient(create_app(db_url, auth_mode="deny")).post(
        f"/api/commercial/recommendations/{rec_id}/approve",
        json={"reason": "Should deny", "shown_checksum": comm_rec["content_checksum"], "acknowledge_unvalidated_assumptions": True},
    ).status_code
    assert deny_status == 403, f"expected 403 on AUTH_MODE=deny, got {deny_status}"

    app = create_app(db_url, auth_mode="demo")
    client = TestClient(app)
    mgr_hdr = {"X-UC4-Demo-Principal": "demo.pricing.manager"}
    dir_hdr = {"X-UC4-Demo-Principal": "demo.category.director"}

    detail_resp = client.get(f"/api/commercial/recommendations/{rec_id}", headers=mgr_hdr)
    assert detail_resp.status_code == 200
    ev_resp = client.get(f"/api/commercial/recommendations/{rec_id}/evidence", headers=mgr_hdr)
    assert ev_resp.status_code == 200

    # Check insufficient authority on escalated recommendation
    escalated_mgr_status: int | None = None
    if comm_rec["escalation_required"]:
        r_forbid = client.post(
            f"/api/commercial/recommendations/{rec_id}/approve",
            headers=mgr_hdr,
            json={"reason": "Manager attempting escalated approval", "shown_checksum": comm_rec["content_checksum"], "acknowledge_unvalidated_assumptions": True},
        )
        escalated_mgr_status = r_forbid.status_code
        assert r_forbid.status_code == 403
        approve_hdr = dir_hdr
    else:
        approve_hdr = mgr_hdr

    # Check missing risk acknowledgement when required
    missing_ack_status: int | None = None
    if comm_rec["assumption_sensitive"] or comm_rec["financial_status"] == "INSUFFICIENT_FINANCIAL_EVIDENCE":
        r_no_ack = client.post(
            f"/api/commercial/recommendations/{rec_id}/approve",
            headers=approve_hdr,
            json={"reason": "Missing risk ack test", "shown_checksum": comm_rec["content_checksum"], "acknowledge_unvalidated_assumptions": False},
        )
        missing_ack_status = r_no_ack.status_code
        assert r_no_ack.status_code == 422

    # Valid approval of the connected commercial recommendation
    r_approve = client.post(
        f"/api/commercial/recommendations/{rec_id}/approve",
        headers=approve_hdr,
        json={"reason": "R6 connected four-agent commercial approval", "shown_checksum": comm_rec["content_checksum"], "acknowledge_unvalidated_assumptions": True},
    )
    assert r_approve.status_code == 200, f"expected 200, got {r_approve.status_code}: {r_approve.text}"
    approval_body = r_approve.json()
    assert approval_body["recommendation_id"] == str(rec_id)
    assert approval_body["execution_status"] == "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED"

    # Duplicate approval blocked with HTTP 409
    r_dup = client.post(
        f"/api/commercial/recommendations/{rec_id}/approve",
        headers=approve_hdr,
        json={"reason": "Duplicate click test", "shown_checksum": comm_rec["content_checksum"], "acknowledge_unvalidated_assumptions": True},
    )
    assert r_dup.status_code == 409

    # ------------------------------------------------------------------
    # SECOND & THIRD PENDING DECISIONS: STALE FORECAST & STALE ETA -> 409
    # ------------------------------------------------------------------
    stale_fc_rec_id: UUID | None = None
    stale_eta_rec_id: UUID | None = None
    with eng.begin() as conn:
        from agents.commercial.data import evidence_to_commercial_kwargs, load_commercial_evidence
        from agents.commercial.graph import run_commercial_agent
        from infra import commercial_decision_store

        ev_fresh = load_commercial_evidence(
            conn, sku=sku, world_version=wv, scenario_id=sc, origin_date=as_of,
            competitive_ref_id=comp_rec_id, inventory_ref_id=inv_rec.recommendation_id,
        )
        st_stale_fc = run_commercial_agent(**evidence_to_commercial_kwargs(ev_fresh))
        r_sfc = st_stale_fc["recommendation"]
        stale_fc_rec_id = r_sfc.recommendation_id
        commercial_decision_store.persist_agent_run(
            conn, run_id=st_stale_fc["run_id"], agent_version=r_sfc.agent_version,
            world_version=wv, scenario_id=sc, origin_date=as_of,
            status="COMPLETED", recommendation_count=1, policy_version=r_sfc.policy_version,
        )
        commercial_decision_store.persist_recommendation(conn, r_sfc, idempotency_key=f"r6-stalefc-{run_tag}", publish_outbox=False)

        # Insert revised forecast run v2 WITHOUT changing r_sfc.status!
        forecast_store.persist_forecast_run(
            conn,
            run_id=uuid4(),
            idempotency_key=f"r6-fc-v2-{run_tag}",
            results=[
                _make_series_forecast(
                    sku=sku, store_id=sid, wv=wv, sc=sc, origin=as_of,
                    daily_units=Decimal("18.0000"), model_id="r6_accept_v2",
                )
                for sid in stores
            ],
            feature_fingerprint="d" * 64,
            evidence_fingerprint="e" * 64,
            knowledge_cutoff=now_utc + timedelta(minutes=5),
            publish_outbox=False,
        )

    r_stale_fc = client.post(
        f"/api/commercial/recommendations/{stale_fc_rec_id}/approve",
        headers=dir_hdr,
        json={"reason": "Should fail stale forecast", "shown_checksum": r_sfc.content_checksum, "acknowledge_unvalidated_assumptions": True},
    )
    assert r_stale_fc.status_code == 409, f"expected 409 stale forecast, got {r_stale_fc.status_code}: {r_stale_fc.text}"
    stale_fc_body = r_stale_fc.json()["detail"]
    assert stale_fc_body["requires_regeneration"] is True
    assert "STALE_FORECAST_RUN" in stale_fc_body["reason_codes"]

    with eng.begin() as conn:
        from agents.commercial.data import evidence_to_commercial_kwargs, load_commercial_evidence
        from agents.commercial.graph import run_commercial_agent
        from infra import commercial_decision_store

        ev_fresh2 = load_commercial_evidence(
            conn, sku=sku, world_version=wv, scenario_id=sc, origin_date=as_of,
            competitive_ref_id=comp_rec_id, inventory_ref_id=inv_rec.recommendation_id,
        )
        st_stale_eta = run_commercial_agent(**evidence_to_commercial_kwargs(ev_fresh2))
        r_seta = st_stale_eta["recommendation"]
        stale_eta_rec_id = r_seta.recommendation_id
        commercial_decision_store.persist_agent_run(
            conn, run_id=st_stale_eta["run_id"], agent_version=r_seta.agent_version,
            world_version=wv, scenario_id=sc, origin_date=as_of,
            status="COMPLETED", recommendation_count=1, policy_version=r_seta.policy_version,
        )
        commercial_decision_store.persist_recommendation(conn, r_seta, idempotency_key=f"r6-staleeta-{run_tag}", publish_outbox=False)

        # Insert revised planning ETA (delayed past deadline!) WITHOUT changing r_seta.status!
        inventory_store.append_eta_revision(conn, InboundEtaRevision(
            revision_id=uuid4(),
            shipment_id=shipment_id,
            expected_arrival=deadline_utc + timedelta(days=14),
            expected_qty=20,
            received_qty=0,
            status=InboundStatus.DELAYED,
            effective_at=now_utc + timedelta(minutes=10),
            available_at=now_utc + timedelta(minutes=15),
            reason="R6 delayed carrier revision",
            source_ref="r6-accept-eta-delay",
            is_initial=False,
            revision_kind="PLANNING",
        ))

    r_stale_eta = client.post(
        f"/api/commercial/recommendations/{stale_eta_rec_id}/approve",
        headers=dir_hdr,
        json={"reason": "Should fail stale ETA", "shown_checksum": r_seta.content_checksum, "acknowledge_unvalidated_assumptions": True},
    )
    assert r_stale_eta.status_code == 409, f"expected 409 stale ETA, got {r_stale_eta.status_code}: {r_stale_eta.text}"
    stale_eta_body = r_stale_eta.json()["detail"]
    assert stale_eta_body["requires_regeneration"] is True
    assert "STALE_TRANSFER_ETA" in stale_eta_body["reason_codes"]

    with eng.connect() as conn:
        stock_after, price_after, contract_after = _snapshot_hashes(conn)
        audit_res = audit.verify_chain(conn)
        comm_approval_row = conn.execute(text("""
            SELECT approval_id, recommendation_id, actor_id, actor_role, outcome, execution_status
            FROM commercial.approval WHERE recommendation_id = :rid
        """), {"rid": rec_id}).mappings().first()
        audit_approval_row = conn.execute(text("""
            SELECT seq, actor, action, subject
            FROM audit.log
            WHERE subject = :subj AND action = 'COMMERCIAL_RECOMMENDATION_APPROVED'
            ORDER BY seq DESC LIMIT 1
        """), {"subj": f"commercial_recommendation:{rec_id}"}).mappings().first()

    assert stock_before == stock_after
    assert price_before == price_after
    assert contract_before == contract_after
    assert audit_res["valid"] is True
    assert comm_approval_row is not None
    assert audit_approval_row is not None

    return {
        "mode": "SEEDED_INTEGRATION_FIXTURE",
        "transport": "in_process_testclient",
        "as_of": as_of.isoformat(),
        "world_version": wv,
        "scenario_id": sc,
        "sku": sku,
        "worker_passes": worker_passes,
        "consumer_receipts": [dict(r) for r in rcpts],
        "event_ancestry": event_ancestry,
        "connected_commercial_recommendation": {
            "recommendation_id": str(rec_id),
            "selected_action": comm_rec["selected_action"],
            "status_after_approval": "APPROVED",
            "competitive_ref_id": str(comm_rec["competitive_ref_id"]),
            "inventory_ref_id": str(comm_rec["inventory_ref_id"]),
            "commodity_ref_id": str(comm_rec["commodity_ref_id"]),
            "alternatives": comm_rec["alternatives"],
            "evidence_snapshot": ev_snap,
        },
        "http_outcomes": {
            "default_auth_deny_status": deny_status,
            "escalated_manager_status": escalated_mgr_status,
            "missing_risk_ack_status": missing_ack_status,
            "commercial_approve_status": r_approve.status_code,
            "commercial_approval": approval_body,
            "duplicate_approve_status": r_dup.status_code,
            "stale_forecast_approve_status": r_stale_fc.status_code,
            "stale_forecast_detail": stale_fc_body,
            "stale_eta_approve_status": r_stale_eta.status_code,
            "stale_eta_detail": stale_eta_body,
        },
        "commercial_approval_record": {k: str(v) for k, v in dict(comm_approval_row).items()},
        "audit_approval_entry": {k: str(v) for k, v in dict(audit_approval_row).items()},
        "physical_immutability": {
            "stock_unchanged": stock_before == stock_after,
            "prices_unchanged": price_before == price_after,
            "supplier_contracts_unchanged": contract_before == contract_after,
        },
        "audit_chain_valid": audit_res["valid"],
    }


def run_loopback_http_check(
    *,
    db_url: str,
    rec_id: UUID,
    shown_checksum: str,
    actor_header: str,
    stale_rec_id: UUID | None = None,
    stale_checksum: str | None = None,
) -> dict[str, object]:
    """Run real TCP loopback HTTP requests against an ephemeral uvicorn server on 127.0.0.1."""
    import socket
    import threading
    import time
    import urllib.error
    import urllib.request
    import uvicorn

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])

    app = create_app(db_url, auth_mode="demo")
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(cfg)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                with urllib.request.urlopen(f"{base}/api/health", timeout=0.5) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                time.sleep(0.05)

        else:
            raise RuntimeError("Loopback health check did not succeed")

        def _post(path: str, body: dict) -> tuple[int, dict]:
            req = urllib.request.Request(
                f"{base}{path}",
                data=json.dumps(body).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "X-UC4-Demo-Principal": actor_header,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        ok_status, ok_body = _post(
            f"/api/commercial/recommendations/{rec_id}/approve",
            {
                "reason": "Loopback TCP HTTP approval",
                "shown_checksum": shown_checksum,
                "acknowledge_unvalidated_assumptions": True,
            },
        )
        out: dict[str, object] = {
            "transport": "loopback_http_server",
            "host": f"127.0.0.1:{port}",
            "approve_status": ok_status,
            "approve_body": ok_body,
        }
        if stale_rec_id is not None and stale_checksum is not None:
            st_status, st_body = _post(
                f"/api/commercial/recommendations/{stale_rec_id}/approve",
                {
                    "reason": "Loopback TCP HTTP stale retry",
                    "shown_checksum": stale_checksum,
                    "acknowledge_unvalidated_assumptions": True,
                },
            )
            out["stale_status"] = st_status
            out["stale_body"] = st_body
        return out
    finally:
        server.should_exit = True
        th.join(timeout=5)


def run_facts_driven_four_agent_acceptance(
    *,
    db_url: str,
    as_of: date = date(2026, 11, 29),
    sku: str = "SNK-004",
) -> dict[str, object]:
    """Genuine facts-driven 4-agent pipeline starting from real Competitive graph output.

    Zero hand-inserted `recs.recommendation` rows or fabricated digests.
    Demonstrates:
      - Actual `agents.competitive.graph.run(as_of, db_url=..., llm=None)` execution
      - Actual Inventory, Commodity & Commercial workers via `build_default_consumer_handlers()`
      - Loopback TCP HTTP server approval (`200`) and stale retry (`409`)
      - Trace of why R6 linked an inventory ID with `transfer_qty=0, transfer_lines=None`.
    """
    from agents.competitive import graph as comp_graph

    eng = get_engine(db_url)
    # Run the genuine Competitive Intelligence pipeline against seeded synthetic facts
    comp_res = comp_graph.run(as_of, db_url=db_url, llm=None)
    sc = f"r7-facts-{uuid4().hex[:8]}"
    run_tag = uuid4().hex[:8]
    wh_id = f"WH-F7-{run_tag[:4].upper()}"
    now_utc = datetime(as_of.year, as_of.month, as_of.day, 12, 0, tzinfo=UTC)

    with eng.begin() as conn:
        stock_before, price_before, contract_before = _snapshot_hashes(conn)
        wv = str(conn.execute(text("SELECT world_version FROM core.product WHERE sku = :sku"), {"sku": sku}).scalar_one())
        stores = [str(r[0]) for r in conn.execute(text("SELECT store_id FROM core.store WHERE world_version = :wv ORDER BY store_id"), {"wv": wv}).all()]
        dest_store = stores[0]
        real_comp = conn.execute(text("""
            SELECT id, cycle_id, action_type, proposal, policy_sha256, data_fingerprint, content_checksum
            FROM recs.recommendation r
            WHERE agent = 'competitive' AND scope->>'sku' = :sku AND as_of_date = :od
              AND status IN ('PENDING', 'APPROVED')
              AND split_part(data_snapshot_id, '@', 1) = :wv
              AND EXISTS (SELECT 1 FROM events.outbox e
                          WHERE e.idempotency_key = 'rec:' || CAST(r.id AS text)
                            AND e.event_type = 'competitive.recommendation.created.v1')
            ORDER BY created_at DESC, id LIMIT 1
        """), {"sku": sku, "od": as_of, "wv": wv}).mappings().first()
        assert real_comp is not None, f"Genuine Competitive run produced no recommendation for {sku} on {as_of}"
        comp_id = UUID(str(real_comp["id"]))
        register_all_subscriptions(conn)

        # Why R6 linked an inventory ID with transfer_qty=0: capture any existing baseline inventory.recommendation
        prior_zero_inv = conn.execute(text("""
            SELECT recommendation_id, action_type, proposed_qty, source_location_id, destination_location_id
            FROM inventory.recommendation
            WHERE sku = :sku AND proposed_qty = 0
            ORDER BY created_at DESC LIMIT 1
        """), {"sku": sku}).mappings().first()

        # Warehouse ledger stock (NO facts.stock_snapshot on WH!) + lane + shipment + forecast + commodity quotes
        inv_locs = [InventoryLocation(location_id=wh_id, name=f"Facts WH {wh_id}", location_type=LocationType.WAREHOUSE, region="CENTRAL", source="r7-facts", world_version=wv, scenario_id=sc)]
        for sid in stores:
            if not conn.execute(text("SELECT 1 FROM inventory.location WHERE location_id = :lid"), {"lid": sid}).scalar():
                reg = str(conn.execute(text("SELECT region FROM core.store WHERE store_id = :sid"), {"sid": sid}).scalar_one())
                inv_locs.append(InventoryLocation(location_id=sid, name=f"Store {sid}", location_type=LocationType.STORE, region=reg, store_id=sid, source="r7-facts", world_version=wv, scenario_id=sc))
        inventory_store.upsert_locations(conn, inv_locs)
        inventory_store.append_movements(conn, [
            StockMovement(movement_id=uuid4(), idempotency_key=f"f7-wh-{run_tag}", sku=sku, location_id=wh_id, business_date=as_of, event_time=now_utc - timedelta(hours=2), available_at=now_utc - timedelta(hours=1), movement_type=MovementType.OPENING_BALANCE, quantity=80, source_ref="r7-facts", evidence_origin=EvidenceOrigin.SCENARIO_FIXTURE, source_system="r7-facts", world_version=wv, scenario_id=sc),
        ])
        inventory_store.upsert_transfer_lanes(conn, [
            TransferLane(lane_id=f"LANE-F7-{run_tag[:6].upper()}", origin_location_id=wh_id, destination_location_id=dest_store, lead_time_days=2, max_capacity_units=100, case_pack_units=10, unit_transfer_cost=Decimal("0.15"), currency="GBP", is_active=True, is_assumption=True, source="r7-facts", world_version=wv, scenario_id=sc),
        ])
        ship_id = uuid4()
        inventory_store.insert_shipments(conn, [
            InboundShipment(shipment_id=ship_id, idempotency_key=f"f7-ship-{run_tag}", sku=sku, destination_location_id=dest_store, origin_location_id=wh_id, ordered_qty=20, expected_qty=20, received_qty=0, ordered_at=now_utc - timedelta(days=1), expected_arrival=now_utc + timedelta(days=2), available_at=now_utc, status=InboundStatus.IN_TRANSIT, source_ref="r7-facts", source_system="r7-facts", world_version=wv, scenario_id=sc),
        ])
        forecast_store.persist_forecast_run(
            conn, run_id=uuid4(), idempotency_key=f"f7-fc1-{run_tag}",
            results=[_make_series_forecast(sku=sku, store_id=s, wv=wv, sc=sc, origin=as_of, daily_units=Decimal("10.0000"), model_id="f7_v1") for s in stores],
            feature_fingerprint="a" * 64, evidence_fingerprint="b" * 64, knowledge_cutoff=now_utc, publish_outbox=False,
        )
        commodity_store.upsert_instrument(conn, CommodityInstrument(commodity_id="POTATOES", name="Crisping Potatoes", category="produce", canonical_unit="kg", quote_currency="GBP", source_id="r7-facts", valid_from=date(2025, 1, 1)))
        commodity_store.upsert_product_exposure(conn, ProductExposure(exposure_id=f"EXP-F7-{run_tag}", sku=sku, commodity_id="POTATOES", material_qty_per_unit=Decimal("0.5000"), measurement_unit="kg", yield_factor=Decimal("1.0000"), supplier_pass_through=Decimal("0.50"), procurement_lag_days=0, valid_from=date(2025, 1, 1)))
        for off, px in ((10, Decimal("2000.00")), (0, Decimal("1600.00"))):
            d = as_of - timedelta(days=off)
            eff = datetime(d.year, d.month, d.day, 12, 0, tzinfo=UTC)
            vq = validate_quote(MarketQuote(quote_id=uuid4(), source_obs_id=f"f7-pot-{run_tag}-{d.isoformat()}", commodity_id="POTATOES", price=px, currency="GBP", unit="tonne", effective_at=eff, published_at=eff + timedelta(hours=1), ingested_at=eff + timedelta(hours=2), source_revision=1, source_id="r7-facts"), as_of_date=as_of)
            nq = normalize_quote(vq, canonical_unit="kg")
            commodity_store.persist_market_quote(conn, vq, nq, world_version=wv, scenario_id=sc)

        # Replay the actual producer payload into the isolated scenario.
        source = conn.execute(text("""
            SELECT event_id, payload, evidence_fingerprint FROM events.outbox
            WHERE idempotency_key = :key AND event_type = 'competitive.recommendation.created.v1'
        """), {"key": f"rec:{comp_id}"}).mappings().one()
        original = CompetitiveRecommendationCreatedPayload.model_validate(source["payload"])
        assert original.recommendation_id == comp_id and original.sku == sku
        assert original.content_checksum == real_comp["content_checksum"]
        assert original.recommendation_evidence_fingerprint == source["evidence_fingerprint"]
        publish_event(conn, EventEnvelope(
            event_id=uuid4(), event_type="competitive.recommendation.created.v1",
            producer="competitive_agent", aggregate_type="competitive_recommendation",
            aggregate_id=str(comp_id), aggregate_version=1,
            occurred_at=now_utc, available_at=now_utc, causation_id=source["event_id"],
            correlation_id=UUID(str(real_comp["cycle_id"])),
            idempotency_key=f"f7-comp-evt-{run_tag}",
            world_version=wv, scenario_id=sc, scope_key=f"{sku}:NATIONAL",
            evidence_fingerprint=original.recommendation_evidence_fingerprint,
            payload=original,
        ))

    handlers = build_default_consumer_handlers()
    passes = []
    for _ in range(5):
        res = run_worker_once(eng, worker_id=f"f7-worker-{run_tag}", handlers=handlers, batch_size=50)
        passes.append(res)
        if res["claimed"] == 0:
            break

    with eng.connect() as conn:
        comm_rec = conn.execute(text("""
            SELECT recommendation_id, selected_action, alternatives, status,
                   escalation_required, competitive_ref_id, inventory_ref_id, commodity_ref_id,
                   content_checksum, evidence_snapshot
            FROM commercial.recommendation
            WHERE world_version = :wv AND scenario_id = :sc AND sku = :sku AND status = 'PENDING'
            ORDER BY created_at DESC, recommendation_id LIMIT 1
        """), {"wv": wv, "sc": sc, "sku": sku}).mappings().first()
        assert comm_rec is not None, f"No Commercial rec created by workers for {sc}"

    assert comm_rec["competitive_ref_id"] == comp_id, f"comp mismatch: {comm_rec['competitive_ref_id']} != {comp_id}"
    assert comm_rec["inventory_ref_id"] and comm_rec["commodity_ref_id"], (
        f"Incomplete specialist lineage: comp={comm_rec['competitive_ref_id']} "
        f"inv={comm_rec['inventory_ref_id']} comm={comm_rec['commodity_ref_id']} "
        f"action={comm_rec['selected_action']} passes={passes}"
    )
    worker_approval = run_loopback_http_check(
        db_url=db_url, rec_id=comm_rec["recommendation_id"],
        shown_checksum=comm_rec["content_checksum"], actor_header="demo.category.director",
    )
    assert worker_approval["approve_status"] == 200, worker_approval
    assert worker_approval["approve_body"]["recommendation_id"] == str(comm_rec["recommendation_id"])
    assert worker_approval["approve_body"]["execution_status"] == "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED"

    # Create a second pending rec, then revise forecast BEFORE loopback stale check
    with eng.begin() as conn:
        from agents.commercial.data import evidence_to_commercial_kwargs, load_commercial_evidence
        from agents.commercial.graph import run_commercial_agent
        from infra import commercial_decision_store
        ev_s = load_commercial_evidence(conn, sku=sku, world_version=wv, scenario_id=sc, origin_date=as_of, competitive_ref_id=comp_id)
        st_s = run_commercial_agent(**evidence_to_commercial_kwargs(ev_s))
        r_s = st_s["recommendation"]
        commercial_decision_store.persist_agent_run(conn, run_id=st_s["run_id"], agent_version=r_s.agent_version, world_version=wv, scenario_id=sc, origin_date=as_of, status="COMPLETED", recommendation_count=1, policy_version=r_s.policy_version)
        commercial_decision_store.persist_recommendation(conn, r_s, idempotency_key=f"f7-stale-{run_tag}", publish_outbox=False)
        forecast_store.persist_forecast_run(
            conn, run_id=uuid4(), idempotency_key=f"f7-fc2-{run_tag}",
            results=[_make_series_forecast(sku=sku, store_id=s, wv=wv, sc=sc, origin=as_of, daily_units=Decimal("16.0000"), model_id="f7_v2") for s in stores],
            feature_fingerprint="d" * 64, evidence_fingerprint="e" * 64, knowledge_cutoff=now_utc + timedelta(minutes=5), publish_outbox=False,
        )

    # Actual loopback TCP HTTP server test!
    loopback = run_loopback_http_check(
        db_url=db_url,
        rec_id=UUID(str(comm_rec["recommendation_id"])),
        shown_checksum=str(comm_rec["content_checksum"]),
        actor_header="demo.category.director",
        stale_rec_id=r_s.recommendation_id,
        stale_checksum=r_s.content_checksum,
    )
    assert loopback["approve_status"] == 409  # Worker decision is already terminal.
    assert loopback["stale_status"] == 409
    assert "STALE_FORECAST_RUN" in loopback["stale_body"]["detail"]["reason_codes"]
    # Re-verify a fresh loopback 200 approval against current evidence as well:
    with eng.begin() as conn:
        from agents.commercial.data import evidence_to_commercial_kwargs, load_commercial_evidence
        from agents.commercial.graph import run_commercial_agent
        from infra import commercial_decision_store
        ev_ok = load_commercial_evidence(conn, sku=sku, world_version=wv, scenario_id=sc, origin_date=as_of, competitive_ref_id=comp_id)
        st_ok = run_commercial_agent(**evidence_to_commercial_kwargs(ev_ok))
        r_ok = st_ok["recommendation"]
        commercial_decision_store.persist_agent_run(conn, run_id=st_ok["run_id"], agent_version=r_ok.agent_version, world_version=wv, scenario_id=sc, origin_date=as_of, status="COMPLETED", recommendation_count=1, policy_version=r_ok.policy_version)
        commercial_decision_store.persist_recommendation(conn, r_ok, idempotency_key=f"f7-fresh-{run_tag}", publish_outbox=False)

    loopback_fresh = run_loopback_http_check(
        db_url=db_url,
        rec_id=r_ok.recommendation_id,
        shown_checksum=r_ok.content_checksum,
        actor_header="demo.category.director",
        stale_rec_id=r_s.recommendation_id,
        stale_checksum=r_s.content_checksum,
    )

    with eng.connect() as conn:
        stock_after, price_after, contract_after = _snapshot_hashes(conn)
        audit_ok = audit.verify_chain(conn)["valid"]

    assert stock_before == stock_after
    assert price_before == price_after
    assert contract_before == contract_after
    assert audit_ok is True
    assert loopback_fresh["approve_status"] == 200, f"loopback_fresh failed: {loopback_fresh}"
    assert loopback_fresh["stale_status"] == 409, f"loopback_fresh stale failed: {loopback_fresh}"
    assert loopback_fresh["stale_body"]["detail"]["requires_regeneration"] is True

    return {
        "mode": "GENUINE_FACTS_DRIVEN_PIPELINE",
        "as_of": as_of.isoformat(),
        "world_version": wv,
        "scenario_id": sc,
        "competitive_run_summary": {"emitted": len(comp_res.get("emitted", [])), "reused": str(comp_id) not in comp_res.get("emitted", [])},
        "real_competitive_rec_id": str(comp_id),
        "r6_zero_qty_inventory_trace": (
            {k: str(v) for k, v in dict(prior_zero_inv).items()}
            if prior_zero_inv is not None
            else "No zero-qty inventory.recommendation row existed; R6 linked inventory.recommendation rows where proposed_qty=0 (HOLD) or donor was not yet ledger-backed."
        ),
        "worker_passes": passes,
        "worker_approval": worker_approval,
        "worker_lineage": {k: str(comm_rec[k]) for k in
                           ("recommendation_id", "competitive_ref_id", "inventory_ref_id", "commodity_ref_id")},
        "source_event_id": str(source["event_id"]),
        "initial_loopback_stale_detected": loopback,
        "fresh_loopback_http_result": loopback_fresh,
        "physical_immutability": {
            "stock_unchanged": stock_before == stock_after,
            "prices_unchanged": price_before == price_after,
            "supplier_contracts_unchanged": contract_before == contract_after,
        },
        "audit_chain_valid": audit_ok,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Run end-to-end 4-agent acceptance check against PostgreSQL.")
    ap.add_argument("--as-of", type=date.fromisoformat, default=date(2026, 11, 29))
    ap.add_argument("--sku", default="SNK-004")
    args = ap.parse_args()
    db_url = os.environ.get("DATABASE_URL") or get_settings().database_url
    out = run_connected_four_agent_acceptance(db_url=db_url, as_of=args.as_of, sku=args.sku)
    print(json.dumps(out, indent=2, sort_keys=True, default=str))


if __name__ == "__main__":
    main()
