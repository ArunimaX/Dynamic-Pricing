"""Unit tests for Phase 1 Security Remediation Batch 5:
- SQL identifier & bind parameter validation in `infra/scoping.py` (Bandit B608 defense-in-depth).
- Static query construction in `infra/events/subscriptions.py`.
- `.gitleaksignore` hygiene ensuring strictly pinned commit fingerprints (no blanket allowlists).
"""
from __future__ import annotations

from pathlib import Path
import re
from unittest.mock import MagicMock

import pytest

from infra.events.subscriptions import list_subscriptions
from infra.scoping import (
    append_sql_category_clause,
    append_sql_commodity_category_clause,
    append_sql_sku_category_clause,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
FINGERPRINT_RE = re.compile(r"^[0-9a-f]{40}:[^\s*]+:[a-z0-9-]+:\d+$")


def test_sec008_scoping_rejects_unsafe_sql_identifiers_and_param_names() -> None:
    clauses: list[str] = []
    params: dict[str, object] = {}

    # Valid 1-part, 2-part (alias.column), and 3-part (schema.table.column) identifiers succeed
    assert append_sql_category_clause({"snacks"}, clauses, params, column="r.category") is True
    assert append_sql_sku_category_clause({"snacks"}, clauses, params, sku_expr="ir.sku") is True
    assert append_sql_sku_category_clause(
        {"snacks"}, clauses, params, sku_expr="forecasting.daily_forecast.sku"
    ) is True
    assert (
        append_sql_commodity_category_clause(
            {"snacks"}, clauses, params, commodity_expr="commodity.instrument.commodity_id"
        )
        is True
    )
    assert params["_allowed_cats"] == ["snacks"]
    assert len(clauses) == 4

    for bad_ident in (
        "sku; DROP TABLE audit.log--",
        "r.sku OR 1=1",
        "r.sku/*",
        "a.b.c.d",
        "123bad",
        "",
    ):
        with pytest.raises(ValueError):
            append_sql_category_clause({"snacks"}, [], {}, column=bad_ident)
        with pytest.raises(ValueError):
            append_sql_sku_category_clause({"snacks"}, [], {}, sku_expr=bad_ident)
        with pytest.raises(ValueError):
            append_sql_commodity_category_clause({"snacks"}, [], {}, commodity_expr=bad_ident)

    # Unqualified expressions still fail closed to prevent subquery column shadowing
    with pytest.raises(ValueError):
        append_sql_sku_category_clause({"snacks"}, [], {}, sku_expr="sku")
    with pytest.raises(ValueError):
        append_sql_commodity_category_clause({"snacks"}, [], {}, commodity_expr="commodity_id")

    for bad_param in ("_allowed; DROP TABLE", "bad-param", "1param", ""):
        with pytest.raises(ValueError):
            append_sql_category_clause({"snacks"}, [], {}, param_name=bad_param)
        with pytest.raises(ValueError):
            append_sql_sku_category_clause({"snacks"}, [], {}, sku_expr="r.sku", param_name=bad_param)
        with pytest.raises(ValueError):
            append_sql_commodity_category_clause(
                {"snacks"}, [], {}, commodity_expr="ci.commodity_id", param_name=bad_param
            )


def test_sec008_list_subscriptions_uses_static_sql_branches() -> None:
    conn = MagicMock()
    conn.execute.return_value.mappings.return_value.all.return_value = []

    list_subscriptions(conn, active_only=False)
    sql_all = str(conn.execute.call_args_list[-1].args[0])
    assert "WHERE is_active = true" not in sql_all

    list_subscriptions(conn, active_only=True)
    sql_active = str(conn.execute.call_args_list[-1].args[0])
    assert "WHERE is_active = true" in sql_active


def test_gitleaksignore_uses_only_exact_commit_fingerprints() -> None:
    ignore_path = REPO_ROOT / ".gitleaksignore"
    assert ignore_path.is_file()
    entries = [
        line.strip()
        for line in ignore_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert len(entries) > 0
    for entry in entries:
        assert "*" not in entry, f"Blanket wildcard not permitted in .gitleaksignore: {entry!r}"
        assert FINGERPRINT_RE.fullmatch(entry), f"Expected exact Gitleaks fingerprint, got {entry!r}"
