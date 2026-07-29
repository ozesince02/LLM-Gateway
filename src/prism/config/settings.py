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
    # Signs the self-service account/admin session cookie (Starlette
    # SessionMiddleware, docs/decisions.md ADR-026) — distinct from
    # admin_token, which is the admin plane's own bearer secret.
    session_secret_key: str = "dev-session-secret-key"

    model_pricing_path: Path = Path("data/model_pricing.json")
    seed_keys_path: Path = Path("data/seed_keys.json")
    gateway_config_path: Path = Path("data/gateway_config.sample.json")
    routing_examples_path: Path = Path("data/routing_examples.jsonl")

    # Semantic cache + `auto` router (docs/decisions.md ADR-004/ADR-020/
    # ADR-022): the local embedding model name, and how many nearest
    # labeled examples the auto-router's majority vote considers. Odd `k`
    # so a two-tier vote can't tie.
    embedding_model_name: str = "paraphrase-MiniLM-L6-v2"
    routing_knn_k: int = 5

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
