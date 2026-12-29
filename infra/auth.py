"""Server-side principal boundary and centralized four-role permission matrix (Phase 7B-3).

Modes:
- `deny` (default): fails closed with HTTP 403 on all protected routes.
- `demo` (development/testing ONLY; forbidden in staging/production):
  resolves explicitly configured `DEMO_PRINCIPALS` from `X-UC4-Demo-Principal`.
- `oidc` (staging/production and optional dev/test integration):
  validates Microsoft Entra ID Bearer JWT via `infra/oidc.py`. Never trusts
  `X-UC4-Demo-Principal` and never falls back to `demo`.
"""
from dataclasses import dataclass

from fastapi import HTTPException, Request

from infra.oidc import JWKSCache, OIDCAuthError, verify_entra_jwt
from infra.settings import AuthConfigError, get_settings, validate_auth_settings

ALLOWED_DECISION_ROLES = frozenset({"pricing_manager", "category_director"})
DEMO_HEADER = "X-UC4-Demo-Principal"

# Centralized four-role capability matrix (single source of truth).
ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "employee_contributor": frozenset({
        "view_data",
        "write_notes",
        "save_draft",
        "submit_observation",
        "view_own_submissions",
        "respond_info_request",
    }),
    "viewer": frozenset({
        "view_data",
    }),
    "pricing_manager": frozenset({
        "view_data",
        "write_notes",
        "save_draft",
        "submit_observation",
        "view_own_submissions",
        "view_team_submissions",
        "respond_info_request",
        "request_info",
        "accept_submission",
        "decline_submission",
        "convert_submission",
        "approve_recommendation",
        "reject_recommendation",
        "escalate_recommendation",
    }),
    "category_director": frozenset({
        "view_data",
        "write_notes",
        "save_draft",
        "submit_observation",
        "view_own_submissions",
        "view_team_submissions",
        "respond_info_request",
        "request_info",
        "accept_submission",
        "decline_submission",
        "convert_submission",
        "approve_recommendation",
        "reject_recommendation",
        "escalate_recommendation",
        "review_escalated",
    }),
}


@dataclass(frozen=True)
class Principal:
    actor_id: str
    role: str
    allowed_categories: frozenset[str] | None  # None = all categories
    simulated: bool = False
    allowed_stores: frozenset[str] | None = None  # None = all stores


@dataclass(frozen=True)
class CategoryAssignment:
    """Server-controlled organizational routing for a product category."""
    category: str
    responsible_manager_id: str
    authorizing_director_id: str


DEFAULT_RESPONSIBLE_MANAGER_ID = "simulated:demo.pricing.manager"
DEFAULT_AUTHORIZING_DIRECTOR_ID = "simulated:demo.category.director"

# Explicit deterministic hierarchy: Employee -> category -> responsible Pricing Manager -> Category Director.
# Clients cannot override these assignments.
CATEGORY_ASSIGNMENTS: dict[str, CategoryAssignment] = {
    "cooking_oils": CategoryAssignment(
        category="cooking_oils",
        responsible_manager_id="simulated:demo.oils.manager",
        authorizing_director_id="simulated:demo.category.director",
    ),
    "snacks": CategoryAssignment(
        category="snacks",
        responsible_manager_id="simulated:demo.pricing.manager",
        authorizing_director_id="simulated:demo.category.director",
    ),
    "beverages": CategoryAssignment(
        category="beverages",
        responsible_manager_id="simulated:demo.pricing.manager",
        authorizing_director_id="simulated:demo.category.director",
    ),
}


def assigned_manager_for_category(category: str | None) -> str:
    if category and category in CATEGORY_ASSIGNMENTS:
        return CATEGORY_ASSIGNMENTS[category].responsible_manager_id
    return DEFAULT_RESPONSIBLE_MANAGER_ID


def assigned_director_for_category(category: str | None) -> str:
    if category and category in CATEGORY_ASSIGNMENTS:
        return CATEGORY_ASSIGNMENTS[category].authorizing_director_id
    return DEFAULT_AUTHORIZING_DIRECTOR_ID


