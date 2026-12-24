"""Server-side principal boundary for Phase 1E.

Denies by default outside explicitly isolated demo/test mode (`AUTH_MODE=demo`).
Demo principals are unambiguously labelled `simulated:true` and prefixed `simulated:`
so they are NEVER mistaken for real authentication or a production identity provider.
"""
from dataclasses import dataclass

from fastapi import HTTPException, Request

from infra.settings import get_settings

ALLOWED_DECISION_ROLES = frozenset({"pricing_manager", "category_director"})
DEMO_HEADER = "X-UC4-Demo-Principal"


@dataclass(frozen=True)
class Principal:
    actor_id: str
    role: str
    allowed_categories: frozenset[str] | None  # None = all categories
    simulated: bool = False


# Explicitly isolated demo registry — NOT real authentication.
DEMO_PRINCIPALS: dict[str, Principal] = {
    "demo.pricing.manager": Principal(
        actor_id="simulated:demo.pricing.manager",
        role="pricing_manager",
        allowed_categories=None,
        simulated=True,
    ),
    "demo.category.director": Principal(
        actor_id="simulated:demo.category.director",
        role="category_director",
        allowed_categories=None,
        simulated=True,
    ),
    "demo.oils.manager": Principal(
        actor_id="simulated:demo.oils.manager",
        role="pricing_manager",
        allowed_categories=frozenset({"cooking_oils"}),
        simulated=True,
    ),
    "demo.viewer": Principal(
        actor_id="simulated:demo.viewer",
        role="viewer",
        allowed_categories=None,
        simulated=True,
    ),
}


def resolve_principal(request: Request, *, auth_mode: str | None = None) -> Principal:
    """Resolve server-side principal. Fails closed outside explicit demo mode."""
    mode = (auth_mode if auth_mode is not None else get_settings().auth_mode).strip().lower()
    if mode != "demo":
        raise HTTPException(
            403,
            "decisions denied by default: configure an isolated demo principal or test dependency override",
        )
    raw = request.headers.get(DEMO_HEADER, "demo.pricing.manager").strip()
    principal = DEMO_PRINCIPALS.get(raw)
    if principal is None:
        raise HTTPException(403, f"unknown demo principal: {raw!r}")
    return principal


def authorize_decision(principal: Principal, category: str | None) -> None:
    """Enforce role and category scope before writing any approval or rejection."""
    if principal.role not in ALLOWED_DECISION_ROLES:
        raise HTTPException(
            403,
            f"role {principal.role!r} is not permitted to record pricing decisions",
        )
    if principal.allowed_categories is not None:
        if not category or category not in principal.allowed_categories:
            raise HTTPException(
                403,
                f"principal {principal.actor_id!r} is not authorized for category {category!r}",
            )
