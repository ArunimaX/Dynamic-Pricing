"""All configuration comes from environment variables / the .env file (never hard-coded)."""
from functools import lru_cache
import json
from pathlib import Path
from urllib.parse import unquote, urlparse, urlsplit

from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parent.parent

VALID_APP_ENVS = frozenset({"development", "testing", "staging", "production"})
VALID_AUTH_MODES = frozenset({"demo", "deny", "oidc"})
STAGING_OR_PROD_ENVS = frozenset({"staging", "production"})
DEV_DEFAULT_DB_PASSWORD = "uc4_local_dev"
ALLOWED_INTERNAL_ROLES = frozenset({
    "employee_contributor",
    "pricing_manager",
    "category_director",
    "viewer",
})


class AuthConfigError(ValueError):
    """Raised when APP_ENV / AUTH_MODE / OIDC / DATABASE_URL configuration is invalid or unsafe."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=REPO_ROOT / ".env", extra="ignore")

    database_url: str = "postgresql+psycopg://uc4:uc4_local_dev@localhost:5433/uc4"
    test_database_url: str = "postgresql+psycopg://uc4:uc4_local_dev@localhost:5433/uc4_test"

    llm_enabled: bool = True
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "gemma3:1b"
    llm_max_calls_per_run: int = 8
    llm_timeout_seconds: float = 60.0

    ui_origin: str = "http://localhost:5173"

    # Fail-closed defaults: missing APP_ENV -> production, missing AUTH_MODE -> deny.
    # Set APP_ENV=development and AUTH_MODE=demo ONLY for local isolated demos.
    app_env: str = "production"
    auth_mode: str = "deny"

    # Microsoft Entra ID / OIDC settings (required when AUTH_MODE=oidc).
    oidc_tenant_id: str | None = None
    oidc_client_id: str | None = None
    oidc_audience: str | None = None
    oidc_issuer: str | None = None
    oidc_jwks_uri: str | None = None
    oidc_required_scope: str | None = None
    oidc_jwks_cache_ttl_seconds: int = 3600
    oidc_jwks_refresh_cooldown_seconds: int = 30
    oidc_http_timeout_seconds: float = 5.0
    # Optional JSON maps (server-controlled ONLY, never from request):
    # - oidc_role_map_json: {"<entra_app_role>": "pricing_manager"|"category_director"|"viewer"}
    # - oidc_category_map_json: {"<oid_or_role>": ["cooking_oils", ...] | "*"}
    oidc_role_map_json: str | None = None
    oidc_category_map_json: str | None = None

    # Test-only simulated business clock override (ISO-8601 date or datetime, UTC).
    # Keep unset in .env so default runs use end of the latest facts.our_price date.
    business_clock_override: str | None = None

    # Phase 7C HTTP rate limiting (never trusts X-Forwarded-For unless explicitly enabled).
    rate_limit_enabled: bool = True
    rate_limit_window_seconds: int = 60
    rate_limit_default_per_window: int = 300
    rate_limit_write_per_window: int = 60
    rate_limit_auth_per_window: int = 60
    trust_proxy_headers: bool = False


def _is_https_url(value: str | None) -> bool:
    if not value:
        return False
    parsed = urlparse(value.strip())
    return parsed.scheme == "https" and bool(parsed.netloc)


def parse_oidc_category_map(raw: str | None) -> dict[str, frozenset[str] | None]:
    """Parse and validate server-side OIDC category assignments cleanly.

    Supported entry values:
    - `"*"` or `["*"]` -> `None` (explicit wildcard / unrestricted access)
    - list of non-empty category strings (empty `[]` allowed) -> `frozenset[str]`

    Missing keys and unknown values are never expanded into wildcards.
    """
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        raise AuthConfigError("OIDC_CATEGORY_MAP_JSON must be valid JSON") from exc
    if not isinstance(parsed, dict):
        raise AuthConfigError("OIDC_CATEGORY_MAP_JSON must be a JSON object")

    out: dict[str, frozenset[str] | None] = {}
    for key, val in parsed.items():
        if not isinstance(key, str) or not key.strip():
            raise AuthConfigError("OIDC_CATEGORY_MAP_JSON keys must be non-empty strings")
        k = key.strip()
        if val == "*" or val == ["*"]:
            out[k] = None
            continue
        if isinstance(val, list) and all(isinstance(x, str) and x.strip() for x in val):
            cleaned = [x.strip() for x in val]
            if "*" in cleaned:
                raise AuthConfigError(
                    "OIDC_CATEGORY_MAP_JSON cannot mix '*' wildcard with specific categories"
                )
            out[k] = frozenset(cleaned)
            continue
        raise AuthConfigError(
            "OIDC_CATEGORY_MAP_JSON values must be '*', ['*'], or a list of category strings"
        )
    return out


def validate_database_url(
    url: str | None,
    *,
    app_env: str | None = None,
    explicitly_configured: bool = True,
) -> str:
    """Validate database URL shape and forbid missing/dev-default creds in staging/production.

    Never echoes the raw URL or embedded credentials in exception messages.
    """
    env = (app_env if app_env is not None else get_settings().app_env).strip().lower()
    if env not in VALID_APP_ENVS:
        raise AuthConfigError(
            f"invalid APP_ENV {env!r}; expected one of {sorted(VALID_APP_ENVS)}"
        )

    cleaned = (url or "").strip()
    if not cleaned:
        raise AuthConfigError("DATABASE_URL must be configured and non-empty")

    try:
        parsed = urlsplit(cleaned)
    except ValueError as exc:
        raise AuthConfigError("DATABASE_URL is not a valid database URI") from exc

    scheme = (parsed.scheme or "").lower()
    if not scheme.startswith("postgresql") or not parsed.hostname or not parsed.path.lstrip("/"):
        raise AuthConfigError(
            "DATABASE_URL must be a valid PostgreSQL URI with host and database name"
        )

    if env in STAGING_OR_PROD_ENVS:
        if not explicitly_configured:
            raise AuthConfigError(
                f"DATABASE_URL must be explicitly configured when APP_ENV={env!r}"
            )
        if unquote(parsed.password or "") == DEV_DEFAULT_DB_PASSWORD:
            raise AuthConfigError(
                f"development default database credentials are forbidden when APP_ENV={env!r}"
            )

    return cleaned


def resolve_validated_database_url(
    url: str | None = None,
    *,
    settings: Settings | None = None,
    app_env: str | None = None,
) -> str:
    """Resolve and validate the effective runtime database URL without falling back across envs."""
    cfg = settings if settings is not None else get_settings()
    effective_url = url if url is not None else cfg.database_url
    explicitly_configured = (url is not None) or ("database_url" in cfg.model_fields_set)
    return validate_database_url(
        effective_url,
        app_env=app_env if app_env is not None else cfg.app_env,
        explicitly_configured=explicitly_configured,
    )


def validate_auth_settings(
    settings: Settings | None = None,
    *,
    app_env: str | None = None,
    auth_mode: str | None = None,
) -> tuple[str, str]:
    """Validate APP_ENV, AUTH_MODE compatibility matrix, and required OIDC settings.

    Raises AuthConfigError on unknown values, unsafe environment/mode combinations,
    or incomplete/non-HTTPS OIDC configuration. Never falls back between modes.
    """
    cfg = settings if settings is not None else get_settings()
    env = (app_env if app_env is not None else cfg.app_env).strip().lower()
    mode = (auth_mode if auth_mode is not None else cfg.auth_mode).strip().lower()

    if env not in VALID_APP_ENVS:
        raise AuthConfigError(
            f"invalid APP_ENV {env!r}; expected one of {sorted(VALID_APP_ENVS)}"
        )
    if mode not in VALID_AUTH_MODES:
        raise AuthConfigError(
            f"invalid AUTH_MODE {mode!r}; expected one of {sorted(VALID_AUTH_MODES)}"
        )

    # Hard block: demo mode MUST NEVER run in staging or production.
    if env in STAGING_OR_PROD_ENVS and mode == "demo":
        raise AuthConfigError(
            f"unsafe configuration: AUTH_MODE='demo' is forbidden when APP_ENV={env!r}"
        )

    if mode == "oidc":
        missing = [
            name
            for name, val in (
                ("OIDC_TENANT_ID", cfg.oidc_tenant_id),
                ("OIDC_AUDIENCE", cfg.oidc_audience),
                ("OIDC_ISSUER", cfg.oidc_issuer),
                ("OIDC_JWKS_URI", cfg.oidc_jwks_uri),
            )
            if not val or not val.strip()
        ]
        if env in STAGING_OR_PROD_ENVS:
            if not cfg.oidc_required_scope or not cfg.oidc_required_scope.strip():
                missing.append("OIDC_REQUIRED_SCOPE")
            if not cfg.oidc_category_map_json or not cfg.oidc_category_map_json.strip():
                missing.append("OIDC_CATEGORY_MAP_JSON")
        if missing:
            raise AuthConfigError(
                f"incomplete OIDC configuration for AUTH_MODE='oidc': missing {', '.join(missing)}"
            )
        if not _is_https_url(cfg.oidc_issuer):
            raise AuthConfigError("OIDC_ISSUER must be an https:// URL")
        if not _is_https_url(cfg.oidc_jwks_uri):
            raise AuthConfigError("OIDC_JWKS_URI must be an https:// URL")

        # Require tenant-specific issuer (reject multi-tenant /common, /organizations, /consumers).
        tenant = cfg.oidc_tenant_id.strip().lower()
        issuer = cfg.oidc_issuer.strip().lower()
        if any(seg in issuer for seg in ("/common/", "/organizations/", "/consumers/")):
            raise AuthConfigError("OIDC_ISSUER must be tenant-specific, not multi-tenant")
        if tenant not in issuer:
            raise AuthConfigError(
                "OIDC_ISSUER must contain the configured OIDC_TENANT_ID"
            )

        if cfg.oidc_category_map_json and cfg.oidc_category_map_json.strip():
            parse_oidc_category_map(cfg.oidc_category_map_json)

    return env, mode


@lru_cache
def get_settings() -> Settings:
    return Settings()
