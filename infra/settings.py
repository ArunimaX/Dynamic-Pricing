"""All configuration comes from environment variables / the .env file (never hard-coded)."""
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parent.parent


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
    # Fail-closed by default outside explicitly isolated demo/test mode.
    # Set AUTH_MODE=demo ONLY for the local simulated demo (NOT real authentication).
    auth_mode: str = "deny"
    # Test-only simulated business clock override (ISO-8601 date or datetime, UTC).
    # Keep unset in .env so default runs use end of the latest facts.our_price date.
    business_clock_override: str | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
