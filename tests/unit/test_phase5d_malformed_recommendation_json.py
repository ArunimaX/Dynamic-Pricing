"""Regression tests for Phase 5D: defensive validation of recommendation JSONB containers."""
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from api import repo


def _base_detail(**overrides):
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    detail = {
        "id": str(uuid4()),
        "cycle_id": str(uuid4()),
        "agent": "competitive",
        "action_type": "COMPETITIVE_RESPONSE",
        "scope_key": "sku=SNK-004|competitor=DISC",
        "scope": {
            "sku": "SNK-004",
            "category": "snacks",
            "competitor_id": "DISC",
            "name": "Milk Chocolate Bar 100g",
            "is_kvi": True,
        },
        "proposal": {
            "recommended_option": "HOLD",
            "current_price": "0.99",
            "new_price": "0.99",
            "unit_cost": "0.70",
            "options": [
                {"name": "HOLD", "new_price": "0.99", "margin_pct": "29.29", "passes_guardrails": True},
            ],
        },
        "evidence": [{"kind": "signal", "ref": "test:signal", "note": None}],
        "constraints_checked": [
            {"rule_id": "HOLD:MARGIN_FLOOR", "passed": True, "detail": "ok"},
            {"rule_id": "HOLD:MAX_PRICE_STEP", "passed": True, "detail": "ok"},
        ],
        "model_versions": ["comp@1.0.0"],
        "as_of_date": "2026-11-29",
        "status": "PENDING",
        "expires_at": "2026-12-29T12:00:00+00:00",
        "is_expired": False,
        "policy_sha256": "1" * 64,
        "data_fingerprint": "2" * 64,
        "content_checksum": "3" * 64,
        "recommendation_evidence_fingerprint": "4" * 64,
        "invalidated_at": None,
        "invalidation_reason": None,
        "decision": None,
    }
    detail.update(overrides)
    return detail, now


def _make_mock_conn():
    conn = MagicMock()
    conn.execute.return_value.mappings.return_value.first.return_value = None
    conn.execute.return_value.mappings.return_value.all.return_value = []
    return conn


def _eval(detail, now):
    conn = _make_mock_conn()
    with patch("api.repo._open_revision_conflict", return_value=None):
        return repo.evaluate_approvability(conn, detail, now, include_overlap=False)


def test_valid_canonical_json_arrays_no_malformed_codes():
    detail, now = _base_detail()
    meta = _eval(detail, now)
    for code in (
        "MALFORMED_OPTIONS",
        "MALFORMED_CONSTRAINT_CHECKS",
        "MALFORMED_EVIDENCE",
        "MALFORMED_MODEL_VERSIONS",
    ):
        assert code not in meta["reason_codes"]


def test_malformed_constraints_checked_dict_fails_closed():
    detail, now = _base_detail(constraints_checked={"margin_ok": True})
    meta = _eval(detail, now)
    assert meta["approvable"] is False
    assert "MALFORMED_CONSTRAINT_CHECKS" in meta["reason_codes"]


def test_malformed_evidence_dict_fails_closed():
    detail, now = _base_detail(evidence={"source": "r6-acceptance"})
    meta = _eval(detail, now)
    assert meta["approvable"] is False
    assert "MALFORMED_EVIDENCE" in meta["reason_codes"]


def test_malformed_model_versions_dict_fails_closed():
    detail, now = _base_detail(model_versions={"engine": "comp@1.0.0"})
    meta = _eval(detail, now)
    assert meta["approvable"] is False
    assert "MALFORMED_MODEL_VERSIONS" in meta["reason_codes"]


@pytest.mark.parametrize("bad_options", [{"HOLD": "0.99"}, ["not-a-dict"]])
def test_malformed_options_fails_closed(bad_options):
    detail, now = _base_detail()
    detail["proposal"] = {**detail["proposal"], "options": bad_options}
    meta = _eval(detail, now)
    assert meta["approvable"] is False
    assert "MALFORMED_OPTIONS" in meta["reason_codes"]


def test_decide_rejects_approval_when_constraints_or_evidence_malformed():
    detail, now = _base_detail(
        constraints_checked={"margin_ok": True},
        evidence={"source": "r6-acceptance"},
        model_versions={"engine": "comp@1.0.0"},
        shown_checksum="a" * 64,
    )
    rec_id = detail["id"]
    engine = MagicMock()
    conn = MagicMock()
    engine.begin.return_value.__enter__.return_value = conn
    meta_row = MagicMock()
    meta_row.mappings.return_value.first.return_value = {"sku": "SNK-004", "category": "snacks"}
    empty_row = MagicMock()
    empty_row.mappings.return_value.first.return_value = None
    empty_row.mappings.return_value.all.return_value = []
    calls = {"n": 0}

    def _exec(*_args, **_kwargs):
        calls["n"] += 1
        return meta_row if calls["n"] == 1 else empty_row

    conn.execute.side_effect = _exec

    with (
        patch("api.repo._lock_sku"),
        patch("api.repo.clock.business_now", return_value=now),
        patch("api.repo._detail", return_value=detail),
        patch("api.repo._open_revision_conflict", return_value=None),
    ):
        with pytest.raises(repo.Conflict) as exc_info:
            repo.decide(
                engine,
                rec_id,
                "APPROVED",
                "simulated:demo.pricing.manager",
                "Attempting approval on malformed record",
                "a" * 64,
                acknowledge_unvalidated_assumptions=True,
            )
    codes = set(exc_info.value.reason_codes)
    assert "MALFORMED_CONSTRAINT_CHECKS" in codes
    assert "MALFORMED_EVIDENCE" in codes
    assert "MALFORMED_MODEL_VERSIONS" in codes


def test_sparse_canonical_hold_evaluates_without_exception():
    detail, now = _base_detail(
        scope={"sku": "SNK-004", "location_scope": "NATIONAL"},
        proposal={"recommended_option": "HOLD", "new_price": "0.99"},
        evidence=[],
        constraints_checked=[],
        model_versions=["comp@1.0.0"],
    )
    meta = _eval(detail, now)
    assert isinstance(meta["approvable"], bool)
    for code in (
        "MALFORMED_OPTIONS",
        "MALFORMED_CONSTRAINT_CHECKS",
        "MALFORMED_EVIDENCE",
        "MALFORMED_MODEL_VERSIONS",
    ):
        assert code not in meta["reason_codes"]


def test_acceptance_script_uses_canonical_json_lists():
    src = Path(__file__).resolve().parents[2] / "scripts" / "run_four_agent_acceptance.py"
    text = src.read_text(encoding="utf-8")
    assert '"ev": json.dumps([{"kind": "signal"' in text
    assert '"cc": json.dumps([{"rule_id": "MATCH:MARGIN_FLOOR"' in text
    assert '"mv": json.dumps(["comp@1.0.0"])' in text
    assert '"ev": json.dumps({"source": "r6-acceptance"})' not in text
    assert '"cc": json.dumps({"margin_ok": True})' not in text
    assert '"mv": json.dumps({"engine": "comp@1.0.0"})' not in text
