"""Unit tests for demand validation, canonical fingerprinting, and manifest determinism."""
from datetime import date, timedelta
from decimal import Decimal

import math

import pandas as pd
import pytest

from contracts.demand import DemandObservation, ObservationQuality
from engines.demand_features import build_feature_frame, load_feature_spec
from engines.demand_validation import (
    _canon,
    build_manifest,
    fingerprint_frame,
    fingerprint_observations,
    validate_observations,
)


def _sample(n: int = 10) -> list[DemandObservation]:
    d0 = date(2026, 1, 1)
    return [
        DemandObservation(
            sku="OIL-001", store_id="ST-N01", business_date=d0 + timedelta(days=i),
            observed_sales_units=i + 1, closing_stock_units=50,
            shelf_price=Decimal("1.79"), quality=ObservationQuality.OBSERVED_AVAILABLE,
            world_version="W1",
        )
        for i in range(n)
    ]


def test_shuffled_inputs_produce_identical_fingerprints_and_manifest():
    obs = _sample(12)
    rev = list(reversed(obs))
    spec = load_feature_spec()

    assert fingerprint_observations(obs) == fingerprint_observations(rev)
    f1 = build_feature_frame(obs, spec=spec)
    f2 = build_feature_frame(rev, spec=spec)
    assert fingerprint_frame(f1) == fingerprint_frame(f2)

    rep = validate_observations(obs)
    assert rep.is_valid is True and rep.eligible_count == 12
    m1 = build_manifest(
        dataset_id="ds-1", source_world_version="W1", dataset_type="REFERENCE",
        spec=spec, observations=obs, feature_frame=f1, report=rep, as_of_date=date(2026, 1, 12),
    )
    assert m1.output_fingerprint == fingerprint_frame(f2)

    # Mutating one observation changes source fingerprint
    obs_mod = list(obs)
    obs_mod[0] = obs_mod[0].model_copy(update={"observed_sales_units": 99})
    assert fingerprint_observations(obs_mod) != fingerprint_observations(obs)


def test_canonicalization_rejects_inf_normalizes_negative_zero_and_handles_na():
    assert _canon(-0.0) == 0.0
    assert _canon(float("nan")) is None
    assert _canon(pd.NA) is None
    with pytest.raises(ValueError, match="non-finite float"):
        _canon(float("inf"))
    with pytest.raises(ValueError, match="non-finite float"):
        _canon(float("-inf"))

    df_pos = pd.DataFrame({
        "world_version": ["W1"], "scenario_id": ["s"], "sku": ["A"],
        "store_id": ["S1"], "origin_date": [date(2026, 1, 1)], "x": [0.0],
    })
    df_neg = df_pos.copy()
    df_neg["x"] = [-0.0]
    assert fingerprint_frame(df_pos) == fingerprint_frame(df_neg)

    df_inf = df_pos.copy()
    df_inf["x"] = [math.inf]
    with pytest.raises(ValueError, match="non-finite float"):
        fingerprint_frame(df_inf)


def test_duplicate_keys_rejected_by_validation_and_fingerprinting():
    obs = _sample(3)
    rep = validate_observations(obs + [obs[0]])
    assert rep.is_valid is False
    assert any(e.startswith("DUPLICATE_OBSERVATION_KEY_COUNT:1") for e in rep.errors)

    df = build_feature_frame(obs)
    with pytest.raises(ValueError, match="duplicate keys"):
        fingerprint_frame(pd.concat([df, df.iloc[[0]]], ignore_index=True))
