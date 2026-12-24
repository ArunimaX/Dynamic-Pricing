"""Unit tests for the independent 730-day synthetic demand evaluation world."""
from datetime import date

import pandas as pd

from contracts.demand import ObservationQuality
from engines.demand_features import build_feature_frame
from engines.demand_observations import build_daily_panel
from mockworld.demand_evaluation import generate_evaluation_world


def test_evaluation_world_shape_determinism_and_truth_isolation():
    obs1, truth1, wv1 = generate_evaluation_world(seed=42, days=730)
    obs2, truth2, wv2 = generate_evaluation_world(seed=42, days=730)
    assert wv1 == wv2
    assert len(obs1) == 43800  # 20 products x 3 stores x 730 days
    assert len(truth1) == 43800
    assert obs1[:20] == obs2[:20]
    assert truth1.equals(truth2)

    # Different seed produces distinct world
    obs_other, _, wv_other = generate_evaluation_world(seed=99, days=30)
    assert wv_other != wv1
    assert len(obs_other) == 1800

    # Operational features NEVER depend on hidden truth (even when truth is mutated or discarded!)
    mini_obs, mini_truth, mini_wv = generate_evaluation_world(seed=7, days=40)
    panel, errs = build_daily_panel(mini_obs, world_version=mini_wv)
    assert errs == []
    feat_without_truth = build_feature_frame(panel, horizon_days=1)
    assert "latent_demand_units" not in feat_without_truth.columns
    assert "true_elasticity" not in feat_without_truth.columns
    assert "lost_demand_units" not in feat_without_truth.columns
    assert len(feat_without_truth) == len(mini_obs)
    assert mini_truth["observed_sales_units"].sum() <= mini_truth["latent_demand_units"].sum()


def test_conservation_and_stockout_confusion_matrix_seed_42():
    obs_raw, truth, wv = generate_evaluation_world(seed=42, days=730)
    assert (truth["latent_demand_units"] == truth["observed_sales_units"] + truth["lost_demand_units"]).all()
    panel, errs = build_daily_panel(obs_raw, world_version=wv)
    assert errs == []
    obs_df = pd.DataFrame([
        {"sku": o.sku, "store_id": o.store_id, "business_date": o.business_date, "quality": o.quality.value}
        for o in panel
    ])
    merged = obs_df.merge(truth, on=["sku", "store_id", "business_date"], how="inner")
    pred_cens = merged["quality"].isin([
        ObservationQuality.POTENTIALLY_CENSORED.value,
        ObservationQuality.ZERO_STOCK.value,
    ])
    true_cens = merged["true_censored"].astype(bool)
    assert int((pred_cens & true_cens).sum()) == 516
    assert int((pred_cens & ~true_cens).sum()) == 31
    assert int((~pred_cens & true_cens).sum()) == 0
    assert int((~pred_cens & ~true_cens).sum()) == 43253


def test_multiseed_distinct_and_conserved():
    totals = []
    for seed in (42, 7, 123):
        obs_r, truth_r, _ = generate_evaluation_world(seed=seed, days=90)
        assert len(obs_r) == len(truth_r) == 5400
        assert (truth_r["latent_demand_units"] == truth_r["observed_sales_units"] + truth_r["lost_demand_units"]).all()
        totals.append(int(truth_r["latent_demand_units"].sum()))
    assert len(set(totals)) == 3
