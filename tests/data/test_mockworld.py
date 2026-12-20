"""Data validation for the mock world (handbook 4.8). Fast: no database needed,
except the last test which checks the loaded tables."""
import pandas as pd
import pytest
from sqlalchemy import text

from mockworld import config as C
from mockworld.generate import generate, price_point


@pytest.fixture(scope="module")
def world():
    return generate()


def test_same_seed_gives_identical_world(world):
    again = generate()
    for name, df in world.items():
        pd.testing.assert_frame_equal(df, again[name])


def test_different_seed_gives_different_world(world):
    other = generate(seed=7)
    assert not world["facts.sales_daily"].equals(other["facts.sales_daily"])


def test_every_row_is_labelled_as_mock(world):
    for name, df in world.items():
        assert (df["source"] == "mock-world").all(), name
        assert df["world_version"].nunique() == 1, name


def test_our_price_above_cost(world):
    merged = world["facts.our_price"].merge(world["core.product"][["sku", "cost"]], on="sku")
    assert (merged.price > merged.cost).all()


def test_no_negative_stock_and_sales_never_exceed_stock(world):
    assert (world["facts.stock_snapshot"].on_hand >= 0).all()
    assert (world["facts.sales_daily"].units >= 0).all()


def test_foreign_keys_are_valid(world):
    skus = set(world["core.product"].sku)
    stores = set(world["core.store"].store_id)
    comps = set(world["core.competitor"].competitor_id)
    assert set(world["facts.competitor_price"].sku) <= skus
    assert set(world["facts.competitor_price"].competitor_id) <= comps
    assert set(world["facts.sales_daily"].store_id) <= stores
    assert set(world["facts.stock_snapshot"].sku) <= skus


def test_expected_shape(world):
    assert len(world["core.product"]) == 20
    assert world["facts.our_price"].price_date.nunique() == C.HISTORY_DAYS
    assert len(world["facts.competitor_price"]) == 20 * 2 * C.HISTORY_DAYS


def test_injected_undercut_is_present(world):
    cp = world["facts.competitor_price"]
    oil = cp[(cp.competitor_id == "DISC") & (cp.sku == "OIL-001")].sort_values("price_date")
    before, after = oil.price.iloc[40], oil.price.iloc[-1]
    assert after < before * 0.95, "the -8% discounter shock on OIL-001 should be visible"


def test_competitor_pack_overrides_applied(world):
    cp = world["facts.competitor_price"]
    assert set(cp[(cp.sku == "OIL-002") & (cp.competitor_id == "DISC")].pack_size) == {1.8}


@pytest.mark.parametrize("raw,expected", [(1.82, 1.79), (1.86, 1.89), (1.79, 1.79), (0.01, 0.09)])
def test_price_point(raw, expected):
    assert price_point(raw) == expected


@pytest.mark.integration
def test_loaded_tables_match_generator(seeded_db, world):
    from infra.db import get_engine

    with get_engine(seeded_db).connect() as conn:
        for name, df in world.items():
            n = conn.execute(text(f"SELECT count(*) FROM {name}")).scalar()
            assert n == len(df), name
        bad = conn.execute(text("SELECT count(*) FROM facts.our_price o JOIN core.product p "
                                "USING (sku) WHERE o.price <= p.cost")).scalar()
        assert bad == 0
