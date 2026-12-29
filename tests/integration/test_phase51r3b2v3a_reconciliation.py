"""Phase 5.1-R3B.2V3-A permanent regression tests: independent business reconciliation detects missing/tampered evidence."""
from __future__ import annotations

from infra.settings import get_settings
from scripts.verify_business_reconciliation import run_reconciliation


def test_v3a_reconciliation_detects_empty_or_incomplete_database():
    """Negative test: running independent reconciliation against a non-populated test DB MUST fail cleanly."""
    res = run_reconciliation(get_settings().database_url, label="negative_incomplete")
    assert res["all_passed"] is False
    assert res["failed"] > 0
    failed_ids = {a["case_id"] for a in res["assertions"] if a["status"] == "FAIL"}
    assert "COMP-02" in failed_ids or "INV-01" in failed_ids or "FC-01" in failed_ids
