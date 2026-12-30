"""Shared Phase 7C category-level read authorization and BOLA/IDOR scoping helpers."""
from __future__ import annotations

from collections.abc import Callable
import re
from typing import Any

from fastapi import HTTPException
from sqlalchemy import Engine, text

from infra.auth import Principal, category_in_scope


def load_sku_categories(engine: Engine) -> dict[str, str]:
    """Load authoritative SKU -> category mapping from core.product."""
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT sku, category FROM core.product")).all()
    return {str(sku): str(cat) for sku, cat in rows if sku and cat}


def assert_category_readable(
    principal: Principal,
    category: str | None,
    resource_label: str = "resource",
) -> None:
    """Raise HTTP 404 when a resource's category is outside the principal's scope.

    Returning 404 avoids disclosing whether an out-of-scope resource identifier exists.
    """
    if principal.allowed_categories is None:
        return
    if not category_in_scope(principal, category):
        raise HTTPException(404, f"{resource_label} not found")


def filter_by_category(
    items: list[dict[str, Any]],
    principal: Principal,
    category_fn: Callable[[dict[str, Any]], str | None],
) -> list[dict[str, Any]]:
    if principal.allowed_categories is None:
        return items
    return [item for item in items if category_in_scope(principal, category_fn(item))]


_SAFE_SQL_IDENT_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){0,2}$"
)
_SAFE_PARAM_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _validate_sql_ident(ident: str, *, label: str, require_qualified: bool = False) -> str:
    if not isinstance(ident, str) or not _SAFE_SQL_IDENT_RE.fullmatch(ident):
        raise ValueError(f"Unsafe SQL identifier for {label}: {ident!r}")
    if require_qualified and "." not in ident:
        raise ValueError(
            f"{label} must be table-qualified to avoid subquery column shadowing, got {ident!r}"
        )
    return ident


def _validate_param_name(param_name: str) -> str:
    if not isinstance(param_name, str) or not _SAFE_PARAM_RE.fullmatch(param_name):
        raise ValueError(f"Unsafe SQL bind parameter name: {param_name!r}")
    return param_name


def append_sql_category_clause(
    allowed_categories: frozenset[str] | set[str] | None,
    clauses: list[str],
    params: dict[str, Any],
    *,
    column: str = "category",
    param_name: str = "_allowed_cats",
) -> bool:
    """Append a parameterized category predicate BEFORE SQL LIMIT/OFFSET.

    Returns False when `allowed_categories` is explicitly empty (fail closed).
    """
    if allowed_categories is None:
        return True
    if not allowed_categories:
        return False
    safe_col = _validate_sql_ident(column, label="column")
    safe_param = _validate_param_name(param_name)
    clauses.append(f"{safe_col} = ANY(:{safe_param})")
    params[safe_param] = sorted(allowed_categories)
    return True


def append_sql_sku_category_clause(
    allowed_categories: frozenset[str] | set[str] | None,
    clauses: list[str],
    params: dict[str, Any],
    *,
    sku_expr: str = "sku",
    param_name: str = "_allowed_cats",
) -> bool:
    """Append an EXISTS-based SKU -> core.product.category predicate BEFORE LIMIT/OFFSET.

    Using EXISTS avoids duplicate rows and preserves fail-closed semantics on empty scope
    or SKUs without a matching core.product record.
    """
    if allowed_categories is None:
        return True
    if not allowed_categories:
        return False
    safe_expr = _validate_sql_ident(sku_expr, label="sku_expr", require_qualified=True)
    safe_param = _validate_param_name(param_name)
    # Identifers validated strictly against _SAFE_SQL_IDENT_RE/_SAFE_PARAM_RE; categories bound via :_allowed_cats.
    clauses.append(
        "EXISTS (SELECT 1 FROM core.product _cp "  # nosec B608
        f"WHERE _cp.sku = {safe_expr} AND _cp.category = ANY(:{safe_param}))"
    )
    params[safe_param] = sorted(allowed_categories)
    return True


def append_sql_commodity_category_clause(
    allowed_categories: frozenset[str] | set[str] | None,
    clauses: list[str],
    params: dict[str, Any],
    *,
    commodity_expr: str = "commodity_id",
    param_name: str = "_allowed_cats",
) -> bool:
    """Append an EXISTS-based commodity_id -> product_exposure -> core.product.category predicate.

    Avoids conflating raw `commodity.instrument.category` (e.g. 'produce') with retail
    product categories (e.g. 'snacks'). Fails closed for unlinked instruments/quotes.
    """
    if allowed_categories is None:
        return True
    if not allowed_categories:
        return False
    safe_expr = _validate_sql_ident(commodity_expr, label="commodity_expr", require_qualified=True)
    safe_param = _validate_param_name(param_name)
    # Identifers validated strictly against _SAFE_SQL_IDENT_RE/_SAFE_PARAM_RE; categories bound via :_allowed_cats.
    clauses.append(
        "EXISTS ("
        "SELECT 1 FROM commodity.product_exposure _pe "
        "JOIN core.product _cp ON _cp.sku = _pe.sku "
        f"WHERE _pe.commodity_id = {safe_expr} AND _cp.category = ANY(:{safe_param})"  # nosec B608
        ")"
    )
    params[safe_param] = sorted(allowed_categories)
    return True


def summarize_by_key(items: list[dict[str, Any]], key: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        val = item.get(key)
        if val is not None:
            s = str(val)
            counts[s] = counts.get(s, 0) + 1
    return counts


def audit_entry_visible(
    entry: dict[str, Any],
    principal: Principal,
    sku_cats: dict[str, str],
) -> bool:
    """Determine whether an audit.log row is visible to a category-restricted principal.

    - Unrestricted principals (`allowed_categories is None`) see all audit entries.
    - Private draft lifecycle events are visible only to their actor.
    - Category-bearing payloads must match `principal.allowed_categories`.
    - SKU-bearing payloads are resolved via `sku_cats`.
    - Uncategorized/unknown-scope entries fail closed (hidden from restricted principals).
    """
    if principal.allowed_categories is None:
        return True
    action = str(entry.get("action") or "")
    actor = str(entry.get("actor") or "")
    if action in {"SUBMISSION_DRAFT_CREATED", "SUBMISSION_DRAFT_DELETED"}:
        return actor == principal.actor_id
    payload = entry.get("payload")
    if isinstance(payload, dict):
        cat = payload.get("category")
        if isinstance(cat, str) and cat.strip():
            return category_in_scope(principal, cat.strip())
        sku = payload.get("sku")
        if isinstance(sku, str) and sku.strip():
            return category_in_scope(principal, sku_cats.get(sku.strip()))
    return False
