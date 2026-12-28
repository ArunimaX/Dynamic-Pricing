"""Unit tests for scripts.evaluate_frozen_holdout (Phase 4-V0)."""
from __future__ import annotations

from pathlib import Path
import numpy as np
import pytest

from scripts.evaluate_frozen_holdout import (
    DEFAULT_CONFIG_PATH,
    REQUIRED_PANEL_COLUMNS,
    load_and_validate_protocol,
    paired_store_cluster_bootstrap,
    validate_schema_adapter,
)


def test_frozen_protocol_validates_and_matches_hashes() -> None:
    cfg = load_and_validate_protocol(DEFAULT_CONFIG_PATH, Path("."))
    assert cfg["real_holdout_evaluation_enabled"] is False
    assert cfg["is_production_eligible"] is False
    assert len(cfg["candidates"]) == 7


def test_schema_adapter_accepts_valid_and_rejects_defects() -> None:
    ok = validate_schema_adapter(
        REQUIRED_PANEL_COLUMNS,
        duplicate_key_count=0,
        has_non_finite=False,
        dates_sorted_contiguous=True,
        unseen_entity_count=3,
    )
    assert ok["schema_valid"] is True
    assert ok["unseen_entity_count"] == 3

    with pytest.raises(ValueError, match="UNSUPPORTED_SCHEMA_MISSING_COLUMNS"):
        validate_schema_adapter(REQUIRED_PANEL_COLUMNS - {"dt"}, duplicate_key_count=0, has_non_finite=False, dates_sorted_contiguous=True)
    with pytest.raises(ValueError, match="DUPLICATE_COMPOSITE_KEYS"):
        validate_schema_adapter(REQUIRED_PANEL_COLUMNS, duplicate_key_count=1, has_non_finite=False, dates_sorted_contiguous=True)
    with pytest.raises(ValueError, match="NON_FINITE_VALUES_IN_PANEL"):
        validate_schema_adapter(REQUIRED_PANEL_COLUMNS, duplicate_key_count=0, has_non_finite=True, dates_sorted_contiguous=True)
    with pytest.raises(ValueError, match="NON_CONTIGUOUS_CALENDAR"):
        validate_schema_adapter(REQUIRED_PANEL_COLUMNS, duplicate_key_count=0, has_non_finite=False, dates_sorted_contiguous=False)


def test_store_cluster_bootstrap_is_deterministic_and_bounded() -> None:
    rng = np.random.default_rng(7)
    stores = np.repeat(np.arange(20), 5)
    act = rng.uniform(1.0, 5.0, size=100)
    ref_ae = act * 0.40
    cand_ae = act * 0.38
    r1 = paired_store_cluster_bootstrap(cand_ae, ref_ae, act, stores, n_boot=200, seed=42)
    r2 = paired_store_cluster_bootstrap(cand_ae, ref_ae, act, stores, n_boot=200, seed=42)
    assert r1 == r2
    assert r1["n_store_clusters"] == 20
    assert r1["obs_delta_cand_minus_ref"] < 0.0
    assert r1["ci95_low"] <= r1["obs_delta_cand_minus_ref"] <= r1["ci95_high"]
    assert r1["interpretation"] == "empirical_resampling_frequency_not_posterior_probability"
