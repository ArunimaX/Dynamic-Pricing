"""Verify scripts/sensitivity.py reuses compute_node and matches the v1.1 baseline."""
from collections import Counter
from datetime import date

import pytest

from scripts.sensitivity import generate_report

pytestmark = pytest.mark.integration


def test_sensitivity_baseline_is_8_hold_2_match(seeded_db):
    as_of, results, md = generate_report(db_url=seeded_db, as_of=date(2026, 11, 29))
    baseline = results["baseline"]
    counts = Counter(baseline.values())
    assert as_of == date(2026, 11, 29)
    assert len(baseline) == 10
    assert counts["HOLD"] == 8
    assert counts["MATCH"] == 2
    assert counts.get("BEAT", 0) == 0

    # Halo = 0 drops all price cuts (2 MATCH -> HOLD)
    halo_sec = next(s for s in results["sections"] if "kvi_halo_margin_per_extra_unit_gbp" in s["title"])
    halo_zero = next(r for r in halo_sec["rows"] if r["value"] == 0.0)
    assert halo_zero["HOLD"] == 10 and halo_zero["MATCH"] == 0

    # Report records HOLD erosion sweep and OIL-006 pending decision
    assert "hold_weekly_erosion_pct" in md
    assert "OIL-006" in md and "4.85%" in md