def org_assignment_summary(principal: Principal) -> dict[str, object]:
    """Return read-only, server-controlled hierarchy metadata for `/api/me`."""
    scoped_cats = (
        sorted(principal.allowed_categories)
        if principal.allowed_categories is not None
        else sorted(CATEGORY_ASSIGNMENTS.keys())
    )
    reports_to = {cat: assigned_manager_for_category(cat) for cat in scoped_cats}
    directors = {cat: assigned_director_for_category(cat) for cat in scoped_cats}
    if principal.role == "category_director":
        authority_level = "DIRECTOR"
    elif principal.role == "pricing_manager":
        authority_level = "MANAGER"
    else:
        authority_level = "NONE"

    managed_categories: list[str] = []
    if principal.role in {"pricing_manager", "category_director"}:
        managed_categories = scoped_cats

    return {
        "approval_authority_level": authority_level,
        "managed_categories": managed_categories,
        "responsible_manager_by_category": reports_to,
        "authorizing_director_by_category": directors,
    }


def permissions_for_role(role: str) -> frozenset[str]:
    return ROLE_PERMISSIONS.get(role, frozenset())


def has_permission(principal: Principal, capability: str) -> bool:
    return capability in permissions_for_role(principal.role)


def require_permission(principal: Principal, capability: str) -> None:
    if not has_permission(principal, capability):
        raise HTTPException(
            403,
            f"role {principal.role!r} is not permitted to perform {capability!r}",
        )


def category_in_scope(principal: Principal, category: str | None) -> bool:
    if principal.allowed_categories is None:
        return True
    return bool(category and category in principal.allowed_categories)


# Explicitly isolated demo registry — NOT real authentication.
DEMO_PRINCIPALS: dict[str, Principal] = {
    "demo.employee": Principal(
        actor_id="simulated:demo.employee",
        role="employee_contributor",
        allowed_categories=frozenset({"cooking_oils", "snacks"}),
        simulated=True,
    ),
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

_DEFAULT_JWKS_CACHE: JWKSCache | None = None


def get_default_jwks_cache() -> JWKSCache:
    global _DEFAULT_JWKS_CACHE
    settings = get_settings()
    if _DEFAULT_JWKS_CACHE is None:
        _DEFAULT_JWKS_CACHE = JWKSCache(
            settings.oidc_jwks_uri or "",
            ttl_seconds=settings.oidc_jwks_cache_ttl_seconds,
            refresh_cooldown_seconds=settings.oidc_jwks_refresh_cooldown_seconds,
            timeout_seconds=settings.oidc_http_timeout_seconds,
        )
    return _DEFAULT_JWKS_CACHE


def _extract_bearer_token(request: Request) -> str:
    auth_header = request.headers.get("Authorization")
    if not auth_header:
        raise HTTPException(401, "missing Authorization bearer token")
    parts = auth_header.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise HTTPException(401, "malformed Authorization header; expected Bearer token")
    return parts[1].strip()


def resolve_principal(
    request: Request,
    *,
    auth_mode: str | None = None,
    app_env: str | None = None,
    jwks_cache: JWKSCache | None = None,
) -> Principal:
    """Resolve server-side principal using strictly validated APP_ENV / AUTH_MODE."""
    settings = get_settings()
    try:
        _env, mode = validate_auth_settings(settings, app_env=app_env, auth_mode=auth_mode)
    except AuthConfigError as exc:
        raise HTTPException(503, f"authentication configuration error: {exc}") from exc

    if mode == "deny":
        raise HTTPException(
            403,
            "decisions denied by default: configure an isolated demo principal or OIDC authentication",
        )

    if mode == "demo":
        raw_header = request.headers.get(DEMO_HEADER)
        if raw_header is None:
            raw = "demo.pricing.manager"
        else:
            raw = raw_header.strip()
        principal = DEMO_PRINCIPALS.get(raw)
        if principal is None:
            raise HTTPException(403, f"unknown demo principal: {raw!r}")
        return principal

    # OIDC mode: completely ignore X-UC4-Demo-Principal — never fall back to demo.
    token = _extract_bearer_token(request)
    cache = jwks_cache if jwks_cache is not None else get_default_jwks_cache()
    try:
        actor_id, role, allowed_categories = verify_entra_jwt(token, settings, cache)
    except OIDCAuthError as exc:
        raise HTTPException(exc.status_code, exc.detail) from exc
    return Principal(
        actor_id=actor_id,
        role=role,
        allowed_categories=allowed_categories,
        simulated=False,
    )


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
