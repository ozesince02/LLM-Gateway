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

    database_url: str = "postgresql+asyncpg://prism:prism@localhost:5432/prism"
    redis_url: str = "redis://localhost:6379/0"

    # Tuning for the shared Redis circuit breaker (docs/decisions.md
    # ADR-012): how many consecutive Redis failures open the circuit, and
    # how long it stays open before letting one recovery probe through.
    redis_circuit_breaker_failure_threshold: int = 5
    redis_circuit_breaker_reset_timeout_s: float = 10.0


def get_settings() -> Settings:
    return Settings()
