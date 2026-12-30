"""Microsoft Entra ID / OIDC JWT verification and JWKS cache for Phase 7B-1.

Security properties:
- Explicitly permitted asymmetric algorithms only (`RS256`).
- Verifies signature, `iss`, `aud`, `exp`, `nbf`, `tid`, and optional `scp`.
- Tenant-specific issuer enforcement (rejects wrong `tid` / multi-tenant issuers).
- HTTPS-only JWKS fetch with bounded timeout, TTL cache, and single cooldown-bounded
  refresh on unknown `kid` to support signing-key rotation without DoS risk.
- Fails closed on JWKS outage with HTTP 503 (never accepts an unverifiable token).
- Maps verified `roles` claim strictly via a server-side allowlist.
- Never reads `allowed_categories` from untrusted request headers or token extensions.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable

import httpx
import jwt
from jwt import InvalidTokenError
from jwt.algorithms import RSAAlgorithm

from infra.settings import (
    AuthConfigError,
    STAGING_OR_PROD_ENVS,
    Settings,
    parse_oidc_category_map,
    resolve_oidc_clock_skew,
)

ALLOWED_JWT_ALGORITHMS: tuple[str, ...] = ("RS256",)

DEFAULT_ROLE_MAP: dict[str, str] = {
    "employee_contributor": "employee_contributor",
    "EmployeeContributor": "employee_contributor",
    "pricing_manager": "pricing_manager",
    "PricingManager": "pricing_manager",
    "category_director": "category_director",
    "CategoryDirector": "category_director",
    "viewer": "viewer",
    "Viewer": "viewer",
}

ALLOWED_INTERNAL_ROLES = frozenset({
    "employee_contributor",
    "pricing_manager",
    "category_director",
    "viewer",
})


class OIDCAuthError(Exception):
    """Typed authentication/authorization error mapped directly to HTTP status codes."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _default_fetch_jwks(jwks_uri: str, timeout_seconds: float) -> dict[str, Any]:
    if not jwks_uri.lower().startswith("https://"):
        raise OIDCAuthError(503, "identity provider JWKS URI must use HTTPS")
    try:
        with httpx.Client(timeout=timeout_seconds, follow_redirects=False) as client:
            resp = client.get(jwks_uri)
            resp.raise_for_status()
            payload = resp.json()
    except Exception as exc:  # noqa: BLE001 — fail closed without leaking internals
        raise OIDCAuthError(503, "identity provider signing keys unavailable") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("keys"), list):
        raise OIDCAuthError(503, "identity provider returned malformed JWKS payload")
    return payload


