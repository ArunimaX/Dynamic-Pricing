"""PostgreSQL integration tests for Phase 2C-1 read-only demand dataset extraction."""
from datetime import date

import pytest
from sqlalchemy import text

from contracts.demand import DemandEvidenceOrigin, ObservationQuality
from engines.demand_features import build_feature_frame, load_feature_spec
from engines.demand_observations import build_daily_panel
from engines.demand_validation import validate_observations
from infra.db import get_engine
from infra.demand_store import extract_reference_demand_rows

pytestmark = pytest.mark.integration


def test_reference_extraction_grain_reconciliation_and_no_side_effects(seeded_db):
    eng = get_engine(seeded_db)
    count_tables = (
        "core.product", "facts.sales_daily", "facts.stock_snapshot",
        "recs.recommendation", "decisions.approval", "audit.log", "events.outbox",
    )
    with eng.connect() as conn:
        before = {t: conn.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar_one() for t in count_tables}
        sql_sales = int(conn.execute(text("SELECT SUM(units) FROM facts.sales_daily")).scalar_one())

    rows, wv, as_of = extract_reference_demand_rows(eng, as_of_date=date(2026, 11, 29))
    assert wv == "w1-44d77103e6"
    assert as_of == date(2026, 11, 29)
    assert len(rows) == 3360  # 20 products x 3 stores x 56 days (no join multiplication!)
    assert sum(int(r["units_sold"]) for r in rows) == sql_sales == 67745

    obs, errs = build_daily_panel(
        rows, world_version=wv, evidence_origin=DemandEvidenceOrigin.SYNTHETIC_OBSERVATION
    )
    assert errs == []
    rep = validate_observations(obs)
    assert rep.is_valid is True
    assert rep.series_count == 60
    assert rep.total_observations == 3360

    feat = build_feature_frame(obs, spec=load_feature_spec(), horizon_days=1, origin_cutoff=as_of)
    assert len(feat) == 3360

    with eng.connect() as conn:
        after = {t: conn.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar_one() for t in count_tables}
    assert after == before


def test_cutoff_world_version_filter_and_empty_range(seeded_db):
    eng = get_engine(seeded_db)
    cutoff = date(2026, 10, 20)
    rows, wv, as_of = extract_reference_demand_rows(eng, as_of_date=cutoff)
    assert wv == "w1-44d77103e6"
    assert as_of == cutoff
    assert rows and all(r["business_date"] <= cutoff for r in rows)

    empty_wv_rows, returned_wv, _ = extract_reference_demand_rows(eng, world_version="nonexistent-world")
    assert empty_wv_rows == []
    assert returned_wv == "nonexistent-world"

    empty_date_rows, _, _ = extract_reference_demand_rows(eng, as_of_date=date(2020, 1, 1))
    assert empty_date_rows == []


def test_missing_stock_and_competitor_unit_price_aggregation(seeded_db):
    eng = get_engine(seeded_db)
    target_date = date(2026, 11, 29)
    with eng.begin() as conn:
        original_row = conn.execute(text(
            "SELECT sku, store_id, snapshot_date, on_hand, source, world_version "
            "FROM facts.stock_snapshot "
            "WHERE sku = 'OIL-001' AND store_id = 'ST-N01' AND snapshot_date = :d"
        ), {"d": target_date}).mappings().one()
        count_before = int(conn.execute(text("SELECT COUNT(*) FROM facts.stock_snapshot")).scalar_one())
        assert count_before == 3360
        conn.execute(text(
            "DELETE FROM facts.stock_snapshot "
            "WHERE sku = 'OIL-001' AND store_id = 'ST-N01' AND snapshot_date = :d"
        ), {"d": target_date})

    try:
        rows, wv, _ = extract_reference_demand_rows(eng, as_of_date=target_date, world_version="w1-44d77103e6")
        assert len(rows) == 3360  # still 1 row per (sku, store_id, date) despite multiple competitors
        obs, errs = build_daily_panel(rows, world_version=wv)
        assert errs == []
        target = [o for o in obs if o.sku == "OIL-001" and o.store_id == "ST-N01" and o.business_date == target_date][0]
        assert target.quality == ObservationQuality.MISSING_STOCK
        assert target.closing_stock_units is None
    finally:
        with eng.begin() as conn:
            conn.execute(text(
                "INSERT INTO facts.stock_snapshot (sku, store_id, snapshot_date, on_hand, source, world_version) "
                "VALUES (:sku, :store_id, :snapshot_date, :on_hand, :source, :world_version) "
                "ON CONFLICT (sku, store_id, snapshot_date) DO NOTHING"
            ), dict(original_row))
        with eng.connect() as conn:
            assert int(conn.execute(text("SELECT COUNT(*) FROM facts.stock_snapshot")).scalar_one()) == count_before


def test_repeatable_read_isolation_across_concurrent_update(seeded_db):
    eng = get_engine(seeded_db)
    target_date = date(2026, 11, 29)
    with eng.connect() as conn:
        original_units = int(conn.execute(text(
            "SELECT units FROM facts.sales_daily "
            "WHERE sku = 'OIL-001' AND store_id = 'ST-N01' AND sales_date = :d"
        ), {"d": target_date}).scalar_one())

    try:
        with eng.connect().execution_options(isolation_level="REPEATABLE READ") as reader:
            before_val = reader.execute(text(
                "SELECT units FROM facts.sales_daily "
                "WHERE sku = 'OIL-001' AND store_id = 'ST-N01' AND sales_date = :d"
            ), {"d": target_date}).scalar_one()

            with eng.begin() as writer:
                writer.execute(text(
                    "UPDATE facts.sales_daily SET units = units + 7 "
                    "WHERE sku = 'OIL-001' AND store_id = 'ST-N01' AND sales_date = :d"
                ), {"d": target_date})

            # Reader's REPEATABLE READ snapshot MUST still see before_val
            still_before = reader.execute(text(
                "SELECT units FROM facts.sales_daily "
                "WHERE sku = 'OIL-001' AND store_id = 'ST-N01' AND sales_date = :d"
            ), {"d": target_date}).scalar_one()
            assert still_before == before_val

        # A fresh extraction sees the committed update
        fresh_rows, _, _ = extract_reference_demand_rows(eng, as_of_date=target_date)
        updated = [r for r in fresh_rows if r["sku"] == "OIL-001" and r["store_id"] == "ST-N01" and r["business_date"] == target_date][0]
        assert int(updated["units_sold"]) == int(before_val) + 7
    finally:
        with eng.begin() as conn:
            conn.execute(text(
                "UPDATE facts.sales_daily SET units = :u "
                "WHERE sku = 'OIL-001' AND store_id = 'ST-N01' AND sales_date = :d"
            ), {"u": original_units, "d": target_date})
        with eng.connect() as conn:
            assert int(conn.execute(text(
                "SELECT units FROM facts.sales_daily "
                "WHERE sku = 'OIL-001' AND store_id = 'ST-N01' AND sales_date = :d"
            ), {"d": target_date}).scalar_one()) == original_units
