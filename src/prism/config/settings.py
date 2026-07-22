"""Application settings, loaded from environment variables (12-factor style).

Uses pydantic-settings specifically at this edge — not in the domain layer
(see docs/decisions.md ADR-007) — so env var parsing/validation is isolated
to configuration, and the domain never imports a framework.
"""

from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PRISM_", env_file=".env", extra="ignore")

    host: str = "0.0.0.0"
    port: int = 8080
    log_level: str = "INFO"

    admin_token: str = "dev-admin-token"

    model_pricing_path: Path = Path("data/model_pricing.json")
    seed_keys_path: Path = Path("data/seed_keys.json")
    gateway_config_path: Path = Path("data/gateway_config.sample.json")

    provider_connect_timeout_s: float = 5.0
    provider_read_timeout_s: float = 30.0

    # Not used until Milestone 2+ (see docs/roadmap.md) — declared now so the
    # env var surface is stable and docker-compose can wire them up already.
    database_url: str = "postgresql+asyncpg://prism:prism@localhost:5432/prism"
    redis_url: str = "redis://localhost:6379/0"


def get_settings() -> Settings:
    return Settings()