class JWKSCache:
    """Thread-safe TTL cache for Entra ID JWKS public keys with rotation support."""

    def __init__(
        self,
        jwks_uri: str,
        *,
        ttl_seconds: int = 3600,
        refresh_cooldown_seconds: int = 30,
        timeout_seconds: float = 5.0,
        fetch_fn: Callable[[str, float], dict[str, Any]] | None = None,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        self._jwks_uri = jwks_uri
        self._ttl = max(1, ttl_seconds)
        self._cooldown = max(0, refresh_cooldown_seconds)
        self._timeout = max(0.5, timeout_seconds)
        self._fetch_fn = fetch_fn or _default_fetch_jwks
        self._clock = clock_fn or time.monotonic
        self._lock = threading.Lock()
        self._keys: dict[str, Any] = {}
        self._fetched_at: float | None = None
        self._last_refresh_attempt: float | None = None

    def _load_unlocked(self, now: float) -> None:
        self._last_refresh_attempt = now
        jwks = self._fetch_fn(self._jwks_uri, self._timeout)
        parsed: dict[str, Any] = {}
        for jwk in jwks.get("keys", []):
            if not isinstance(jwk, dict):
                continue
            kid = jwk.get("kid")
            kty = jwk.get("kty")
            if not isinstance(kid, str) or not kid.strip() or kty != "RSA":
                continue
            try:
                parsed[kid.strip()] = RSAAlgorithm.from_jwk(json.dumps(jwk))
            except Exception:
                continue
        if not parsed:
            raise OIDCAuthError(503, "identity provider JWKS contained no usable RSA keys")
        self._keys = parsed
        self._fetched_at = now

    def get_key(self, kid: str) -> Any:
        now = self._clock()
        with self._lock:
            cache_valid = (
                self._fetched_at is not None
                and (now - self._fetched_at) < self._ttl
                and bool(self._keys)
            )
            if not cache_valid:
                self._load_unlocked(now)
            if kid in self._keys:
                return self._keys[kid]

            # Unknown `kid`: allow ONE cooldown-bounded refresh for key rotation.
            can_refresh = (
                self._last_refresh_attempt is None
                or (now - self._last_refresh_attempt) >= self._cooldown
            )
            if can_refresh:
                self._load_unlocked(now)
                if kid in self._keys:
                    return self._keys[kid]

        raise OIDCAuthError(401, "token signing key is not recognized")


def _load_role_map(settings: Settings) -> dict[str, str]:
    raw = settings.oidc_role_map_json
    if not raw or not raw.strip():
        return dict(DEFAULT_ROLE_MAP)
    try:
        parsed = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        raise OIDCAuthError(503, "server role mapping configuration is invalid") from exc
    if not isinstance(parsed, dict):
        raise OIDCAuthError(503, "server role mapping configuration is invalid")
    out: dict[str, str] = {}
    for k, v in parsed.items():
        if isinstance(k, str) and isinstance(v, str) and v in ALLOWED_INTERNAL_ROLES:
            out[k] = v
    return out


def _load_category_scope(settings: Settings, *, oid: str, role: str) -> frozenset[str] | None:
    """Resolve authoritative server-side category scope for an OIDC principal.

    Fail-closed security semantics (SEC-001):
    - Missing `OIDC_CATEGORY_MAP_JSON` raises HTTP 503 in staging/production, and returns
      an empty scope (`frozenset()`) in development/testing (never unrestricted `None`).
    - Unmapped `oid` and unmapped `role` receive `frozenset()` (zero categories), NEVER `None`.
    - Unrestricted access (`None`) is granted ONLY when `*` or `["*"]` is explicitly
      configured for that `oid` or internal `role` in `OIDC_CATEGORY_MAP_JSON`.
    """
    raw = settings.oidc_category_map_json
    env = (settings.app_env or "").strip().lower()
    if not raw or not raw.strip():
        if env in STAGING_OR_PROD_ENVS:
            raise OIDCAuthError(503, "server category mapping configuration is required")
        return frozenset()
    try:
        mapping = parse_oidc_category_map(raw)
    except AuthConfigError as exc:
        raise OIDCAuthError(503, "server category mapping configuration is invalid") from exc

    # Priority: explicit per-oid mapping, then per-role mapping.
    # Absent keys fail closed (`frozenset()`), never unrestricted `None`.
    if oid in mapping:
        return mapping[oid]
    if role in mapping:
        return mapping[role]
    return frozenset()


def verify_entra_jwt(
    token: str,
    settings: Settings,
    jwks_cache: JWKSCache,
) -> tuple[str, str, frozenset[str] | None]:
    """Validate an Entra ID Bearer JWT and return (actor_id, role, allowed_categories)."""
    if not token or not token.strip():
        raise OIDCAuthError(401, "missing bearer token")
    token = token.strip()

    try:
        header = jwt.get_unverified_header(token)
    except InvalidTokenError as exc:
        raise OIDCAuthError(401, "malformed bearer token") from exc

    alg = header.get("alg")
    kid = header.get("kid")
    if alg not in ALLOWED_JWT_ALGORITHMS:
        raise OIDCAuthError(401, "unsupported token signing algorithm")
    if not isinstance(kid, str) or not kid.strip():
        raise OIDCAuthError(401, "token header missing key identifier")

    public_key = jwks_cache.get_key(kid.strip())

    expected_issuer = (settings.oidc_issuer or "").strip()
    expected_audience = (settings.oidc_audience or "").strip()
    expected_tenant = (settings.oidc_tenant_id or "").strip().lower()

    try:
        clock_skew_seconds = resolve_oidc_clock_skew(settings.oidc_clock_skew_seconds)
    except AuthConfigError as exc:
        raise OIDCAuthError(503, "server OIDC clock-skew configuration is invalid") from exc

    try:
        claims = jwt.decode(
            token,
            key=public_key,
            algorithms=list(ALLOWED_JWT_ALGORITHMS),
            audience=expected_audience,
            issuer=expected_issuer,
            leeway=clock_skew_seconds,
            options={"require": ["exp", "nbf", "iss", "aud", "tid"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise OIDCAuthError(401, "bearer token has expired") from exc
    except jwt.ImmatureSignatureError as exc:
        raise OIDCAuthError(401, "bearer token is not yet valid") from exc
    except InvalidTokenError as exc:
        raise OIDCAuthError(401, "invalid bearer token") from exc

    # Verify tenant ID explicitly.
    tid = claims.get("tid")
    if not isinstance(tid, str) or tid.strip().lower() != expected_tenant:
        raise OIDCAuthError(401, "bearer token tenant mismatch")

    # Verify required delegated scope (mandatory in staging/production via validate_auth_settings).
    req_scope = (settings.oidc_required_scope or "").strip()
    env = (settings.app_env or "").strip().lower()
    if not req_scope:
        if env in STAGING_OR_PROD_ENVS:
            raise OIDCAuthError(503, "server OIDC required scope is not configured")
    else:
        raw_scp = claims.get("scp")
        scopes = set(raw_scp.split()) if isinstance(raw_scp, str) else set()
        if req_scope not in scopes:
            raise OIDCAuthError(403, "token is missing required API scope")

    # Map verified `roles` claim strictly via server-side allowlist.
    raw_roles = claims.get("roles")
    role_claims = (
        [r for r in raw_roles if isinstance(r, str)]
        if isinstance(raw_roles, list)
        else []
    )
    role_map = _load_role_map(settings)
    mapped_roles = {role_map[r] for r in role_claims if r in role_map}
    if not mapped_roles:
        raise OIDCAuthError(403, "token does not contain an authorized application role")

    # Deterministic highest-privilege resolution among mapped roles.
    if "category_director" in mapped_roles:
        role = "category_director"
    elif "pricing_manager" in mapped_roles:
        role = "pricing_manager"
    elif "employee_contributor" in mapped_roles:
        role = "employee_contributor"
    else:
        role = "viewer"

    subject = claims.get("oid") or claims.get("sub")
    if not isinstance(subject, str) or not subject.strip():
        raise OIDCAuthError(401, "token missing stable subject identifier")

    actor_id = f"entra:{subject.strip()}"
    allowed_categories = _load_category_scope(settings, oid=subject.strip(), role=role)
    return actor_id, role, allowed_categories
