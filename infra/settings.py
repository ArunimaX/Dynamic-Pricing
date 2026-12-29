"""All configuration comes from environment variables / the .env file (never hard-coded)."""
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parent.parent

VALID_APP_ENVS = frozenset({"development", "testing", "staging", "production"})
VALID_AUTH_MODES = frozenset({"demo", "deny", "oidc"})


class AuthConfigError(ValueError):
    """Raised when APP_ENV / AUTH_MODE / OIDC configuration is invalid or unsafe."""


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
    # - oidc_category_map_json: {"<oid_or_role>": ["cooking_oils", ...]}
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
    if env in {"staging", "production"} and mode == "demo":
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

    return env, mode


@lru_cache
def get_settings() -> Settings:
    return Settings()
