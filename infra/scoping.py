"""Shared Phase 7C category-level read authorization and BOLA/IDOR scoping helpers."""
from __future__ import annotations

from collections.abc import Callable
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
