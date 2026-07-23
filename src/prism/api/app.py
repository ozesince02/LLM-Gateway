"""FastAPI application factory. Config/seed data is loaded exactly once, at
startup (via the ASGI lifespan handler), and handed to a single
`ChatCompletionUseCase` instance stored on `app.state` — request handlers
never re-read JSON files or re-construct dependencies per request.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from prism.api.error_handlers import register_error_handlers
from prism.api.middleware.logging import RequestLoggingMiddleware
from prism.api.routers import chat, health, metrics
from prism.application.chat_completion import ChatCompletionUseCase
from prism.config.logging import setup_logging
from prism.config.seed_data import load_all
from prism.config.settings import get_settings
from prism.infrastructure.cache.budget import RedisBudgetAdapter
from prism.infrastructure.cache.circuit_breaker import CircuitBreaker
from prism.infrastructure.cache.rate_limiter import RedisRateLimiterAdapter
from prism.infrastructure.cache.redis_client import create_redis_client
from prism.infrastructure.db.engine import create_engine, create_session_factory
from prism.infrastructure.db.repositories import (
    PostgresRequestLogRepository,
    PostgresUsageRepository,
    VirtualKeyRepository,
    current_period,
)
from prism.infrastructure.providers.http_provider import HttpProviderAdapter

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    setup_logging(settings.log_level)

    gateway_config, virtual_keys = load_all(
        model_pricing_path=settings.model_pricing_path,
        seed_keys_path=settings.seed_keys_path,
        gateway_config_path=settings.gateway_config_path,
    )
    logger.info(
        "config_loaded providers=%d aliases=%d virtual_keys=%d",
        len(gateway_config.providers),
        len(gateway_config.model_aliases),
        len(virtual_keys),
    )

    timeout = httpx.Timeout(
        connect=settings.provider_connect_timeout_s,
        read=settings.provider_read_timeout_s,
        write=settings.provider_read_timeout_s,
        pool=settings.provider_connect_timeout_s,
    )
    http_client = httpx.AsyncClient(timeout=timeout)

    engine = create_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    redis_client = create_redis_client(settings.redis_url)
    # One breaker shared by both Redis adapters: they hit the same Redis
    # instance, and "is Redis reachable" is a single fact, not two
    # independently-tracked ones (docs/decisions.md ADR-012).
    redis_breaker = CircuitBreaker()

    virtual_key_repo = VirtualKeyRepository(session_factory)
    usage_repository = PostgresUsageRepository(session_factory)
    request_log = PostgresRequestLogRepository(session_factory)
    rate_limiter = RedisRateLimiterAdapter(redis_client, redis_breaker)
    budget_port = RedisBudgetAdapter(redis_client, redis_breaker)

    # Idempotent sync of seed_keys.json into Postgres — seed_keys.json stays
    # the source of truth (docs/decisions.md: Virtual Key Storage decision).
    await virtual_key_repo.upsert_all(virtual_keys)

    # Warm each key's Redis fast-path budget counter from Postgres's durable
    # current-month spend. Without this, a gateway restart combined with a
    # cold/flushed Redis would silently reset the fast-path counter to 0,
    # letting a near-exhausted key burst past its cap until Postgres and
    # Redis happened to re-converge (docs/decisions.md: Redis Budget Counter
    # Warm-Start ADR).
    period = current_period()
    for key in virtual_keys.values():
        spent = await usage_repository.get_current_spend(key.virtual_key, period)
        if spent:
            await budget_port.set_current_spend(key.virtual_key, spent)

    use_case = ChatCompletionUseCase(
        gateway_config,
        HttpProviderAdapter(http_client),
        rate_limiter,
        budget_port,
        usage_repository,
        request_log,
    )

    app.state.settings = settings
    app.state.gateway_config = gateway_config
    app.state.virtual_keys = virtual_keys
    app.state.use_case = use_case
    app.state.http_client = http_client
    app.state.db_engine = engine
    app.state.redis_client = redis_client

    yield

    await http_client.aclose()
    await redis_client.aclose()
    await engine.dispose()


def create_app(lifespan_fn=lifespan) -> FastAPI:
    """`lifespan_fn` is injectable so tests can swap in a lifespan that
    skips real Postgres/Redis and wires fakes instead (see
    tests/integration/conftest.py) while still exercising the exact same
    routers, middleware, and error handlers as production — the same
    ports-and-adapters seam ADR-007 uses everywhere else, applied to the app
    factory itself."""
    app = FastAPI(title="Prism", version="0.1.0", lifespan=lifespan_fn)
    app.add_middleware(RequestLoggingMiddleware)
    register_error_handlers(app)
    app.include_router(health.router)
    app.include_router(metrics.router)
    app.include_router(chat.router)
    return app


app = create_app()
