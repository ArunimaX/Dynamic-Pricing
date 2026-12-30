"""All configuration comes from environment variables / the .env file (never hard-coded)."""
from functools import lru_cache
import json
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse, urlsplit

from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parent.parent

VALID_APP_ENVS = frozenset({"development", "testing", "staging", "production"})
VALID_AUTH_MODES = frozenset({"demo", "deny", "oidc"})
STAGING_OR_PROD_ENVS = frozenset({"staging", "production"})
DEV_DEFAULT_DB_PASSWORD = "uc4_local_dev"
DEFAULT_OIDC_CLOCK_SKEW_SECONDS = 30
MAX_OIDC_CLOCK_SKEW_SECONDS = 60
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
    db_sslrootcert: str | None = None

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
    # Bounded JWT exp/nbf clock skew tolerance in seconds (0..60). Host NTP sync still required.
    oidc_clock_skew_seconds: Any = DEFAULT_OIDC_CLOCK_SKEW_SECONDS
    # Optional JSON maps (server-controlled ONLY, never from request):
    # - oidc_role_map_json: {"<entra_app_role>": "pricing_manager"|"category_director"|"viewer"}
    # - oidc_category_map_json: {"<oid_or_role>": ["cooking_oils", ...] | "*"}
    oidc_role_map_json: str | None = None
    oidc_category_map_json: str | None = None

    # Test-only simulated business clock override (ISO-8601 date or datetime, UTC).
    # Keep unset in .env so default runs use end of the latest facts.our_price date.
    business_clock_override: str | None = None

    # Phase 7C / Batch 3 HTTP rate limiting, proxy trust, HSTS, and body limits.
    rate_limit_enabled: bool = True
    rate_limit_window_seconds: int = 60
    rate_limit_default_per_window: int = 300
    rate_limit_write_per_window: int = 60
    rate_limit_auth_per_window: int = 60
    rate_limit_readiness_per_window: int = 60
    rate_limit_max_buckets: int = 10_000
    trust_proxy_headers: bool = False
    trusted_proxy_ips: str | None = None
    hsts_enabled: bool = True
    hsts_max_age_seconds: int = 31536000
    hsts_include_subdomains: bool = False
    max_request_body_bytes: int = 1_048_576


def parse_cors_origins(raw: str | None) -> list[str]:
    """Parse explicit allowed CORS origins and reject unsafe wildcards."""
    origins = [item.strip() for item in (raw or "").split(",") if item.strip()]
    if not origins:
        raise AuthConfigError("UI_ORIGIN must specify at least one explicit allowed origin")
    if "*" in origins:
        raise AuthConfigError("UI_ORIGIN wildcard '*' is forbidden")
    return origins


def parse_trusted_proxy_ips(raw: str | None) -> frozenset[str] | None:
    """Parse optional comma-separated reverse-proxy peer IPs."""
    if not raw or not raw.strip():
        return None
    ips = frozenset(item.strip() for item in raw.split(",") if item.strip())
    return ips or None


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


_FORBIDDEN_SSLMODES = frozenset({"disable", "allow", "prefer", "require", "verify-ca"})


def _validate_tls_ca_source(ca_value: str, *, env: str) -> str:
    """Validate that a configured PostgreSQL CA setting is 'system' or a readable file."""
    cleaned = ca_value.strip()
    if not cleaned:
        raise AuthConfigError(
            f"trusted CA certificate must be configured via sslrootcert, DB_SSLROOTCERT, or PGSSLROOTCERT when APP_ENV={env!r}"
        )
    if cleaned.lower() == "system":
        return "system"
    ca_path = Path(cleaned)
    try:
        if not ca_path.is_file():
            raise AuthConfigError(
                f"configured PostgreSQL CA certificate file is missing or unreadable when APP_ENV={env!r}"
            )
        with ca_path.open("rb") as fh:
            if not fh.read(32).strip():
                raise AuthConfigError(
                    f"configured PostgreSQL CA certificate file is empty when APP_ENV={env!r}"
                )
    except AuthConfigError:
        raise
    except OSError as exc:
        raise AuthConfigError(
            f"configured PostgreSQL CA certificate file is missing or unreadable when APP_ENV={env!r}"
        ) from exc
    return cleaned


