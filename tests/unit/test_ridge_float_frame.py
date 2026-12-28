"""Regression for homogeneous float64 frames under pandas copy-on-write."""
import numpy as np
import pandas as pd
import pytest

from engines.forecasting.regression import RidgeModelArtifact, fit_ridge, predict_ridge


def test_float_frames_have_private_writable_work_arrays():
    train = pd.DataFrame({"lag_1": [2., 3., np.nan, 7.], "lag_7": [1., 2., 3., 6.]})
    original = train.copy(deep=True)
    model = fit_ridge(train, np.array([3., 4., 5., 8.]), strict_columns=True)
    pd.testing.assert_frame_equal(train, original)
    assert model.medians[model.feature_names.index("lag_1")] == 3.
    test = pd.DataFrame({"lag_1": [np.nan, 3.], "lag_7": [4., 4.]})
    before = test.copy(deep=True)
    clipped, raw = predict_ridge(model, test)
    assert np.isfinite(raw).all() and (clipped >= 0).all()
    np.testing.assert_allclose(raw[0], raw[1])
    pd.testing.assert_frame_equal(test, before)


def test_ridge_constant_feature_roundtrip_repeatability_and_allowlist():
    train = pd.DataFrame({
        "lag_1": [1., 2., np.nan, 4., 5.],
        "lag_7": [5., 5., 5., 5., 5.],  # zero-variance
    })
    y = np.array([2., 3., 4., 5., 6.], dtype=np.float64)
    train_before = train.copy(deep=True)

    model = fit_ridge(train, y, alpha=10.0, strict_columns=True)
    pd.testing.assert_frame_equal(train, train_before)
    assert model.medians[model.feature_names.index("lag_1")] == 3.0
    assert model.stds[model.feature_names.index("lag_7")] == 0.0
    assert np.isfinite(model.coef).all()

    test = pd.DataFrame({"lag_1": [np.nan, 3.0, 100.0], "lag_7": [np.nan, 5.0, 5.0]})
    test_before = test.copy(deep=True)
    c1, r1 = predict_ridge(model, test)
    c2, r2 = predict_ridge(RidgeModelArtifact.from_dict(model.to_dict()), test)
    pd.testing.assert_frame_equal(test, test_before)
    assert np.isfinite(r1).all() and (c1 >= 0.0).all()
    np.testing.assert_allclose(r1[0], r1[1])  # training-only median=3.0 used
    np.testing.assert_allclose(c1, c2)
    np.testing.assert_allclose(r1, r2)

    bad = train.copy(deep=True)
    bad["hidden_latent_demand"] = [1., 2., 3., 4., 5.]
    with pytest.raises(ValueError, match="unapproved"):
        fit_ridge(bad, y, strict_columns=True)
