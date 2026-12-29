"""Permanent integration tests for Phase 2A-M1:
- M1-01: Populated 008 -> 009 upgrade with append-only trigger enabled, rollback on injected failure,
  and post-upgrade immutability enforcement.
- M1-02: Legacy receipt provenance with null eta_revision_id and no initial planning revision.
"""
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import text

from contracts.inventory import (
    EvidenceOrigin,
    InboundEtaRevision,
    InboundReceiptLink,
    InboundShipment,
    InboundStatus,
    MovementType,
    StockMovement,
)
from db import migrate as migrate_mod
from engines.inventory import project_inbound_by_horizon
from infra.db import get_engine
from mockworld.load import load


def _seed_populated_008(db_url: str) -> dict:
    """Apply migrations 001..008 only, load mockworld, and populate shipment + receipt evidence."""
    eng = get_engine(db_url)
    mig_dir = Path(migrate_mod.MIGRATIONS_DIR)
    with eng.begin() as conn:
        for schema in migrate_mod.APP_SCHEMAS:
            conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        conn.execute(text("DROP TABLE IF EXISTS public.schema_migrations"))
        conn.execute(text(
            "CREATE TABLE public.schema_migrations ("
            " filename text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        ))
        raw = conn.connection.driver_connection
        for p in sorted(mig_dir.glob("*.sql")):
            if int(p.name.split("_", 1)[0]) > 8:
                continue
            raw.execute(p.read_text(encoding="utf-8"))
            conn.execute(text("INSERT INTO public.schema_migrations (filename) VALUES (:f)"), {"f": p.name})
    load(db_url)

    ids = {
        "sh1": uuid4(), "sh1_init": uuid4(), "sh1_rcpt1": uuid4(), "sh1_mv1": uuid4(),
        "sh2": uuid4(), "sh2_init": uuid4(), "sh2_rcpt1": uuid4(), "sh2_mv1": uuid4(),
    }
    with eng.begin() as conn:
        conn.execute(text("""
            INSERT INTO inventory.location (location_id, name, location_type, region, is_active, source, world_version, scenario_id)
            VALUES ('WH-M1', 'DC M1', 'WAREHOUSE', 'UK', true, 'synthetic', 'w1-m1', 'baseline')
        """))
        for idx, (sh, init, rcpt, mv, qty) in enumerate([
            (ids["sh1"], ids["sh1_init"], ids["sh1_rcpt1"], ids["sh1_mv1"], 40),
            (ids["sh2"], ids["sh2_init"], ids["sh2_rcpt1"], ids["sh2_mv1"], 25),
        ], start=1):
            conn.execute(text("""
                INSERT INTO inventory.inbound_shipment (
                    shipment_id, idempotency_key, sku, destination_location_id, ordered_qty,
                    expected_qty, received_qty, ordered_at, available_at, expected_arrival,
                    status, source_ref, source_system, world_version, scenario_id
                ) VALUES (
                    :sh, :key, 'SNK-004', 'WH-M1', 100,
                    100, :qty, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', '2026-12-10T00:00:00Z',
                    'PARTIALLY_RECEIVED', :ref, 'synthetic', 'w1-m1', 'baseline'
                )
            """), {"sh": sh, "key": f"sh-m1-{idx}", "qty": qty, "ref": f"po-m1-{idx}"})
            conn.execute(text("""
                INSERT INTO inventory.inbound_eta_revision (
                    revision_id, shipment_id, expected_arrival, expected_qty, received_qty,
                    status, effective_at, available_at, reason, source_ref, is_initial
                ) VALUES (
                    :rv, :sh, '2026-12-10T00:00:00Z', 100, 0,
                    'CONFIRMED', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', 'initial', :ref, true
                )
            """), {"rv": init, "sh": sh, "ref": f"po-m1-{idx}:init"})
            conn.execute(text("""
                INSERT INTO inventory.stock_movement (
                    movement_id, idempotency_key, sku, location_id, business_date,
                    event_time, available_at, movement_type, quantity, source_ref,
                    evidence_origin, source_system, world_version, scenario_id
                ) VALUES (
                    :mv, :key, 'SNK-004', 'WH-M1', '2026-12-05',
                    '2026-12-05T08:00:00Z', '2026-12-05T08:00:00Z', 'SUPPLIER_RECEIPT', :qty, :ref,
                    'SCENARIO_FIXTURE', 'synthetic', 'w1-m1', 'baseline'
                )
            """), {"mv": mv, "key": f"mv-m1-{idx}", "qty": qty, "ref": f"po-m1-{idx}"})
            conn.execute(text("""
                INSERT INTO inventory.inbound_eta_revision (
                    revision_id, shipment_id, expected_arrival, expected_qty, received_qty,
                    status, effective_at, available_at, reason, source_ref, is_initial
                ) VALUES (
                    :rv, :sh, '2026-12-10T00:00:00Z', 100, :qty,
                    'PARTIALLY_RECEIVED', '2026-12-05T08:00:00Z', '2026-12-05T08:00:00Z', 'receipt', :ref, false
                )
            """), {"rv": rcpt, "sh": sh, "qty": qty, "ref": f"po-m1-{idx}:rcpt"})
            conn.execute(text("""
                INSERT INTO inventory.inbound_receipt_link (shipment_id, movement_id, received_qty, eta_revision_id)
                VALUES (:sh, :mv, :qty, :rv)
            """), {"sh": sh, "mv": mv, "qty": qty, "rv": rcpt})
    return ids


def test_m1_01_populated_008_to_009_upgrade_and_immutability(test_db_url):
    ids = _seed_populated_008(test_db_url)
    eng = get_engine(test_db_url)

    # Trigger is enabled on 008 before upgrade
    with eng.connect() as conn:
        tgen = conn.execute(text("""
            SELECT tgenabled FROM pg_trigger
            WHERE tgrelid = 'inventory.inbound_eta_revision'::regclass
              AND tgname = 'trg_inv_eta_rev_append_only' AND NOT tgisinternal
        """)).scalar()
        assert tgen == "O"

    applied = migrate_mod.migrate(test_db_url)
    assert applied == ["009_inventory_planning_separation.sql", "010_event_outbox.sql", "011_event_projections.sql", "012_event_ordering_and_world_isolation.sql", "013_forecasting_and_inventory_intelligence.sql", "014_inventory_allocation_agent.sql", "015_inventory_planning_commitments.sql", "016_commercial_decision_agent.sql", "017_commodity_intelligence.sql", "018_commercial_evidence_snapshot.sql", "019_commercial_provenance_immutability.sql", "020_append_only_truncate_guards.sql", "021_promotion_optimization.sql", "022_promotion_full_immutability.sql", "023_promotion_portfolios.sql", "024_portfolio_request_fingerprint.sql", "025_portfolio_integrity_and_response_guards.sql", "026_fingerprint_versioning_and_provenance.sql", "027_exact_cost_and_fixture_isolation.sql", "028_recommendation_source_immutability.sql", "029_discovery_summary_and_immutability.sql", "030_promotion_evidence_scope_locks.sql", "031_store_and_cycle_scope_locks.sql"]

    # Re-running is idempotent
    assert migrate_mod.migrate(test_db_url) == []

    with eng.connect() as conn:
        # Trigger restored and enabled
        tgen_after = conn.execute(text("""
            SELECT tgenabled FROM pg_trigger
            WHERE tgrelid = 'inventory.inbound_eta_revision'::regclass
              AND tgname = 'trg_inv_eta_rev_append_only' AND NOT tgisinternal
        """)).scalar()
        assert tgen_after == "O"

        # Planning vs receipt classifications exact
        rows = {
            r[0]: (r[1], r[2])
            for r in conn.execute(text(
                "SELECT revision_id, revision_kind, received_qty FROM inventory.inbound_eta_revision"
            )).fetchall()
        }
        assert rows[ids["sh1_init"]] == ("PLANNING", 0)
        assert rows[ids["sh1_rcpt1"]] == ("RECEIPT", 40)
        assert rows[ids["sh2_init"]] == ("PLANNING", 0)
        assert rows[ids["sh2_rcpt1"]] == ("RECEIPT", 25)

        # Receipt links intact
        link_count = conn.execute(text("SELECT COUNT(*) FROM inventory.inbound_receipt_link")).scalar()
        assert link_count == 2

    # Post-upgrade UPDATE and DELETE must still be rejected by trg_inv_eta_rev_append_only
    with pytest.raises(Exception, match="append-only/immutable"):
        with eng.begin() as conn:
            conn.execute(text(
                "UPDATE inventory.inbound_eta_revision SET reason = 'tamper' WHERE revision_id = :rv"
            ), {"rv": ids["sh1_init"]})

    with pytest.raises(Exception, match="append-only/immutable"):
        with eng.begin() as conn:
            conn.execute(text(
                "DELETE FROM inventory.inbound_eta_revision WHERE revision_id = :rv"
            ), {"rv": ids["sh1_rcpt1"]})


def test_m1_01_injected_failure_rolls_back_atomically(test_db_url):
    _seed_populated_008(test_db_url)
    eng = get_engine(test_db_url)

    real_compat = migrate_mod._apply_009_with_append_only_compat

    def _boom(conn, sql_text):
        real_compat(conn, sql_text)
        raise RuntimeError("injected mid-migration failure")

    with patch.object(migrate_mod, "_apply_009_with_append_only_compat", side_effect=_boom):
        with pytest.raises(RuntimeError, match="injected mid-migration failure"):
            migrate_mod.migrate(test_db_url)

    # Full rollback: column absent, 009 not recorded, trigger still enabled
    with eng.connect() as conn:
        has_col = conn.execute(text("""
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'inventory'
                  AND table_name = 'inbound_eta_revision'
                  AND column_name = 'revision_kind'
            )
        """)).scalar()
        assert has_col is False
        has_009 = conn.execute(text(
            "SELECT EXISTS (SELECT 1 FROM public.schema_migrations WHERE filename = '009_inventory_planning_separation.sql')"
        )).scalar()
        assert has_009 is False
        tgen = conn.execute(text("""
            SELECT tgenabled FROM pg_trigger
            WHERE tgrelid = 'inventory.inbound_eta_revision'::regclass
              AND tgname = 'trg_inv_eta_rev_append_only' AND NOT tgisinternal
        """)).scalar()
        assert tgen == "O"

    # Retrying after failure succeeds cleanly
    assert migrate_mod.migrate(test_db_url) == ["009_inventory_planning_separation.sql", "010_event_outbox.sql", "011_event_projections.sql", "012_event_ordering_and_world_isolation.sql", "013_forecasting_and_inventory_intelligence.sql", "014_inventory_allocation_agent.sql", "015_inventory_planning_commitments.sql", "016_commercial_decision_agent.sql", "017_commodity_intelligence.sql", "018_commercial_evidence_snapshot.sql", "019_commercial_provenance_immutability.sql", "020_append_only_truncate_guards.sql", "021_promotion_optimization.sql", "022_promotion_full_immutability.sql", "023_promotion_portfolios.sql", "024_portfolio_request_fingerprint.sql", "025_portfolio_integrity_and_response_guards.sql", "026_fingerprint_versioning_and_provenance.sql", "027_exact_cost_and_fixture_isolation.sql", "028_recommendation_source_immutability.sql", "029_discovery_summary_and_immutability.sql", "030_promotion_evidence_scope_locks.sql", "031_store_and_cycle_scope_locks.sql"]


def test_m1_02_null_eta_link_without_initial_plan_is_quarantined():
    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    sh = InboundShipment(
        shipment_id=uuid4(),
        idempotency_key="sh-legacy-null-link",
        sku="SNK-004",
        destination_location_id="WH-01",
        ordered_qty=100,
        expected_qty=100,
        received_qty=70,
        ordered_at=t0,
        available_at=t0,
        expected_arrival=t0 + timedelta(days=9),
        status=InboundStatus.PARTIALLY_RECEIVED,
        source_ref="po-legacy",
        source_system="synthetic",
        world_version="w1-legacy",
        scenario_id="baseline",
    )
    # Non-initial legacy receipt row that inherited revision_kind='PLANNING' default
    ambig_rev = InboundEtaRevision(
        revision_id=uuid4(),
        shipment_id=sh.shipment_id,
        expected_arrival=t0 + timedelta(days=9),
        expected_qty=100,
        received_qty=70,
        status=InboundStatus.PARTIALLY_RECEIVED,
        effective_at=t0 + timedelta(days=4),
        available_at=t0 + timedelta(days=4),
        reason="legacy receipt",
        source_ref="po-legacy:rcpt",
        is_initial=False,
        revision_kind="PLANNING",
    )
    mv = StockMovement(
        movement_id=uuid4(),
        idempotency_key="mv-legacy-70",
        sku="SNK-004",
        location_id="WH-01",
        business_date=(t0 + timedelta(days=4)).date(),
        event_time=t0 + timedelta(days=4),
        available_at=t0 + timedelta(days=4),
        movement_type=MovementType.SUPPLIER_RECEIPT,
        quantity=70,
        source_ref="po-legacy",
        evidence_origin=EvidenceOrigin.SCENARIO_FIXTURE,
        source_system="synthetic",
        world_version="w1-legacy",
        scenario_id="baseline",
    )
    lk = InboundReceiptLink(
        shipment_id=sh.shipment_id,
        movement_id=mv.movement_id,
        received_qty=70,
        eta_revision_id=None,
    )
    totals, issues = project_inbound_by_horizon(
        [sh], [ambig_rev],
        sku="SNK-004", location_id="WH-01", scenario_id="baseline",
        business_cutoff=t0 + timedelta(days=5),
        knowledge_cutoff=t0 + timedelta(days=5),
        world_version="w1-legacy",
        receipt_links=[lk],
        movements=[mv],
    )
    assert totals == {"3d": 0, "7d": 0, "14d": 0}
    assert any(i.code == "LEGACY_AMBIGUOUS_RECEIPT_PROVENANCE" for i in issues)