def validate_database_url(
    url: str | None,
    *,
    app_env: str | None = None,
    explicitly_configured: bool = True,
    db_sslrootcert: str | None = None,
) -> str:
    """Validate database URL shape, creds, and TLS requirements per environment.

    Never echoes the raw URL, paths, or embedded credentials in exception messages.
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

        query = parse_qs(parsed.query, keep_blank_values=True)
        ssl_modes = query.get("sslmode")
        if not ssl_modes or not any(v.strip() for v in ssl_modes):
            raise AuthConfigError(
                f"DATABASE_URL must specify sslmode=verify-full when APP_ENV={env!r}"
            )
        if len(ssl_modes) > 1:
            raise AuthConfigError(
                f"DATABASE_URL must specify a single sslmode=verify-full when APP_ENV={env!r}"
            )
        ssl_mode = ssl_modes[0].strip().lower()
        if ssl_mode != "verify-full":
            mode_label = ssl_mode if ssl_mode in _FORBIDDEN_SSLMODES else "<unsupported>"
            raise AuthConfigError(
                f"DATABASE_URL sslmode={mode_label!r} is forbidden when APP_ENV={env!r}; require sslmode=verify-full"
            )

        url_ca = query.get("sslrootcert")
        if url_ca is not None:
            if len(url_ca) != 1:
                raise AuthConfigError(
                    f"DATABASE_URL must specify a single valid sslrootcert when APP_ENV={env!r}"
                )
            effective_ca = url_ca[0]
        elif db_sslrootcert and db_sslrootcert.strip():
            effective_ca = db_sslrootcert
        else:
            effective_ca = os.environ.get("PGSSLROOTCERT", "")
        _validate_tls_ca_source(effective_ca, env=env)

    return cleaned


def resolve_db_connect_args(
    url: str | None = None,
    *,
    settings: Settings | None = None,
    app_env: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Resolve and validate the database URL and SQLAlchemy/psycopg TLS connect_args."""
    cfg = settings if settings is not None else get_settings()
    effective_url = url if url is not None else cfg.database_url
    explicitly_configured = (url is not None) or ("database_url" in cfg.model_fields_set)
    safe_url = validate_database_url(
        effective_url,
        app_env=app_env if app_env is not None else cfg.app_env,
        explicitly_configured=explicitly_configured,
        db_sslrootcert=cfg.db_sslrootcert,
    )
    connect_args: dict[str, Any] = {}
    query = parse_qs(urlsplit(safe_url).query, keep_blank_values=True)
    if "sslrootcert" not in query and cfg.db_sslrootcert and cfg.db_sslrootcert.strip():
        connect_args["sslrootcert"] = cfg.db_sslrootcert.strip()
    return safe_url, connect_args


def resolve_validated_database_url(
    url: str | None = None,
    *,
    settings: Settings | None = None,
    app_env: str | None = None,
) -> str:
    """Resolve and validate the effective runtime database URL without falling back across envs."""
    safe_url, _ = resolve_db_connect_args(url, settings=settings, app_env=app_env)
    return safe_url


def resolve_oidc_clock_skew(value: Any) -> int:
    """Validate bounded JWT clock-skew configuration (0..MAX_OIDC_CLOCK_SKEW_SECONDS)."""
    if isinstance(value, bool) or value is None:
        raise AuthConfigError(
            f"OIDC_CLOCK_SKEW_SECONDS must be an integer between 0 and {MAX_OIDC_CLOCK_SKEW_SECONDS}"
        )
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise AuthConfigError("OIDC_CLOCK_SKEW_SECONDS must not be blank")
        if not re.fullmatch(r"-?\d+", stripped):
            raise AuthConfigError(
                f"OIDC_CLOCK_SKEW_SECONDS must be an integer between 0 and {MAX_OIDC_CLOCK_SKEW_SECONDS}"
            )
        parsed = int(stripped)
    elif isinstance(value, int):
        parsed = value
    else:
        raise AuthConfigError(
            f"OIDC_CLOCK_SKEW_SECONDS must be an integer between 0 and {MAX_OIDC_CLOCK_SKEW_SECONDS}"
        )
    if parsed < 0 or parsed > MAX_OIDC_CLOCK_SKEW_SECONDS:
        raise AuthConfigError(
            f"OIDC_CLOCK_SKEW_SECONDS must be between 0 and {MAX_OIDC_CLOCK_SKEW_SECONDS} seconds"
        )
    return parsed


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

    resolve_oidc_clock_skew(cfg.oidc_clock_skew_seconds)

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
